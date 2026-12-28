"""生成生产用 AUTH_USERS 配置行（PBKDF2-HMAC-SHA256，密码不明文落盘）。

用法：
    python3.11 scripts/gen_user_hash.py admin admin
    python3.11 scripts/gen_user_hash.py operator operator
    python3.11 scripts/gen_user_hash.py viewer viewer
把输出粘贴到 .env 的 AUTH_USERS= 中，多个用户用英文逗号分隔。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.auth_users import VALID_ROLES, hash_password  # noqa: E402


def main() -> int:
    if len(sys.argv) != 3 or sys.argv[1] not in VALID_ROLES:
        print("用法: python3.11 scripts/gen_user_hash.py <admin|operator|viewer> <密码>")
        return 1
    role, password = sys.argv[1], sys.argv[2]
    if len(password) < 12:
        print("警告：生产密码建议不少于 12 位且包含大小写、数字与符号", file=sys.stderr)
    print(f"{role}:{role}:{hash_password(password)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
