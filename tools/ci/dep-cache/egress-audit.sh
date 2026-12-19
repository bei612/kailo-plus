#!/usr/bin/env bash
# CI 节点出网巡检（2026-11-29）：每个上游直连一次、每个本地缓存（tools/ci/dep-cache、registry-mirror、release-registry）
# 端到端取一次，打印 HTTP 码与耗时。根路径的 401/403/404 属正常（registry 要鉴权、对象存储根不可列）。
# 用法（CI 节点）：tools/ci/dep-cache/egress-audit.sh
t() { local name=$1 url=$2; shift 2; local r; r=$(curl -sS -o /dev/null -m 30 -w "%{http_code} %{time_total}" "$@" "$url" 2>&1 | tail -1); printf '%-38s %s\n' "$name" "$r"; }
echo "== upstreams (direct)"
t pypi.org-simple https://pypi.org/simple/six/
t files.pythonhosted.org https://files.pythonhosted.org/packages/b7/ce/149a00dd41f10bc29e5921b496af8b574d8413afcd5e30dfa0ed46c2cc5e/six-1.17.0-py2.py3-none-any.whl
t aliyun-pypi https://mirrors.aliyun.com/pypi/simple/six/
t download.pytorch.org https://download.pytorch.org/whl/cpu/torch/
t hf-mirror.com https://hf-mirror.com/api/models/bert-base-uncased
t npmmirror https://registry.npmmirror.com/react
t tencent-npm https://mirrors.cloud.tencent.com/npm/react
t index.crates.io https://index.crates.io/config.json
t static.crates.io https://static.crates.io/crates/serde/serde-1.0.200.crate -L
t proxy.golang.org https://proxy.golang.org/github.com/google/uuid/@v/list
t sum.golang.org https://sum.golang.org/lookup/github.com/google/uuid@v1.6.0
t github.com https://github.com/
t api.github.com https://api.github.com/rate_limit
t codeload.github.com https://codeload.github.com/
t objects.githubusercontent.com https://objects.githubusercontent.com/
t release-assets https://release-assets.githubusercontent.com/
t github-release-dl https://github.com/astral-sh/uv/releases/download/0.9.7/uv-x86_64-unknown-linux-gnu.tar.gz.sha256 -L
t repo1.maven.org https://repo1.maven.org/maven2/
t aliyun-maven-central https://maven.aliyun.com/repository/central/javax/annotation/javax.annotation-api/1.3.2/javax.annotation-api-1.3.2.pom
t static.rust-lang.org https://static.rust-lang.org/dist/channel-rust-stable.toml.sha256
t nodejs.org https://nodejs.org/dist/index.json
t artifacts.opensearch.org https://artifacts.opensearch.org/
t dl.google.com https://dl.google.com/dl/android/maven2/com/android/tools/build/gradle/maven-metadata.xml
t plugins.gradle.org https://plugins.gradle.org/m2/
t jitpack.io https://jitpack.io/
t deb.debian.org http://deb.debian.org/debian/dists/bookworm/Release
t tuna-debian http://mirrors.tuna.tsinghua.edu.cn/debian/dists/bookworm/Release
t registry-1.docker.io https://registry-1.docker.io/v2/
t ghcr.io https://ghcr.io/v2/
t quay.io https://quay.io/v2/
t gcr.io https://gcr.io/v2/
echo "== local caches (end to end)"
t npm-cache http://10.239.0.1:55002/react --noproxy '*'
t go-cache http://10.239.0.1:55003/github.com/google/uuid/@v/list --noproxy '*'
t crates-index http://10.239.0.1:55007/index/se/rd/serde --noproxy '*'
t crates-file http://10.239.0.1:55007/crates/serde/1.0.200.crate --noproxy '*'
t files-debian http://10.239.0.1:55008/debian/dists/bookworm/Release --noproxy '*'
t files-github http://10.239.0.1:55008/github.com/astral-sh/uv/releases/download/0.9.7/uv-x86_64-unknown-linux-gnu.tar.gz.sha256 --noproxy '*'
t files-maven-central http://10.239.0.1:55008/repo1.maven.org/maven2/javax/annotation/javax.annotation-api/1.3.2/javax.annotation-api-1.3.2.pom --noproxy '*'
t files-google-maven http://10.239.0.1:55008/dl.google.com/dl/android/maven2/com/android/tools/build/gradle/8.11.0/gradle-8.11.0.pom --noproxy '*'
t pypi-cache http://10.239.0.1:55011/index/attrs/ --noproxy '*'
t torch-cache http://10.239.0.1:55013/index/torch/ --noproxy '*'
t hf-cache http://10.239.0.1:55012/api/models/bert-base-uncased --noproxy '*'
t sccache-webdav http://10.239.0.1:55010/ --noproxy '*'
t registry-55000 http://127.0.0.1:55000/v2/ --noproxy '*'
t hub-mirror-55001 http://127.0.0.1:55001/v2/ --noproxy '*'
t ghcr-mirror-55004 http://127.0.0.1:55004/v2/ --noproxy '*'
t quay-mirror-55005 http://127.0.0.1:55005/v2/ --noproxy '*'
t gcr-mirror-55006 http://127.0.0.1:55006/v2/ --noproxy '*'
git ls-remote git://10.239.0.1:55009/ >/dev/null 2>&1; echo "git-mirror-55009 rc=$?"
