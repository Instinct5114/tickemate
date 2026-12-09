"""演示首页的静态资源定位。

历史背景：页面最初作为一个 400 行的 HTML 字符串内嵌在本文件里，
改一个按钮颜色都要重新编译 Python/重启容器。现在拆到 web/demo.html，
前后端真正分离：改样式只改 HTML，不碰 Python 代码。

api.py 用 FileResponse 直接从磁盘提供该文件，热更新无需重启。
"""
from __future__ import annotations

from pathlib import Path

# web/ 位于项目根，src/ 的上一级
_HTML_PATH = Path(__file__).resolve().parent.parent / "web" / "demo.html"


def demo_html_path() -> Path:
    """返回演示页 HTML 路径。"""
    return _HTML_PATH


def load_demo_html() -> str:
    """读取演示页 HTML（供测试/无 FileResponse 场景使用）。"""
    return _HTML_PATH.read_text(encoding="utf-8")


# 向后兼容：仍暴露 DEMO_HTML（模块加载时读一次）。
# API 走 FileResponse 实时读盘，这个常量主要给旧代码/测试用。
DEMO_HTML = load_demo_html()
