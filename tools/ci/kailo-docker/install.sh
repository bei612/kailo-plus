#!/usr/bin/env bash
# Kailo 专用的第二套 dockerd（ADR-20 §13）：与节点上其他项目使用的系统默认 dockerd 完全隔离。
#   - 独立 data-root /var/lib/kailo-docker、exec-root、pidfile、unix socket /run/kailo-docker/docker.sock
#   - 独立 bridge kailo0（10.239.0.1/16）与地址池 10.240.0.0/16、10.241.0.0/16（不与默认 dockerd 的 172.16/12 冲突）
#   - 独立 containerd（kailo-containerd.service：root /var/lib/kailo-containerd、socket /run/kailo-containerd/containerd.sock），
#     镜像与容器快照不进宿主 containerd（2026-11-29 起；此前共用宿主 containerd 的 kailo namespace，镜像落在系统盘）
#   - 全部数据目录在 Kailo 专用盘上（tools/ci/kailo-storage/setup.sh：/volumes/kailo-nvme 绑定到原路径）
#   - iptables=false：不改默认 dockerd 的 DOCKER 链；出网 NAT 由本脚本装的 nft 表 kailo_nat 负责，端口发布走 userland-proxy
#   - 经 WG 以 mTLS 监听 tcp://<wg 地址>:2376
#   - dockerd 与它的全部容器（daemon.json cgroup-parent）运行在 kailo.slice（硬内存上限，缺省 48G）；
#     其下 kailo-prod.slice（部署）与 kailo-ci.slice（缺省 44G，OPS-05 2026-11-16 由 40G 提高：CI worker、检查容器、镜像构建，dockerd 默认 cgroup-parent）
# 幂等：重复执行结果不变；只写 Kailo 自己的路径，不碰 /etc/docker、docker.service、默认 docker0/网络。
# 用法（CI 节点 root）：install.sh <tls 目录> [wg 地址...]
#   tls 目录需含 ca.pem server-cert.pem server-key.pem（由 tls.sh 生成）
set -euo pipefail
TLS=${1:?tls dir}; shift
ADDRS=("$@"); [ ${#ADDRS[@]} -gt 0 ] || ADDRS=(10.203.194.2)
# 48G（A-03，2026-11-14，主 Agent 批准）：62G 节点上留 14G 给系统、IntelligenceStation（实测峰值约 2.7G）与 slice 外页缓存；
# 36G 时 slice 内 anon 仅约 11G、文件页 21G，memory.events max 达 186 万次，部署容器的文件页反复回收（sync-service 曾因此被 OOM）。
MEM=${KAILO_SLICE_MEMORY_MAX:-48G}
# OPS-03（2026-11-14）：部署与 CI/构建分 slice，IO 与内存按 slice 隔离（手册「IO 隔离（OPS-03）」）。
#   kailo-prod.slice：部署 compose 项目（up.sh 的 KAILO_CGROUP_PARENT），IO/CPU 权重高，MemoryLow 保护；
#   kailo-ci.slice：dockerd 的默认 cgroup-parent，即 CI 检查容器、镜像构建（BuildKit 执行器、kailo-builder）与临时容器，
#   IO 默认不设上限：2026-11-29 起 Kailo 独占专用盘（WD SN850X 2T），读写上限只为保护与其他项目共用的无 DRAM 系统盘，
#   在专用盘上只会拖慢构建（60M 写上限曾让 CI 写入封顶 60 MB/s）。仍可用下面的变量设置（iocost 见 tools/ci/host-io/setup.sh，
#   IOWeight 仅在启用 iocost/BFQ 时生效）。
CI_MEM=${KAILO_CI_SLICE_MEMORY_MAX:-44G}
PROD_MEM_LOW=${KAILO_PROD_SLICE_MEMORY_LOW:-16G}
PARENT=${KAILO_DOCKERD_CGROUP_PARENT:-kailo-ci.slice}
# CI 读写上限（kailo-ci.slice 合计，作用于 data-root 所在整盘）；空串（默认）则不设。共用系统盘时的标定值见手册 OPS-03。
CI_WBPS=${KAILO_CI_WRITE_BPS-}
CI_WIOPS=${KAILO_CI_WRITE_IOPS-}
CI_RBPS=${KAILO_CI_READ_BPS-}
# default builder 的 GC 策略。OPS-04（2026-11-15）起镜像构建（CI 检查镜像、部署 up.sh）都走 kailo-builder
# （docker-container，状态卷在 4T 盘，GC 见 registry-mirror/buildkitd.toml）；dockerd 自带的 default builder 的缓存在
# Kailo containerd 的快照里（与运行中的镜像同在 Kailo 专用盘），只留零星临时构建用的小上限：上下文 2GB、git 检出 1GB、
# 缓存挂载 3GB、层 3GB，全部记录保留 1GB、上限 10GB。retention/policy.json 的 default 上限须一致。
# 分开限额的原因（A-03）：只写 defaultKeepStorage 时第一条默认规则把上下文与缓存挂载合计压到约 8.3GiB，一次构建上下文
# 就挤掉 apt/bun/cargo 缓存挂载；BuildKit 按最近与使用次数混合淘汰，层要有自己的规则。
# daemon.json 语法（dockerd 29 实测）：filter 写 "type=<值>"（dockerd 自己补成 ==），一条规则只能有一个值，否则 dockerd
# 启动失败（"filters expect only one value"）；keepDuration 对自定义规则不生效，故不写。`dockerd --validate` 查不出这两点，
# 改动后先在 docker:dind 里用同一 builder 段起一次并看 `docker buildx inspect default`。
GC_CONTEXTS=${KAILO_BUILDER_GC_CONTEXTS:-2GB}
GC_GIT=${KAILO_BUILDER_GC_GIT:-1GB}
GC_CACHEMOUNTS=${KAILO_BUILDER_GC_CACHEMOUNTS:-3GB}
GC_LAYERS=${KAILO_BUILDER_GC_LAYERS:-3GB}
GC_RESERVED=${KAILO_BUILDER_GC_RESERVED:-1GB}
GC_MAX=${KAILO_BUILDER_GC_MAX:-10GB}
# 出网：节点不设任何代理，dockerd 直连（路由器 OpenWrt 透明代理负责，OPS-02）。
# Docker Hub 拉取先经本机拉取缓存（tools/ci/registry-mirror，数据在 4T 容量盘）；缓存不可用时 dockerd 自动回退原站。
# 设为空串则不写 registry-mirrors。
MIRROR=${KAILO_DOCKERD_REGISTRY_MIRROR-http://127.0.0.1:55001}
mirrors=
[ -z "$MIRROR" ] || mirrors="
  \"registry-mirrors\": [\"$MIRROR\"],"
ETC=/etc/kailo-docker
CTRD_ETC=/etc/kailo-containerd
CTRD_SOCK=/run/kailo-containerd/containerd.sock
install -d -m 0755 $ETC $CTRD_ETC /var/lib/kailo-docker /var/lib/kailo-containerd
install -d -m 0700 $ETC/tls
# Kailo 自己的 containerd（containerd 2.x 配置第 3 版）：与宿主 containerd 的 root、state、socket 全部分开；
# CRI 不需要；NRI 关闭（默认的 /var/run/nri/nri.sock 与宿主 containerd 冲突）；debug/metrics 不监听。
cat > $CTRD_ETC/config.toml.new <<TOML
version = 3
root = "/var/lib/kailo-containerd"
state = "/run/kailo-containerd"
disabled_plugins = ["io.containerd.grpc.v1.cri", "io.containerd.cri.v1.images", "io.containerd.cri.v1.runtime", "io.containerd.nri.v1.nri"]
[grpc]
  address = "$CTRD_SOCK"
[ttrpc]
  address = "$CTRD_SOCK.ttrpc"
[debug]
  address = ""
[metrics]
  address = ""
TOML
mv $CTRD_ETC/config.toml.new $CTRD_ETC/config.toml
cat > /etc/systemd/system/kailo-containerd.service <<UNIT
[Unit]
Description=Kailo containerd (dedicated to the Kailo dockerd; the system containerd is untouched)
After=local-fs.target network.target
RequiresMountsFor=/var/lib/kailo-containerd
[Service]
Slice=kailo.slice
ExecStartPre=-/sbin/modprobe overlay
ExecStart=/usr/bin/containerd --config $CTRD_ETC/config.toml
Type=notify
Delegate=yes
KillMode=process
Restart=always
RestartSec=5
LimitNPROC=infinity
LimitCORE=infinity
TasksMax=infinity
OOMScoreAdjust=-999
RuntimeDirectory=kailo-containerd
RuntimeDirectoryPreserve=yes
[Install]
WantedBy=multi-user.target
UNIT
for f in ca.pem server-cert.pem server-key.pem; do install -m 0600 "$TLS/$f" $ETC/tls/$f; done
hosts='"unix:///run/kailo-docker/docker.sock"'
for a in "${ADDRS[@]}"; do hosts="$hosts, \"tcp://$a:2376\""; done
cat > $ETC/daemon.json.new <<JSON
{
  "hosts": [$hosts],
  "tlsverify": true,
  "tlscacert": "$ETC/tls/ca.pem",
  "tlscert": "$ETC/tls/server-cert.pem",
  "tlskey": "$ETC/tls/server-key.pem",
  "data-root": "/var/lib/kailo-docker",
  "exec-root": "/run/kailo-docker-exec",
  "pidfile": "/run/kailo-docker.pid",
  "containerd-namespace": "kailo",
  "containerd-plugins-namespace": "kailo-plugins",
  "bridge": "kailo0",
  "iptables": false,
  "ip6tables": false,
  "ip-masq": false,
  "userland-proxy": true,
  "live-restore": true,
  "default-address-pools": [
    {"base": "10.240.0.0/16", "size": 24},
    {"base": "10.241.0.0/16", "size": 24}
  ],
  "log-driver": "json-file",
  "log-opts": {"max-size": "50m", "max-file": "5"},$mirrors
  "cgroup-parent": "$PARENT",
  "builder": {"gc": {"enabled": true, "policy": [
    {"filter": ["type=source.local"], "maxUsedSpace": "$GC_CONTEXTS"},
    {"filter": ["type=source.git.checkout"], "maxUsedSpace": "$GC_GIT"},
    {"filter": ["type=exec.cachemount"], "maxUsedSpace": "$GC_CACHEMOUNTS"},
    {"filter": ["type=regular"], "maxUsedSpace": "$GC_LAYERS"},
    {"reservedSpace": "$GC_RESERVED", "maxUsedSpace": "$GC_MAX"},
    {"all": true, "reservedSpace": "$GC_RESERVED", "maxUsedSpace": "$GC_MAX"}
  ]}}
}
JSON
mv $ETC/daemon.json.new $ETC/daemon.json
cat > /etc/systemd/system/kailo.slice <<UNIT
[Unit]
Description=Kailo workloads (production, components, CI) isolated from other projects on this node
[Slice]
MemoryAccounting=yes
MemoryMax=$MEM
MemorySwapMax=0
CPUWeight=80
UNIT
# data-root 所在整盘（io.max 与 io.weight 只作用于整盘设备）
# findmnt 对 bind mount 给出 "/dev/nvme1n1p1[/kailo-docker]"，去掉方括号部分再查所在整盘
DISK=/dev/$(lsblk -no PKNAME "$(findmnt -no SOURCE -T /var/lib/kailo-docker | sed 's/\[.*//')" | head -n 1)
[ -b "$DISK" ] || { echo "cannot resolve the disk of /var/lib/kailo-docker" >&2; exit 1; }
ci_io=
[ -z "$CI_WBPS" ] || ci_io="$ci_io
IOWriteBandwidthMax=$DISK $CI_WBPS"
[ -z "$CI_WIOPS" ] || ci_io="$ci_io
IOWriteIOPSMax=$DISK $CI_WIOPS"
[ -z "$CI_RBPS" ] || ci_io="$ci_io
IOReadBandwidthMax=$DISK $CI_RBPS"
cat > /etc/systemd/system/kailo-prod.slice <<UNIT
[Unit]
Description=Kailo deployment (compose project kailo; sub-slice of kailo.slice), weighted above CI and builds
[Slice]
MemoryLow=$PROD_MEM_LOW
MemorySwapMax=0
CPUWeight=400
IOWeight=1000
UNIT
cat > /etc/systemd/system/kailo-ci.slice <<UNIT
[Unit]
Description=Kailo CI checks, image builds and ad-hoc containers (sub-slice of kailo.slice; dockerd's cgroup-parent)
[Slice]
MemoryMax=$CI_MEM
MemorySwapMax=0
CPUWeight=50
IOWeight=25$ci_io
UNIT
cat > /usr/local/sbin/kailo-docker-net <<'NET'
#!/bin/sh
# kailo0 bridge + outbound NAT for the Kailo dockerd (which runs with iptables=false).
set -e
ip link show kailo0 >/dev/null 2>&1 || ip link add kailo0 type bridge
ip addr show kailo0 | grep -q 10.239.0.1/16 || ip addr add 10.239.0.1/16 dev kailo0
ip link set kailo0 up
sysctl -qw net.ipv4.ip_forward=1
nft -f - <<'NFT'
table ip kailo_nat
delete table ip kailo_nat
table ip kailo_nat {
  chain kailo_postrouting {
    type nat hook postrouting priority srcnat; policy accept;
    ip saddr { 10.239.0.0/16, 10.240.0.0/15 } ip daddr != { 10.239.0.0/16, 10.240.0.0/15 } masquerade
  }
}
NFT
# Forwarding: when the system dockerd is present its FORWARD policy is DROP and an accept in another nft base chain
# cannot override it, so Kailo subnets are allowed in DOCKER-USER (Docker's chain reserved for user rules; it never
# flushes it). Only Kailo source/destination subnets match, so other projects' traffic is untouched.
CHAIN=DOCKER-USER; iptables -n -L DOCKER-USER >/dev/null 2>&1 || CHAIN=FORWARD
for net in 10.239.0.0/16 10.240.0.0/15; do
  iptables -C $CHAIN -s $net -j ACCEPT 2>/dev/null || iptables -I $CHAIN -s $net -j ACCEPT
  iptables -C $CHAIN -d $net -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT 2>/dev/null || iptables -I $CHAIN -d $net -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT
done
NET
chmod 755 /usr/local/sbin/kailo-docker-net
deps=""; for a in "${ADDRS[@]}"; do case $a in 10.203.193.*) deps="$deps wg-quick@wg-game.service";; 10.203.194.*) deps="$deps wg-quick@wg-game2.service";; esac; done
cat > /etc/systemd/system/kailo-docker.service <<UNIT
[Unit]
Description=Kailo dockerd (isolated second instance; system dockerd untouched)
After=network-online.target kailo-containerd.service$deps
Wants=network-online.target$deps
Requires=kailo-containerd.service
RequiresMountsFor=/var/lib/kailo-docker /var/lib/kailo-ci
[Service]
Slice=kailo.slice
Type=notify
ExecStartPre=/usr/local/sbin/kailo-docker-net
ExecStart=/usr/bin/dockerd --config-file $ETC/daemon.json --containerd=$CTRD_SOCK
ExecReload=/bin/kill -s HUP \$MAINPID
# /run 是 tmpfs：重启后由 systemd 重建 socket 目录（2026-11-29 前只在安装时创建，重启后 dockerd 因目录不存在起不来）
RuntimeDirectory=kailo-docker
RuntimeDirectoryPreserve=yes
TimeoutStartSec=120
Restart=always
RestartSec=5
LimitNOFILE=1048576
Delegate=yes
KillMode=process
OOMScoreAdjust=-300
[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now kailo-containerd.service kailo-docker.service
for i in $(seq 1 30); do [ -S /run/kailo-docker/docker.sock ] && break; sleep 1; done
DOCKER_HOST=unix:///run/kailo-docker/docker.sock docker info --format 'kailo dockerd {{.ServerVersion}} root={{.DockerRootDir}} cgroup={{.CgroupDriver}}'
