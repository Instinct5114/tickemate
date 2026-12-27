"""一键验证知识库治理流程（第②项）。

用法（先启动服务 uvicorn src.api:app --reload --port 8000）：
    python scripts/verify_kb_workflow.py

为什么提供脚本而不是只写 curl 命令：
source 形如 `退款与售后.md#退款到账时间`，含中文和 `#`，
Windows cmd 下 URL 编码/代码页很容易把请求打歪导致 404。
脚本用 requests 的 params 自动编码，并自动从 /kb/preview 取真实 source，
全程不手敲中文 URL，跑完自动清理登记不留脏数据。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import requests

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"


def _api_key() -> str:
    """第⑦项起鉴权默认开：优先环境变量 API_KEYS，其次读本机 .env。"""
    raw = os.getenv("API_KEYS", "")
    if not raw:
        env_file = Path(__file__).resolve().parents[1] / ".env"
        if env_file.is_file():
            for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.strip().startswith("API_KEYS="):
                    raw = line.strip().split("=", 1)[1].strip().strip('"').strip("'")
                    break
    key = next((k.strip() for k in raw.split(",") if k.strip()), "")
    if not key:
        raise SystemExit("❌ 服务已开启鉴权，请在环境变量或 .env 中设置 API_KEYS")
    return key


H = {"X-API-Key": _api_key()}


def _get(path, **kwargs):
    kwargs.setdefault("headers", H)
    r = requests.get(BASE + path, timeout=10, **kwargs)
    r.raise_for_status()
    return r.json()


def _post(path, **kwargs):
    kwargs.setdefault("headers", H)
    r = requests.post(BASE + path, timeout=10, **kwargs)
    r.raise_for_status()
    return r.json()


def _delete(path, **kwargs):
    kwargs.setdefault("headers", H)
    r = requests.delete(BASE + path, timeout=10, **kwargs)
    r.raise_for_status()
    return r.json()


def main() -> int:
    print("=== 0) 检查服务版本 ===")
    health = _get("/health")
    ver = health.get("build", {}).get("version", "?")
    print(f"version={ver}  kb={health.get('kb')}")
    if ver < "0.15.0":
        print("❌ 服务代码还是旧版（缺 /kb/* 接口）。请先 git pull 并重启 uvicorn。")
        return 1

    preview = _get("/kb/preview")
    sources = preview["sources"]
    if not sources:
        print("❌ /kb/preview 无可用条款，检查 KB_DIR。")
        return 1
    src = sources[0]
    print(f"选用真实 source: {src}（当前可用条款 {preview['available']} 条）")

    try:
        print("\n=== 1) 登记草稿（默认不进检索）===")
        e = _post("/kb/entries", params={
            "source": src, "topic": "验证专用", "status": "draft",
            "actor": "verify_script", "change_note": "一键验证",
        })["entry"]
        print(f"登记成功: status={e['status']} version={e['version']}")
        _post("/kb/reindex")
        pv = _get("/kb/preview")
        assert src not in pv["sources"], "草稿不该进检索"
        print(f"✓ 草稿未进检索；dropped={pv['policy']['dropped']}")

        print("\n=== 2) 审核发布 → 进检索 ===")
        _post("/kb/publish", params={"source": src, "actor": "reviewer", "priority": 8})
        _post("/kb/reindex")
        pv = _get("/kb/preview")
        assert src in pv["sources"], "发布后应进检索"
        print(f"✓ 发布后进检索；当前可用 {pv['available']} 条")

        print("\n=== 3) 归档 → 退出检索 ===")
        _post("/kb/archive", params={"source": src, "actor": "reviewer"})
        _post("/kb/reindex")
        pv = _get("/kb/preview")
        assert src not in pv["sources"], "归档后不该进检索"
        print(f"✓ 归档后退出检索；dropped={pv['policy']['dropped']}")

        print("\n=== 4) 审核流水 ===")
        events = _get("/kb/audit", params={"source": src})["events"]
        for ev in events[:5]:
            print(f"  {ev['created_at']}  {ev['action']:10s}  by {ev['actor'] or '-'}  {ev['detail']}")
        assert {"register", "publish", "archive"} <= {e["action"] for e in events}

        print("\n=== 5) 冲突检测 / 条目列表 ===")
        print("conflicts:", _get("/kb/conflicts")["count"])
        print("entries:", len(_get("/kb/entries")["entries"]))
        print("\n✅ 知识库治理全链路验证通过")
        return 0
    finally:
        print("\n=== 清理登记 ===")
        try:
            _delete("/kb/entries", params={"source": src, "actor": "verify_script"})
            _post("/kb/reindex")
            print("✓ 已清理，可用条款恢复:", _get("/kb/preview")["available"])
        except Exception as exc:  # noqa: BLE001
            print(f"清理失败（不影响验证结论）: {exc}")


if __name__ == "__main__":
    raise SystemExit(main())
