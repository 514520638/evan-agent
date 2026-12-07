#!/usr/bin/env bash
# 在 Actions runner 构建运行环境。只有依赖或基础镜像配方变化时才上传完整镜像。
set -Eeuo pipefail
remote=${1:?Missing deployment directory}
[[ "$remote" =~ ^/tmp/evan-agent-ci-[a-f0-9]{40}-[0-9]+-[0-9]+$ ]]
fingerprint=$(sha256sum uv.lock pyproject.toml Dockerfile | sha256sum | cut -d' ' -f1)
runtime="evan-agent-runtime:$fingerprint"
ssh_args=(-i ~/.ssh/deploy -o BatchMode=yes -o StrictHostKeyChecking=yes "root@${HOST:?}")
state=$(ssh "${ssh_args[@]}" "if docker image inspect '$runtime' >/dev/null 2>&1; then echo present; else echo missing; fi")
case "$state" in
  present) echo "Using cached runtime $runtime"; exit 0 ;;
  missing) echo "Building runtime $runtime" ;;
  *) echo "Unexpected runtime check response" >&2; exit 1 ;;
esac

docker build --platform linux/amd64 -t "$runtime" .
docker run --rm --network none --entrypoint sh "$runtime" -ec \
  'python -c "import pypdf, xlrd, defusedxml, evan_agent.api"; command -v pdftoppm; tesseract --list-langs | grep -Fx chi_sim'
docker save "$runtime" | gzip -1 > runtime.tar.gz
sha256sum runtime.tar.gz > runtime.tar.gz.sha256
bash deploy/ci-upload.sh "$remote" runtime.tar.gz runtime.tar.gz.sha256
ssh "${ssh_args[@]}" "cd '$remote' && sha256sum -c runtime.tar.gz.sha256 && docker load -i runtime.tar.gz && docker image inspect '$runtime' >/dev/null && rm -- runtime.tar.gz runtime.tar.gz.sha256"
