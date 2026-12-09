"""同义词扩展测试：锁死口语→术语映射，防止检索召回回退。"""
from src.synonyms import expand_query


def test_expand_query_keeps_original():
    q = "退款多久到账"
    out = expand_query(q)
    assert out[0] == q, "第一路必须保留原 query，保证书面语评测稳定"


def test_expand_query_adds_terms_for_colloquial():
    out = expand_query("件儿卡半道了")
    assert len(out) >= 2, "口语 query 应产生扩展路"
    joined = " ".join(out)
    assert "快递" in joined and "停滞" in joined, "件儿→快递、半道→停滞"


def test_expand_query_strips_stopwords_on_second_path():
    out = expand_query("我的快递的物流的停滞")
    assert len(out) >= 2
    # 第二路去掉了部分虚词
    assert out[1] != out[0]
