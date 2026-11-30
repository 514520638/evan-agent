"""检查 Git 跟踪文件与构建产物；仅输出位置，绝不打印匹配的凭据。"""
from pathlib import Path
import re
import subprocess
import sys

root = Path(__file__).resolve().parents[1]
patterns = (
    re.compile(rb'\bsk-[A-Za-z0-9_-]{24,}'),
    re.compile(rb'-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----'),
)

def findings(path, data):
    """返回风险类型及行号，避免密钥进入 CI 日志。"""
    result = []
    for pattern in patterns:
        for match in pattern.finditer(data):
            result.append(('credential', data[:match.start()].count(b'\n') + 1))
    if path.name.endswith('.env.example') or path.name == '.env.example':
        for index, line in enumerate(data.decode(errors='replace').splitlines(), 1):
            key, sep, value = line.partition('=')
            if sep and not key.strip().startswith('#') and re.search(r'PASSWORD|SECRET|API_KEY|TOKEN_KEY|ACCESS_CODE', key, re.I):
                value = value.strip().strip('\"\'')
                placeholder = not value or value.startswith(('your-', 'your_', 'YOUR_', '${', '请', '你的'))
                if not placeholder:
                    result.append(('nonempty secret in template', index))
    return result

def main():
    files = [root / p.decode() for p in subprocess.check_output(['git', 'ls-files', '-z'], cwd=root).split(b'\0') if p]
    staged = "--staged" in sys.argv[1:]
    for directory in [arg for arg in sys.argv[1:] if arg != "--staged"]:
        files.extend(p for p in (root / directory).rglob('*') if p.is_file())
    failed = False
    for path in sorted(set(files)):
        if not path.is_file():
            continue
        relative = path.relative_to(root)
        if ((path.name.startswith('.env') or path.name.endswith('.env')) and not path.name.endswith('.example')) or path.suffix in ('.pem', '.key', '.sqlite', '.sqlite3', '.db'):
            print(f'{relative}: forbidden credential/data file'); failed = True
        if path.stat().st_size > 20 * 1024 * 1024:
            continue
        data = subprocess.check_output(["git", "show", ":" + str(relative)], cwd=root) if staged else path.read_bytes()
        for kind, line in findings(path, data):
            print(f'{relative}:{line}: {kind}'); failed = True
    if failed:
        raise SystemExit(1)
    print('Secret hygiene check passed (heuristic; not a guarantee).')

if __name__ == '__main__':
    main()
