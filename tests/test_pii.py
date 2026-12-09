"""PII 脱敏测试：手机号/身份证/银行卡/邮箱不得进入模型与日志。"""
from src.pii import has_pii, mask_pii


def test_mask_phone():
    out = mask_pii("我的手机号是 13812345678，麻烦联系我")
    assert "13812345678" not in out
    assert "手机号已脱敏" in out


def test_mask_id_card_and_bank_card():
    out = mask_pii("身份证 110101199003071234 银行卡 6222021234567890123")
    assert "110101199003071234" not in out
    assert "6222021234567890123" not in out
    assert "身份证已脱敏" in out
    assert "银行卡已脱敏" in out


def test_mask_email():
    out = mask_pii("邮箱 test.user@example.com 收不到验证码")
    assert "test.user@example.com" not in out
    assert "邮箱已脱敏" in out


def test_mask_keeps_normal_text():
    text = "我的快递三天没动了，单号 A1002"
    assert mask_pii(text) == text
    assert not has_pii(text)


def test_pii_not_in_prompt_after_graph_run():
    """端到端：带手机号的工单跑完，草稿与 trace 都不应出现明文手机号。"""
    from src.graph import run_ticket

    out = run_ticket("T-PII-1", "我手机号 13900001111，快递 A1002 三天没动了",
                     order_id="A1002")
    assert "13900001111" not in out.draft_reply
    assert all("13900001111" not in t for t in out.trace)
