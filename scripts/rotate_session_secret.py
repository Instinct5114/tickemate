"""生成新的会话签名密钥（与 API_KEYS 独立），用于配置驱动轮换。

用法：
    python scripts/rotate_session_secret.py                # 生成新密钥
    python scripts/rotate_session_secret.py --previous K   # 生成新密钥并保留旧值做平滑轮换

若 SECRET_BACKEND=http（生产第 5 步），请在 KMS/Vault 侧把新值放在 SESSION_SECRET
的第一位、旧值放在后位（逗号分隔），再由管理员调用 POST /session/secrets/refresh
或等待 SECRET_KMS_TTL 自动刷新；密钥明文无需进入任何 .env 文件。

把输出写入 .env 的 SESSION_SECRET 后重启 api 容器：
- 形如 `SESSION_SECRET=<new>,<old>`：新会话用 new 签发，old 仅用于验签旧会话；
- 等旧会话全部过期（默认 8 小时）或需要强制下线时，删掉 `,<old>` 并重启即全部失效。
"""
from __future__ import annotations

import argparse
import secrets


def main() -> None:
    parser = argparse.ArgumentParser(description="生成会话签名密钥（独立于 API_KEYS）")
    parser.add_argument("--previous", default="", help="旧密钥（可选，放在后位仅验签，用于平滑轮换）")
    parser.add_argument("--bytes", type=int, default=32, help="随机字节数，默认 32（64 位十六进制）")
    args = parser.parse_args()
    if args.bytes < 16:
        raise SystemExit("字节数过小：至少 16 字节（32 位十六进制）")
    new_secret = secrets.token_hex(args.bytes)
    value = f"{new_secret},{args.previous.strip()}" if args.previous.strip() else new_secret
    print("新会话签名密钥（写入 .env，不要提交到仓库）：")
    print(f"SESSION_SECRET={value}")
    print()
    print("生效方式：保存 .env 后重启 api 容器：")
    print("  docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --force-recreate api")
    print("校验：打开页面后 GET /health 看 auth.session_key_id 是否已变为新 kid；旧会话在旧值保留期间仍可用。")


if __name__ == "__main__":
    main()
