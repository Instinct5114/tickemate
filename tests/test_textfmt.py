"""自然语言输出测试：页面与 Agent 输出不得残留 Markdown 标记。"""
import uuid
from unittest.mock import patch

from langchain_core.messages import AIMessage

from src.graph import run_ticket
from src.nodes import draft_node
from src.textfmt import source_label, to_plain_text


def test_strip_headings_bold_and_source_tags():
    raw = (
        "## 收不到验证码\n"
        "核验项为**注册手机号后四位 + 最近一笔订单的下单时间**。\n"
        "- 确认手机号是否输入正确\n"
        "- 检查短信是否被拦截\n"
        "> 以上都正常仍收不到，改用语音验证码。[来源：账号问题.md]\n"
    )
    out = to_plain_text(raw)
    assert "##" not in out
    assert "**" not in out
    assert "[来源" not in out
    assert out.startswith("收不到验证码\n")
    assert "注册手机号后四位 + 最近一笔订单的下单时间" in out
    assert "确认手机号是否输入正确\n检查短信是否被拦截" in out
    assert "改用语音验证码" in out


def test_strip_link_code_and_table_markup():
    raw = (
        "详见 [帮助中心](https://example.com/help)，或执行 `pip install tickemate`。\n"
        "| 渠道 | 时效 |\n| --- | --- |\n| 原路退回 | 1-3 个工作日 |"
    )
    out = to_plain_text(raw)
    assert "帮助中心" in out and "https://" not in out
    assert "`" not in out and "pip install tickemate" in out
    assert "|" not in out and "原路退回、1-3 个工作日" in out


def test_plain_text_keeps_natural_content_and_is_idempotent():
    natural = "订单 A1002 金额 ¥299，退款 1-3 个工作日到账，snake_case 字段不变，2*3*4 = 24，__init__ 方法保留。"
    once = to_plain_text(natural)
    assert once == natural
    assert to_plain_text(once) == once


def test_source_label_is_readable():
    assert source_label("账号问题.md#收不到验证码") == "账号问题 · 收不到验证码"
    assert source_label("退款与售后.md") == "退款与售后"
    assert source_label("") == "知识库"


class _DraftLLM:
    def invoke(self, *args, **kwargs):
        return AIMessage(content=(
            "## 处理结论\n"
            "**您好**，退款会在 1-3 个工作日内原路退回。\n"
            "- 请留意短信通知。\n"
            "[来源：退款与售后.md]"
        ))


def test_draft_node_outputs_plain_text():
    state = {
        "ticket_id": "T-TXT-DRAFT",
        "raw_text": "退款多久到账",
        "category": "退款售后",
        "assigned_expert": "refund",
        "kb_hits": [{
            "text": "## 退款到账时间\n退款提交后 **1-3 个工作日** 原路退回。",
            "source": "退款与售后.md#退款到账时间", "score": 0.9,
        }],
        "order_info": {"status": "已签收"},
        "tool_results": [],
        "missing_info": [],
        "review_round": 0,
        "review_issues": [],
        "cost_usage": [],
        "trace": [],
    }
    with patch("src.nodes.settings.use_llm", True), \
         patch("src.nodes._llm_for", return_value=_DraftLLM()), \
         patch("src.nodes.stage_allowed", return_value=True), \
         patch("src.nodes.record_usage", return_value={}), \
         patch("src.nodes.recent_feedback", return_value=[]):
        out = draft_node(state)
    draft = out["draft_reply"]
    assert "##" not in draft and "**" not in draft and "[来源" not in draft
    assert draft.startswith("处理结论")
    assert "您好，退款会在 1-3 个工作日内原路退回。" in draft


def test_ticket_out_exposes_plain_text_and_keeps_source_ids():
    with patch("src.nodes.settings.use_llm", False), \
         patch("src.graph.settings.use_llm", False):
        out = run_ticket(f"T-TXT-{uuid.uuid4().hex[:8]}", "退款多久能到账？")
    assert out.kb_hits, "退款咨询应命中知识库"
    assert "##" not in out.draft_reply
    for hit in out.kb_hits:
        assert "##" not in hit.text
        assert "**" not in hit.text
        # 内部来源标识保留给评测/审计，页面展示改用 source_label 转换
        assert hit.source



def test_truncated_markdown_markers_are_removed():
    """模板截断可能留下未配对的 ** 或 ##，页面同样不能出现。"""
    raw = "核验项为**注册手机号后四位 + 最近一笔订。\n## 身份核验"
    out = to_plain_text(raw)
    assert "**" not in out
    assert "##" not in out
    assert "注册手机号后四位" in out
    assert "身份核验" in out
