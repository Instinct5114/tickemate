"""审核依据锚定：草稿里每个金额/时效/数量/承诺必须能回溯到检索片段或工具结果原文。

设计动机：
  草稿由领域专家 LLM 生成，审核若也由同一个 LLM 判"有没有编造数字"，
  等于让模型自己监督自己——同一个盲区会同时放过两版草稿。
  本模块提供**确定性规则硬校验**：不调用模型，逐条把草稿中的可验证事实
  与证据池原文做规范化字面匹配，命中即附证据链，未命中即拦截。
  它在 selfcheck_node 中是不可被 LLM 结论覆盖的兜底。
"""
from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import asdict, dataclass, field
from typing import Any

# 可验证事实：只抽"带单位"的数字，避免把订单号、步骤序号误当事实
CLAIM_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("money", re.compile(r"(?:¥|￥)?\d+(?:\.\d+)?\s*(?:元|块钱|块|人民币)")),
    ("duration", re.compile(
        r"\d+(?:\.\d+)?(?:\s*[~\-—–至到]\s*\d+(?:\.\d+)?)?\s*"
        r"(?:个工作日|工作小时|小时|分钟|天|周|个月|月|年)"
    )),
    ("count", re.compile(r"\d+\s*(?:次|单|件|笔)")),
]

# 绝对化/差异化承诺：必须在证据池里有字面依据，否则视为编造承诺
COMMITMENT_TERMS: tuple[str, ...] = (
    "必赔", "保证", "无条件", "100%", "绝对", "包赔", "必然",
    "全额赔付", "全额退款", "免费补偿", "额外补偿", "额外赔付",
    "立即到账", "马上到账", "秒到账", "立即退款", "马上退款",
    "一定赔", "一定补偿", "包退", "必退",
)

# 与 SELFCHECK_SYSTEM 第 5 条一致：草稿不得带 Markdown 或来源标注
_FORMAT_ISSUES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\*\*"), "草稿含 Markdown 加粗标记"),
    (re.compile(r"(?m)^\s*#{1,6}\s"), "草稿含 Markdown 标题"),
    (re.compile(r"(?m)^\s*[-*]\s"), "草稿含 Markdown 列表"),
    (re.compile(r"\[来源[:：]"), "草稿含 [来源：xxx] 内部标注"),
]

_KIND_LABEL = {
    "money": "金额",
    "duration": "时效",
    "count": "数量",
    "commitment": "承诺",
}


def normalize(text: str) -> str:
    """全角→半角、去空白、统一范围连接符。

    知识库常写「1 至 3 个工作日」，草稿常写「1-3 个工作日」——
    必须先去空白再统一「至/到/~/～/—」，否则会出现合法表达被误判编造。
    """
    s = unicodedata.normalize("NFKC", text or "")
    s = re.sub(r"\s+", "", s)
    s = re.sub(r"(?<=[0-9])[至到](?=[0-9])", "-", s)
    return s.replace("～", "-").replace("~", "-").replace("—", "-").replace("–", "-")


@dataclass
class ClaimEvidence:
    text: str                     # 草稿原文中的事实片段
    kind: str                     # money / duration / count / commitment
    anchored: bool
    source: str = ""              # 命中来源（文件名#条款 或 tool:xxx）
    evidence_excerpt: str = ""    # 命中的原文片段，构成证据链
    reason: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class EvidenceReport:
    claims: list[ClaimEvidence] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    passed: bool = True

    def to_dict(self) -> dict:
        return {
            "passed": self.passed,
            "total_claims": len(self.claims),
            "anchored": sum(1 for c in self.claims if c.anchored),
            "unanchored": [c.to_dict() for c in self.claims if not c.anchored],
            "chains": [c.to_dict() for c in self.claims if c.anchored],
            "issues": list(self.issues),
        }


