"""重建知识库索引。改完 data/kb 里的文档后要跑一次。

用法：
    python scripts/build_kb.py                    # 按 .env 里的后端构建
    EMBEDDING_BACKEND=keyword python scripts/build_kb.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.config import settings  # noqa: E402
from src.rag import build_index, load_kb_chunks  # noqa: E402


def main() -> None:
    chunks = load_kb_chunks()
    print(f"从 {settings.kb_dir} 读到 {len(chunks)} 个片段")
    info = build_index()
    print(f"索引构建完成：后端={info['backend']}，片段={info['chunks']}")


if __name__ == "__main__":
    main()
