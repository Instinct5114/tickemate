#!/usr/bin/env python3
"""Alertmanager 本地告警接收器（第⑩项，零依赖）。

Alertmanager 默认 receiver 指向 http://alertmanager-webhook:9095/alert，
本服务把收到的告警以 JSON Lines 追加到持久卷，并通过 /health 暴露接收计数，
使本地 compose 开箱即可验证告警确实投递成功（不会静默丢弃）。

接企业微信/钉钉/邮件时，替换 deploy/alertmanager/alertmanager.yml 的 receiver
即可，本服务可保留作本地调试与告警留痕。
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

LOG_PATH = Path(os.getenv("ALERT_LOG_PATH", "/alertmanager/webhook.log"))
MAX_BYTES = 2 * 1024 * 1024
COUNT = 0


def _write(body: bytes) -> dict:
    global COUNT
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        payload = {"raw": body.decode("utf-8", errors="replace")}
    record = {
        "received_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "alerts": payload.get("alerts", []) if isinstance(payload, dict) else [],
        "status": payload.get("status", "") if isinstance(payload, dict) else "",
    }
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    if LOG_PATH.exists() and LOG_PATH.stat().st_size > MAX_BYTES:
        data = LOG_PATH.read_bytes().splitlines(keepends=True)
        LOG_PATH.write_bytes(b"".join(data[len(data) // 2:]))
    with LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    COUNT += 1
    print(f"[alert] {record['received_at']} alerts={len(record['alerts'])}", flush=True)
    return {"ok": True, "received": COUNT, "alerts": len(record["alerts"])}


class Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        if self.path.split("?")[0] != "/alert":
            self.send_error(404)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_error(400)
            return
        body = self.rfile.read(length) if 0 < length <= MAX_BYTES else b""
        try:
            out = _write(body)
        except OSError as e:
            self.send_error(500, str(e))
            return
        data = json.dumps(out).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.split("?")[0] != "/health":
            self.send_error(404)
            return
        data = json.dumps({"ok": True, "received": COUNT, "log": str(LOG_PATH)}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt: str, *args: object) -> None:
        print("[http] " + (fmt % args), flush=True)


def main() -> int:
    port = int(os.getenv("ALERT_WEBHOOK_PORT", "9095"))
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"[alertmanager-webhook] listening on :{port} -> {LOG_PATH}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
