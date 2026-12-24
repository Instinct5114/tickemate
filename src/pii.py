"""敏感信息脱敏：把 PII 与 API Key 形态的凭证替换成掩码再进模型/落审计。

为什么必须做（不是锦上添花）：
1. 合规：工单原文常含手机号、身份证、银行卡，直接喂给第三方模型属于数据出境风险；
2. 日志：trace.jsonl 与 audit_events 会落盘，明文 PII/密钥落盘是审计红线；
3. 提示词：模型不需要完整手机号也能作答，脱敏不影响效果。

设计取舍：
- 正则规则脱敏，不做 NER——客服场景 PII 形态固定，规则足够且可解释、可审计；
- 只在"进模型/落日志/落库"前脱敏；内部订单查询用 order_id，不依赖手机号，不影响链路。
"""
from __future__ import annotations

import re

# 顺序有讲究：先长后短，避免身份证被手机号规则先吃掉一部分；凭证放最前
_PATTERNS: list[tuple[re.Pattern, str]] = [
    # 常见 API Key：sk-...、ghp_/gho_/ghu_/ghs_/ghr_...、Bearer <token>
    (re.compile(r"\bsk-[A-Za-z0-9._-]{12,}\b"), "***密钥已脱敏***"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"), "***密钥已脱敏***"),
    (re.compile(r"\bBearer\s+[A-Za-z0-9._~-]{12,}\b", re.IGNORECASE),
     "Bearer ***密钥已脱敏***"),
    # 18 位身份证（含末位 X）
    (re.compile(r"\b\d{17}[\dXx]\b"), "***身份证已脱敏***"),
    # 16-19 位银行卡（允许空格/短横分组）
    (re.compile(r"\b(?:\d[ -]?){15,18}\d\b"), "***银行卡已脱敏***"),
    # 11 位手机号
    (re.compile(r"\b1[3-9]\d{9}\b"), "***手机号已脱敏***"),
    # 邮箱
    (re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.]+\b"), "***邮箱已脱敏***"),
]


def mask_pii(text: str) -> str:
    """返回脱敏后的文本；无 PII 时原样返回。"""
    if not text:
        return text
    out = text
    for pattern, repl in _PATTERNS:
        out = pattern.sub(repl, out)
    return out


def has_pii(text: str) -> bool:
    """是否含 PII，用于测试与审计统计。"""
    return any(p.search(text) for p, _ in _PATTERNS)
