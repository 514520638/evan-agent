#!/usr/bin/env bash
# [POS] 基于固定本地运行环境生成版本化代码镜像。
# [INPUT] CI 代码包、现有 Agent 镜像及其锁定依赖。
# [OUTPUT] evan-agent:SHA；依赖不符时终止，不操作运行中的服务。
set -Eeuo pipefail
incoming=${1:?Incoming directory required}
sha=${2:?Commit required}
[[ "$sha" =~ ^[a-f0-9]{40}$ ]]
stage="$incoming/code"
mkdir "$stage"
tar -xzf "$incoming/code.tar.gz" -C "$stage"
runtime=${RUNTIME_IMAGE:?Missing verified runtime}
[[ "$runtime" =~ ^evan-agent-runtime:([a-f0-9]{64})$ ]]
expected=${BASH_REMATCH[1]}
docker image inspect "$runtime" >/dev/null
# CentOS 无需安装 Python。使用镜像内 Python 比对已安装依赖和本次提交。
for root in /app /incoming/code; do
  actual=$(docker run --rm --network none --user 0:0 --memory 64m \
    -v "$incoming:/incoming:ro" --entrypoint python "$runtime" \
    /incoming/runtime-key.py "$root" /incoming/code/Dockerfile)
  [[ "$actual" == "$expected" ]] || {
    echo 'Runtime dependencies differ. Provision a matching runtime image before publishing; current service was not changed.' >&2
    exit 1
  }
done
echo "Using verified local runtime: $runtime"
# 本地固定标签且禁用拉取；仅删除旧源码、复制新源码，不执行 uv/pip。
DOCKER_BUILDKIT=0 timeout 180s docker build --pull=false --network=none \
  --build-arg "RUNTIME_IMAGE=$runtime" -f "$incoming/Dockerfile.code" \
  -t "evan-agent:$sha" "$stage"
docker run --rm --network none --memory 256m --entrypoint python "evan-agent:$sha" \
  -c 'import evan_agent.api; import evan_agent.main; print("Code image import check passed")'
