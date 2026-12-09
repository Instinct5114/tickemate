"""长句检索与"岗位必问项"补全的回归测试。

这两条都是实测踩出来的坑，必须锁死：

1. 长句稀释：客户的真实描述不是检索评测里那种短 query，一句 25 字的话
   与条款只有两三个 bigram 重合，按"重合数/查询总长"算分数会掉到阈值下，
   真条款直接漏召回。修法是长句加滑窗打分，短句分数不变（评测集稳定）。
2. 岗位必问项：模型抽的 missing_info 是"这句话缺什么"，专家规范写的是
   "这个岗位必须核验什么"。账号工单不核验身份就处置是合规漏洞。
"""
import pytest

from src.experts import EXPERTS
from src.nodes import _merge_required_info
from src.rag import _keyword_score, _score_with_window, get_kb, search_kb


def test_long_sentence_still_hits_the_right_clause():
    """实测原句：25 字，修复前 0 命中，修复后首条就是停滞条款。"""
    q = "我的快递三天没动了，单号 A1002，到底什么时候能到"
    hits = search_kb(q, top_k=3)
    assert hits, "长句不能因为稀释而零命中"
    assert "停滞" in hits[0].source, f"首条应为停滞条款，实际 {hits[0].source}"


def test_window_scoring_does_not_touch_short_query():
    """短句必须走原公式，否则检索评测的基线会整体漂移。"""
    kb = get_kb()
    chunk = next(c for c in kb.chunks if "停滞" in c["source"])
    short = "快递停滞"
    assert _score_with_window(short, chunk["text"], chunk["source"]) == pytest.approx(
        _keyword_score(short, chunk["text"], chunk["source"])
    )


def test_required_info_only_fills_when_already_asking():
    """纯咨询（missing_info 为空）不能被反问成"请补订单号"。"""
    refund = EXPERTS["refund"]
    assert _merge_required_info([], refund) == []


def test_required_info_dedupes_by_core():
    """模型已问"注册手机号后四位"时，规范里的"（身份核验）"不再重复问。"""
    acc = EXPERTS["account"]
    out = _merge_required_info(["注册手机号后四位", "客户号"], acc)
    assert out == ["注册手机号后四位", "客户号"]
    assert sum("注册手机号后四位" in x for x in out) == 1


def test_required_info_keeps_distinct_purpose():
    """"手机号（收验证码）"是排查，"注册手机号后四位"是核验，两个都要留。"""
    acc = EXPERTS["account"]
    out = _merge_required_info(["手机号（用于核实验证码接收情况）"], acc)
    assert len(out) == 2
    assert any("身份核验" in x for x in out)


def test_required_info_appends_for_logistics():
    out = _merge_required_info(["订单号"], EXPERTS["logistics"])
    assert out == ["订单号"], "物流的必问项就是订单号，不该重复"
