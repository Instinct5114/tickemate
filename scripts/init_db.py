"""初始化数据库：建表 + 灌种子数据。

用法：
    python scripts/init_db.py            # 幂等，重复执行安全
    python scripts/init_db.py --reset    # 先删表再建，本地调试用
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.db import init_db  # noqa: E402


def main() -> None:
    reset = "--reset" in sys.argv
    init_db(reset=reset)
    from src.config import settings
    from src.db import ticket_stats

    stats = ticket_stats()
    print(f"数据库就绪：{settings.sqlite_path}")
    print(f"工单 {stats['total']} 条，分布：{stats['by_category']}")


if __name__ == "__main__":
    main()
