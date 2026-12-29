"""把知识库片段与模型输出清洗成自然的纯文本。

知识库源文件是 Markdown 结构（二级标题切块、加粗、列表），模型输出也偶尔
带 Markdown 或内部来源标注；但页面与客户看到的只能是自然语言。所有进入
`TicketOut` 的展示文本、以及草稿/追问/审核问题，都在这里统一去掉排版符号，
保留原文语义与段落，不改变内部索引、证据锚定和审计快照中的原始数据。
"""
from __future__ import annotations

import re
from difflib import SequenceMatcher

_CJK = "\u4e00-\u9fff"

_AUTOLINK = re.compile(r"<((?:https?|mailto):[^>\s]+)>", re.I)
_HTML_BR = re.compile(r"<br\s*/?>", re.I)
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)
_HTML_TAG = re.compile(r"</?[A-Za-z][^>]*>")
_SOURCE_TAG = re.compile(r"[\[【]\s*来源\s*[:：][^\]】]*[\]】]")
_IMAGE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_FENCE = re.compile(r"(?m)^\s*```[^\n]*$")
_TABLE_SEP = re.compile(r"(?m)^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?\s*$")
_TABLE_ROW = re.compile(r"(?m)^[ \t]*\|(.+?)\|[ \t]*$")
_HEADING = re.compile(r"^\s{0,3}#{1,6}(?=\s|[^\x00-\x7F])\s*")
_HEADING_TRAIL = re.compile(r"\s+#+\s*$")
_BLOCKQUOTE = re.compile(r"^\s*(?:>\s?)+")
_HR = re.compile(r"^\s*(?:[-*_]\s*){3,}\s*$")
_TASK = re.compile(r"^\s*[-*+]\s+\[[ xX]\]\s+")
_UL = re.compile(r"^\s*[-*+]\s+")
_OL = re.compile(r"^\s*\d+[.)]\s+")
_BOLD = re.compile(r"\*\*(?!\s)([^\n*]+?)\*\*")
_BOLD_UNDER = re.compile(r"__(?!\s)([^\n_]+?)__")
_STRIKE = re.compile(r"~~(?!\s)([^\n~]+?)~~")
_ITALIC_STAR = re.compile(
    rf"(?<![0-9A-Za-z*])\*(?!\s)([^*\n]*[{_CJK}][^*\n]*?)(?<!\s)\*(?![0-9A-Za-z*])"
)
_INLINE_CODE = re.compile(r"`([^`\n]+)`")
_ESCAPE = re.compile(r"\\([\\`*_{}\[\]()#+\-.!>])")


def _table_row(match: re.Match) -> str:
    cells = [c.strip() for c in match.group(1).split("|")]
    return "、".join(c for c in cells if c)


def _keep_markup_identifier(match: re.Match, inner: str) -> str:
    """下划线强调只处理中文或含空格的内容，避免误伤 __init__ 这类标识符。"""
    if re.search(rf"[{_CJK}\s]", inner):
        return inner
    return match.group(0)


def to_plain_text(text: str | None) -> str:
    """把 Markdown 风格的文本转成自然语言纯文本，幂等且保留原有换行。"""
    s = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    s = _FENCE.sub("", s)
    s = _AUTOLINK.sub(r"\1", s)
    s = _HTML_BR.sub("\n", s)
    s = _HTML_COMMENT.sub("", s)
    s = _SOURCE_TAG.sub("", s)
    s = _IMAGE.sub(r"\1", s)
    s = _LINK.sub(r"\1", s)
    s = _TABLE_SEP.sub("", s)
    s = _TABLE_ROW.sub(_table_row, s)

    lines: list[str] = []
    for line in s.split("\n"):
        heading = _HEADING.match(line)
        if heading:
            line = line[heading.end():]
            line = _HEADING_TRAIL.sub("", line)
        line = _BLOCKQUOTE.sub("", line)
        if _HR.match(line):
            line = ""
        line = _TASK.sub("", line)
        line = _UL.sub("", line)
        line = _OL.sub("", line)
        lines.append(line)
    s = "\n".join(lines)

    s = _BOLD.sub(r"\1", s)
    s = _BOLD_UNDER.sub(lambda m: _keep_markup_identifier(m, m.group(1)), s)
    s = _STRIKE.sub(r"\1", s)
    s = _ITALIC_STAR.sub(r"\1", s)
    s = _INLINE_CODE.sub(r"\1", s)
    s = _HTML_TAG.sub("", s)
    s = _ESCAPE.sub(r"\1", s)
    # 截断/拼接可能留下未配对的强调符号或标题井号，同样不能出现在页面上。
    s = s.replace("**", "")
    s = re.sub(r"#{2,}\s*", "", s)

    s = re.sub(r"[ \t]+\n", "\n", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def source_label(source: str | None) -> str:
    """把内部来源标识换成页面可读的自然名称。

    ``账号问题.md#收不到验证码`` → ``账号问题 · 收不到验证码``。
    审计快照与证据链仍保留原始 source，只有展示层使用这个标签。
    """
    s = str(source or "").strip()
    if not s:
        return "知识库"
    name, _, section = s.partition("#")
    name = re.sub(r"\.(?:md|markdown|txt|json)$", "", name.strip(), flags=re.I)
    section = section.strip()
    if name and section:
        return f"{name} · {section}"
    return name or section or "知识库"


def reply_similarity(left: str | None, right: str | None) -> float:
    """两段客服回复的相似度（0~1），用于拦截 AI 逐字复读上一轮话术。"""
    def _norm(s: str | None) -> str:
        return re.sub(r"\s+", "", to_plain_text(s))

    a, b = _norm(left), _norm(right)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return SequenceMatcher(None, a, b).ratio()
