#!/usr/bin/env python3
"""把 POSIX shell 脚本统一规范为 LF 行尾。

Windows git clone 若把 .sh 检出成 CRLF，容器内 shebang 会变成
#!/usr/bin/env bash\\r，直接导致 `env: 'bash\\r': No such file or directory`
和容器 Restarting (127)。本脚本在镜像构建前就地修复宿主机脚本行尾。
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGETS = [ROOT / "docker" / "entrypoint.sh", *sorted((ROOT / "scripts").glob("*.sh"))]


def main() -> int:
    changed: list[str] = []
    for path in TARGETS:
        if not path.is_file():
            continue
        raw = path.read_bytes()
        fixed = raw.replace(b"\r\n", b"\n")
        if fixed != raw:
            path.write_bytes(fixed)
            changed.append(path.relative_to(ROOT).as_posix())
    print("[fix_eol] " + (", ".join(changed) if changed else "shell 脚本行尾均为 LF"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
