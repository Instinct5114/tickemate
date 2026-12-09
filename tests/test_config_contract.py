"""配置契约测试：`.env.example` 里写的每一项，代码必须真的去读。

这类问题最难自己发现 —— 配置项摆在那里、注释写得头头是道，
改它却完全没效果。项目里真实发生过两次：
1. `ExpertSpec.required_info` 定义了 5 个岗位的必问项，全项目没有一处读它；
2. `HYBRID_VECTOR_WEIGHT` 在改成 RRF 融合后成了死参数，改它零效果。

人工核对能发现，但下一个人加配置时又会漏。所以固化成测试。
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / ".env.example"

# 允许"只写不读"的例外，每一项都必须写清理由，否则就是偷偷放过
ALLOW = {
    # 由 Dockerfile 的 ARG 在构建时注入，不进 .env；示例里只有注释说明
    "PIP_INDEX_URL",
}


def _example_keys() -> set[str]:
    text = EXAMPLE.read_text(encoding="utf-8")
    return {
        m.group(1)
        for line in text.splitlines()
        if (m := re.match(r"^([A-Z][A-Z0-9_]+)=", line.strip()))
    }


def _code() -> str:
    parts = []
    for sub in ("src", "scripts", "ui"):
        d = ROOT / sub
        if d.is_dir():
            parts.extend(p.read_text(encoding="utf-8") for p in d.rglob("*.py"))
    return "\n".join(parts)


def test_every_example_key_is_actually_read():
    code = _code()
    dead = []
    for key in sorted(_example_keys()):
        if key in ALLOW:
            continue
        # 允许 os.getenv("K") 或 os.environ["K"] / os.environ.get("K") 三种写法
        if f'"{key}"' not in code and f"'{key}'" not in code:
            dead.append(key)
    assert not dead, (
        f"这些配置项在 .env.example 里存在，但没有任何代码读取：{dead}\n"
        "要么删掉它，要么把它接进代码——留着只会让人以为调过了。"
    )


def test_hybrid_weight_is_gone():
    """RRF 融合没有"权重"概念，这个参数存在就是在骗人。"""
    from src.config import settings

    assert not hasattr(settings, "hybrid_vector_weight"), (
        "HYBRID_VECTOR_WEIGHT 已废弃（融合改成 RRF 了），"
        "config 里不该再有这个字段"
    )


def test_example_has_no_obvious_placeholder_key():
    """示例文件里不能出现看起来像真 key 的值（防误提交）。"""
    text = EXAMPLE.read_text(encoding="utf-8")
    for line in text.splitlines():
        if line.strip().startswith("#"):
            continue
        m = re.match(r"^([A-Z][A-Z0-9_]*(?:KEY|TOKEN|SECRET))\s*=\s*(.+)$", line.strip())
        if not m:
            continue
        name, value = m.group(1), m.group(2).strip()
        # 允许空值或明显的占位符
        assert not re.fullmatch(r"sk-[A-Za-z0-9._-]{20,}", value), (
            f".env.example 的 {name} 看起来是真实密钥，必须换成占位符"
        )