def build_evidence_pool(
    hits: list[Any], tool_results: list[dict] | None = None
) -> list[tuple[str, str]]:
    """把 KB 命中片段与工具结果整理成 [(source, 原文)] 证据池。"""
    pool: list[tuple[str, str]] = []
    for h in hits or []:
        text = h.get("text", "") if isinstance(h, dict) else getattr(h, "text", "")
        source = h.get("source", "") if isinstance(h, dict) else getattr(h, "source", "")
        if text:
            pool.append((source or "kb", text))
    for r in tool_results or []:
        res = r.get("result", "") if isinstance(r, dict) else getattr(r, "result", "")
        tool = r.get("tool", "tool") if isinstance(r, dict) else getattr(r, "tool", "tool")
        if isinstance(res, (dict, list)):
            res = json.dumps(res, ensure_ascii=False)
        if res:
            pool.append((f"tool:{tool}", str(res)))
    return pool


# 承诺词前的否定语境：「没法保证」「不能承诺」是在拒绝承诺，不是给出承诺
_NEGATION = ("没法", "无法", "不能", "不会", "不予", "拒绝", "不是", "不", "没", "未", "别")


def _is_negated(norm_draft: str, pos: int) -> bool:
    prefix = norm_draft[max(0, pos - 8):pos]
    return any(neg in prefix for neg in _NEGATION)


def extract_claims(draft: str) -> list[tuple[str, str]]:
    """从草稿抽取 (kind, 原文片段)，按规范化文本去重。"""
    claims: list[tuple[str, str]] = []
    seen: set[str] = set()
    norm_draft = normalize(draft)
    for kind, pattern in CLAIM_PATTERNS:
        for m in pattern.finditer(norm_draft):
            token = m.group(0)
            if token not in seen:
                seen.add(token)
                claims.append((kind, token))
    for term in COMMITMENT_TERMS:
        start = 0
        while True:
            pos = norm_draft.find(term, start)
            if pos < 0:
                break
            if not _is_negated(norm_draft, pos) and term not in seen:
                seen.add(term)
                claims.append(("commitment", term))
            start = pos + len(term)
    return claims


def _excerpt(raw: str, needle: str, radius: int = 30) -> str:
    pos = normalize(raw).find(needle)
    if pos < 0:
        return raw[:80]
    # 规范化后长度与原文接近，用比例回推大致位置，保证摘录可读
    ratio = len(raw) / max(len(normalize(raw)), 1)
    start = max(0, int(pos * ratio) - radius)
    end = min(len(raw), int((pos + len(needle)) * ratio) + radius)
    return raw[start:end].strip()


def hard_check(
    draft: str,
    hits: list[Any],
    tool_results: list[dict] | None = None,
) -> EvidenceReport:
    """规则硬校验：逐条把草稿事实锚定到原文证据，附证据链。

    返回 report.passed=False 时，审核节点必须拦截（打回重写或转人工），
    即使 LLM 质检判 passed=True 也不能覆盖。
    """
    report = EvidenceReport()
    if not (draft or "").strip():
        report.issues.append("草稿为空")
        report.passed = False
        return report

    pool = build_evidence_pool(hits, tool_results)
    norm_pool = [(src, raw, normalize(raw)) for src, raw in pool]

    for kind, token in extract_claims(draft):
        matched = next(
            ((src, raw) for src, raw, norm_raw in norm_pool if token in norm_raw),
            None,
        )
        if matched:
            src, raw = matched
            report.claims.append(ClaimEvidence(
                text=token, kind=kind, anchored=True,
                source=src, evidence_excerpt=_excerpt(raw, token),
            ))
        else:
            label = _KIND_LABEL[kind]
            reason = f"草稿中的{label}「{token}」在知识库与工具结果原文中无依据"
            report.claims.append(ClaimEvidence(
                text=token, kind=kind, anchored=False, reason=reason,
            ))
            report.issues.append(reason + "（疑似编造，需改写或转人工）")

    for pattern, issue in _FORMAT_ISSUES:
        if pattern.search(draft):
            report.issues.append(issue)

    report.passed = not report.issues
    return report
