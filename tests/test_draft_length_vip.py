"""截图一·7 回归：VIP 画像必须体现在对客话术，草稿长度受服务端硬治理。"""
from __future__ import annotations


def test_shorten_draft_keeps_sentences_and_numbers():
    from src.nodes import _shorten_draft

    short = "您好，退款将在 1-3 个工作日到账。"
    assert _shorten_draft(short) == short

    long = ("您好，关于您反馈的退款问题，我们已核实订单状态为已签收。"
            "按照现行规范，退款将在 1-3 个工作日原路退回，请注意查收。"
            "如超过时限仍未收到，可联系在线客服登记催办，我们会为您优先核实处理。"
            "感谢您的理解与耐心等待，祝您生活愉快。")
    out = _shorten_draft(long)
    assert len(out) <= 150
    assert "1-3 个工作日" in out
    assert not out.endswith("，")


def test_template_draft_reflects_vip_priority():
    from src.nodes import _template_draft
    from src.schema import KbHit

    hits = [KbHit(source="退款规范", score=0.9, text="标题\n退款将在 1-3 个工作日到账")]
    vip = _template_draft({"category": "退款售后", "customer_info": {"vip": 1}}, hits)
    normal = _template_draft({"category": "退款售后", "customer_info": {"vip": 0}}, hits)
    assert "VIP" in vip and "优先" in vip
    assert "VIP" not in normal
    assert len(vip) <= 150 and len(normal) <= 150


def test_draft_node_enforces_length_on_template_and_cache():
    from src import cache, nodes

    DRAFT_CACHE = cache.DRAFT_CACHE
    DRAFT_CACHE.clear()
    long_text = "标题\n" + ("退款将在 1-3 个工作日原路退回，请您留意账户变动。" * 6)
    state = {
        "ticket_id": "T-LEN", "raw_text": "退款多久到账", "category": "退款售后",
        "assigned_expert": "refund", "kb_hits": [{"source": "退款规范", "score": 0.95,
                                                  "text": long_text}],
        "customer_info": {"vip": 1, "level": "金牌"},
    }
    out = nodes.draft_node(state)
    assert len(out["draft_reply"]) <= 150
    assert "VIP" in out["draft_reply"]

    # 缓存命中路径也必须受同一长度治理
    state2 = {**state, "prompt_versions": {"prompt_version": "v-test"}}
    fp = nodes._kb_fingerprint(state2) + "|v-test"
    DRAFT_CACHE.put("退款售后", "退款多久到账", fp, long_text[:200] * 2)
    cached_out = nodes.draft_node(state2)
    assert len(cached_out["draft_reply"]) <= 150
    DRAFT_CACHE.clear()
