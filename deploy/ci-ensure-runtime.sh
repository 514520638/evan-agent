#!/usr/bin/env bash
# INPUT: CI 的代码、运行镜像及 SSH 部署配置。OUTPUT: 已核验的本地运行环境。
set -Eeuo pipefail
phase=${1:?Missing phase}
runtime=${RUNTIME_IMAGE:?Missing runtime image tag}
[[ "$runtime" =~ ^evan-agent-runtime:[a-f0-9]{64}$ ]]
server="root@${HOST:?}"
ssh_cmd=(ssh -i ~/.ssh/deploy -o BatchMode=yes -o StrictHostKeyChecking=yes)
cache=/opt/evan-agent/cache/runtime-transfer
case "$phase" in
  check)
    # 对旧算法使用相同输入的已有镜像直接加标签，避免升级发布脚本触发全量传输。
    legacy=$(sha256sum uv.lock pyproject.toml Dockerfile | sha256sum | cut -d' ' -f1)
    state=$("${ssh_cmd[@]}" "$server" "if docker image inspect '$runtime' >/dev/null 2>&1; then echo present; elif docker image inspect evan-agent-runtime:$legacy >/dev/null 2>&1; then docker tag evan-agent-runtime:$legacy '$runtime' && echo present; else echo missing; fi")
    [[ "$state" == present || "$state" == missing ]]
    echo "Runtime cache: $state"
    echo "state=$state" >> "$GITHUB_OUTPUT"
    ;;
  export)
    docker run --rm --network none --entrypoint sh "$runtime" -ec \
      'python -c "import pypdf, xlrd, defusedxml, evan_agent.api"; command -v pdftoppm; tesseract --list-langs | grep -Fx chi_sim'
    mkdir runtime-export
    docker save "$runtime" | tar -xf - -C runtime-export
    du -sh runtime-export
    ;;
  upload)
    # 固定缓存目录允许跨工作流续传。rsync 逐文件校验并在传完后清理旧层。
    "${ssh_cmd[@]}" "$server" "install -d -m 700 '$cache'"
    for attempt in 1 2 3; do
      if rsync -rtzc --delete-after --partial-dir=.rsync-partial --timeout=90 \
        --info=progress2 --stats -e "${ssh_cmd[*]}" runtime-export/ "$server:$cache/"; then
        exit 0
      fi
      echo "Layer upload interrupted (attempt $attempt/3)" >&2
    done
    exit 1
    ;;
  import)
    expected=$(docker image inspect --format '{{.Id}}' "$runtime")
    # Docker 26 经典存储返回配置摘要，containerd 可能返回镜像清单摘要。
    config_file=$(jq -er --arg tag "$runtime" '.[] | select(.RepoTags | index($tag)) | .Config' runtime-export/manifest.json)
    [[ "$config_file" =~ ^(blobs/sha256/[a-f0-9]{64}|[a-f0-9]{64}\.json)$ ]]
    config_id="sha256:$(sha256sum "runtime-export/$config_file" | cut -d' ' -f1)"
    [[ "$expected" =~ ^sha256:[a-f0-9]{64}$ && "$config_id" =~ ^sha256:[a-f0-9]{64}$ ]]
    "${ssh_cmd[@]}" "$server" "set -eo pipefail; cd '$cache'; tar --exclude=.rsync-partial -cf - -- * | docker load; actual=\$(docker image inspect --format '{{.Id}}' '$runtime'); [[ \"\$actual\" == '$expected' || \"\$actual\" == '$config_id' ]]"
    ;;
  *) exit 2 ;;
esac
