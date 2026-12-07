"""计算影响运行环境的输入摘要。CI 和容器校验共用此算法。"""
import hashlib
import json
import sys
import tomllib
from pathlib import Path


def runtime_key(root: Path, recipe: Path) -> str:
    config = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    # 简介仅用于展示。保留入口、构建配置等字段，以免复用不兼容的安装。
    config["project"].pop("description", None)
    inputs = [
        json.dumps(config, sort_keys=True, separators=(",", ":")).encode(),
        (root / "uv.lock").read_bytes(),
        recipe.read_bytes(),
    ]
    return hashlib.sha256(b"".join(hashlib.sha256(item).digest() for item in inputs)).hexdigest()


if __name__ == "__main__":
    print(runtime_key(Path(sys.argv[1]), Path(sys.argv[2])))
