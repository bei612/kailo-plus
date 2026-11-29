#!/usr/bin/env bash
# Kailo 专用数据盘（2026-11-29，CI 节点加装 WD SN850X 2T）：Kailo 的全部本地数据都在这块盘上，系统盘（512G 无 DRAM NVMe）
# 只留给系统与其他项目。幂等，root 执行：tools/ci/kailo-storage/setup.sh [apply|status]
#
# 布局：盘以文件系统标签 kailo-nvme 挂到 /volumes/kailo-nvme，下面每个目录 bind 回 Kailo 一直使用的路径，脚本、配置与
# compose 文件里的路径都不变：
#   /volumes/kailo-nvme/kailo-docker      -> /var/lib/kailo-docker      Kailo dockerd data-root（卷、容器、builder 状态）
#   /volumes/kailo-nvme/kailo-containerd  -> /var/lib/kailo-containerd  Kailo containerd（镜像内容与快照，kailo-docker/install.sh）
#   /volumes/kailo-nvme/kailo-ci          -> /var/lib/kailo-ci          CI 状态、ci-fs 镜像文件、BuildKit、node_modules 快照
#   /volumes/kailo-nvme/kailo             -> /volumes/kailo             运行副本、部署检出与状态目录、验收
# 4T 盘上的容量型目录（registry、artifacts、minio、下载缓存）照旧是 /etc/fstab 里叠在这些路径下面的 bind mount；本脚本把
# 自己的条目放在它们之前，systemd 按路径前缀先挂父目录。
#
# 首次迁移（数据原在系统盘）按 CI-CD 手册「Kailo 专用盘」：暂停队列、停 kailo-docker 与 CI 单元、卸下叠在上面的挂载、
# rsync -aHAXSx 到盘上、原目录改名为 *.pre-nvme2t、执行本脚本 apply、mount -a，核对后删除改名的旧目录。
set -euo pipefail
cmd=${1:-apply}
LABEL=${KAILO_DATA_LABEL:-kailo-nvme}
ROOT=${KAILO_DATA_ROOT:-/volumes/kailo-nvme}
BINDS=(
  "kailo-docker:/var/lib/kailo-docker"
  "kailo-containerd:/var/lib/kailo-containerd"
  "kailo-ci:/var/lib/kailo-ci"
  "kailo:/volumes/kailo"
)

status() {
  findmnt -no SOURCE,SIZE,USED,AVAIL "$ROOT" || echo "$ROOT not mounted"
  for b in "${BINDS[@]}"; do
    local dst=${b#*:}
    printf '%-28s %s\n' "$dst" "$(findmnt -no SOURCE "$dst" 2>/dev/null || echo 'NOT MOUNTED')"
  done
}

if [ "$cmd" = status ]; then status; exit 0; fi
[ "$cmd" = apply ] || { echo "usage: $0 [apply|status]" >&2; exit 2; }
[ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 1; }
dev=$(blkid -L "$LABEL") || { echo "no file system labelled $LABEL (mkfs.xfs -L $LABEL <partition>)" >&2; exit 1; }
uuid=$(blkid -s UUID -o value "$dev")

lines="UUID=$uuid $ROOT xfs defaults,noatime 0 2"
for b in "${BINDS[@]}"; do
  lines="$lines
$ROOT/${b%%:*} ${b#*:} none bind,x-systemd.requires-mounts-for=$ROOT 0 0"
done
# 旧条目（同一挂载点）先去掉，新条目插在第一条以这些路径为前缀的挂载之前
want=$(printf '%s\n' "$ROOT" "${BINDS[@]#*:}")
new=$(mktemp)
awk -v want="$want" -v lines="$lines" '
  BEGIN { n = split(want, w, "\n"); for (i = 1; i <= n; i++) mine[w[i]] = 1 }
  /^[[:space:]]*#/ || NF < 2 { print; next }
  ($2 in mine) { next }
  !done { for (i = 1; i <= n; i++) if (index($2, w[i] "/") == 1 || index($1, w[i] "/") == 1) { print lines; done = 1; break } }
  { print }
  END { if (!done) print lines }
' /etc/fstab >"$new"
if ! cmp -s "$new" /etc/fstab; then
  cp -p /etc/fstab "/etc/fstab.bak-$(date +%Y%m%d%H%M%S)-kailo-storage"
  install -m 0644 "$new" /etc/fstab
fi
rm -f "$new"
systemctl daemon-reload
install -d "$ROOT"
findmnt -n "$ROOT" >/dev/null || mount "$ROOT"
for b in "${BINDS[@]}"; do
  src=$ROOT/${b%%:*} dst=${b#*:}
  install -d "$src" "$dst"
  findmnt -n "$dst" >/dev/null || mount "$dst"
done
status
