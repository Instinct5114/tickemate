"""会话状态与吊销存储（生产演进第 3 步）：多实例共享、强制下线、并发会话限制。

为什么必须落 Redis：
- 第 1、2 步的吊销集合是**进程内**的：A 实例退出/踢人，B 实例仍放行，
  多 worker 或滚动发布时等于强制下线形同虚设；
- 登录并发限制若只在本进程计数，绕到另一实例就能无限开会话。

后端选择（与限流/缓存同风格）：
- auto   = 配了 REDIS_URL 且 Redis 可用走 Redis（原子 Lua），否则进程内内存并披露降级原因；
- memory = 强制进程内（单机演示 / CI）；
- redis  = 强制真实 Redis，连不上时启动硬失败，绝不假装共享。

数据结构：
- tickemate:sess:active   Hash: sid -> JSON{username, role, actor, kid, iat, exp, ...}
- tickemate:sess:revoked  ZSET: sid -> exp（按过期时间自动清理）
"""
from __future__ import annotations

import json
import threading
import time
from typing import Any

from .config import settings
from .logging_conf import log

_ACTIVE = "tickemate:sess:active"
_REVOKED = "tickemate:sess:revoked"

# 原子登记：清过期 -> 查吊销 -> 登记新会话 -> 同用户超出并发上限时踢掉最早登录的
_REGISTER_LUA = """
local active, revoked = KEYS[1], KEYS[2]
local sid, payload, now = ARGV[1], ARGV[2], tonumber(ARGV[3])
local maxc, username, exp, iat = tonumber(ARGV[4]), ARGV[5], tonumber(ARGV[6]), tonumber(ARGV[7])
redis.call('ZREMRANGEBYSCORE', revoked, '-inf', now)
if redis.call('ZSCORE', revoked, sid) then return 'revoked' end
local all = redis.call('HGETALL', active)
local mine = {}
for i = 1, #all, 2 do
  local k, v = all[i], all[i + 1]
  local ok, e = pcall(cjson.decode, v)
  if ok and e and tonumber(e.exp or 0) > now then
    if e.username == username then
      table.insert(mine, {sid = k, iat = tonumber(e.iat or 0), exp = tonumber(e.exp or 0)})
    end
  else
    redis.call('HDEL', active, k)
  end
end
redis.call('HSET', active, sid, payload)
if maxc <= 0 or not username or username == '' then return 'ok:[]' end
table.insert(mine, {sid = sid, iat = iat, exp = exp})
table.sort(mine, function(a, b)
  if a.iat == b.iat then return a.sid < b.sid end
  return a.iat < b.iat
end)
local kicked = {}
while #mine > maxc do
  local oldest = table.remove(mine, 1)
  if oldest.sid ~= sid then
    redis.call('ZADD', revoked, oldest.exp, oldest.sid)
    redis.call('HDEL', active, oldest.sid)
    table.insert(kicked, oldest.sid)
  else
    break
  end
end
if #kicked == 0 then return 'ok:[]' end
return 'ok:' .. cjson.encode(kicked)
"""

# 吊销单个 sid：写吊销标记并从 active 移除，返回是否命中 active
_KICK_LUA = """
local active, revoked, sid, now = KEYS[1], KEYS[2], ARGV[1], tonumber(ARGV[2])
local v = redis.call('HGET', active, sid)
local exp = now + 86400
if v then
  local ok, e = pcall(cjson.decode, v)
  if ok and e and tonumber(e.exp or 0) > now then exp = tonumber(e.exp) end
  redis.call('HDEL', active, sid)
end
redis.call('ZADD', revoked, exp, sid)
return v and 'ok' or 'missing'
"""

# 踢掉某用户全部会话（跨实例）
_KICK_USER_LUA = """
local active, revoked, username, now = KEYS[1], KEYS[2], ARGV[1], tonumber(ARGV[2])
local all = redis.call('HGETALL', active)
local n = 0
for i = 1, #all, 2 do
  local ok, e = pcall(cjson.decode, all[i + 1])
  if ok and e and e.username == username then
    redis.call('ZADD', revoked, tonumber(e.exp or (now + 86400)), all[i])
    redis.call('HDEL', active, all[i])
    n = n + 1
  end
end
return n
"""


def _username(payload: dict[str, Any]) -> str:
    actor = str(payload.get("actor") or "")
    if actor.startswith("user:"):
        return actor[5:]
    return str(payload.get("username") or "")


class MemorySessionState:
    """线程安全内存后端：语义与 Redis 版一致，单机/CI 可独立运行。"""

    def __init__(self, max_concurrent: int = 3):
        self.backend = "memory"
        self.requested = "memory"
        self.degraded_reason = ""
        self.max_concurrent = max(0, int(max_concurrent))
        self._active: dict[str, dict[str, Any]] = {}
        self._revoked: dict[str, float] = {}
        self._lock = threading.RLock()

    @property
    def redis_available(self) -> bool:
        return False

    def _clean(self, now: int | None = None) -> None:
        now = int(now or time.time())
        for sid, e in list(self._active.items()):
            if float(e.get("exp") or 0) <= now:
                self._active.pop(sid, None)
        for sid, exp in list(self._revoked.items()):
            if exp <= now:
                self._revoked.pop(sid, None)

    def register(self, payload: dict[str, Any], enforce_limit: bool = True) -> list[str]:
        now = int(time.time())
        sid = str(payload.get("sid") or "")
        if not sid:
            return []
        username = _username(payload)
        entry = {**payload, "username": username}
        with self._lock:
            self._clean(now)
            if sid in self._revoked:
                return []
            self._active[sid] = entry
            if not enforce_limit or self.max_concurrent <= 0 or not username:
                return []
            mine = sorted((e for e in self._active.values() if e.get("username") == username),
                          key=lambda e: (float(e.get("iat") or 0), str(e.get("sid") or "")))
            kicked = []
            while len(mine) > self.max_concurrent:
                old = mine.pop(0)
                osid = str(old.get("sid") or "")
                if osid and osid != sid:
                    self._active.pop(osid, None)
                    self._revoked[osid] = float(old.get("exp") or now + 86400)
                    kicked.append(osid)
            return kicked

    def is_active(self, sid: str | None) -> bool:
        if not sid:
            return False
        now = int(time.time())
        with self._lock:
            if sid in self._revoked:
                return False
            e = self._active.get(sid)
            return bool(e and float(e.get("exp") or 0) > now)

    def revoke(self, sid: str | None) -> bool:
        return self.kick(sid)

    def kick(self, sid: str | None) -> bool:
        if not sid:
            return False
        now = int(time.time())
        with self._lock:
            e = self._active.pop(sid, None)
            self._revoked[sid] = float(e.get("exp") or now + 86400) if e else now + 86400
            return e is not None

    def kick_user(self, username: str) -> int:
        if not username:
            return 0
        now = int(time.time())
        with self._lock:
            self._clean(now)
            sids = [sid for sid, e in self._active.items() if e.get("username") == username]
            for sid in sids:
                e = self._active.pop(sid)
                self._revoked[sid] = float(e.get("exp") or now + 86400)
            return len(sids)

    def active_sessions(self, username: str | None = None) -> list[dict[str, Any]]:
        now = int(time.time())
        with self._lock:
            self._clean(now)
            rows = sorted(self._active.values(),
                          key=lambda e: float(e.get("iat") or 0), reverse=True)
        return [self._public(e) for e in rows
                if not username or e.get("username") == username]

    @staticmethod
    def _public(e: dict[str, Any]) -> dict[str, Any]:
        return {
            "sid": e.get("sid", ""), "username": e.get("username", ""),
            "role": e.get("role", ""), "auth_via": e.get("auth_via", ""),
            "kid": e.get("kid", ""), "iat": e.get("iat"), "exp": e.get("exp"),
        }

    def info(self) -> dict[str, Any]:
        with self._lock:
            self._clean()
            return {
                "backend": self.backend, "requested": self.requested,
                "redis_available": self.redis_available,
                "degraded_reason": self.degraded_reason,
                "max_concurrent": self.max_concurrent,
                "active_count": len(self._active), "revoked_count": len(self._revoked),
            }

    def reset(self) -> None:
        with self._lock:
            self._active.clear()
            self._revoked.clear()


class RedisSessionState(MemorySessionState):
    """Redis 后端：Lua 原子登记/踢人，auto 下降级内存，strict 下启动硬失败。"""

    def __init__(self, url: str, timeout: float = 1.0, max_concurrent: int = 3,
                 strict: bool = False):
        super().__init__(max_concurrent)
        self.backend = "redis"
        self.requested = "redis"
        self.url = url
        self._redis = None
        try:
            import redis
            self._redis = redis.Redis.from_url(url, socket_timeout=timeout,
                                               decode_responses=True)
            self._redis.ping()
        except Exception as e:  # noqa: BLE001
            self._redis = None
            self.degraded_reason = f"Redis 不可用，会话状态降级进程内存储：{type(e).__name__}"
            log("warning", self.degraded_reason)
            if strict:
                raise RuntimeError(
                    "SESSION_STATE_BACKEND=redis 明确要求真实 Redis，拒绝退回内存会话状态；"
                    f"连接失败：{self.degraded_reason}"
                ) from e

    @property
    def redis_available(self) -> bool:
        return self._redis is not None

    def _fail(self, e: Exception) -> None:
        self._redis = None
        self.degraded_reason = f"Redis 会话状态操作失败，降级进程内存储：{type(e).__name__}"
        log("warning", self.degraded_reason)
        if self.requested == "redis":
            raise RuntimeError(
                "SESSION_STATE_BACKEND=redis 明确要求真实 Redis，拒绝运行时退回内存；"
                f"{self.degraded_reason}"
            ) from e

    def _lua(self, script: str, args: list[str]) -> Any:
        if self._redis is None:
            return None
        try:
            return self._redis.eval(script, 2, _ACTIVE, _REVOKED, *args)
        except Exception as e:  # noqa: BLE001
            self._fail(e)
            return None

    def register(self, payload: dict[str, Any], enforce_limit: bool = True) -> list[str]:
        sid = str(payload.get("sid") or "")
        if not sid:
            return []
        now = int(time.time())
        username = _username(payload)
        entry = {**payload, "username": username}
        if self._redis is not None:
            res = self._lua(_REGISTER_LUA, [
                sid, json.dumps(entry, ensure_ascii=False), str(now),
                str(self.max_concurrent if enforce_limit else 0), username,
                str(float(entry.get("exp") or now + 86400)),
                str(float(entry.get("iat") or now)),
            ])
            if isinstance(res, str) and res.startswith("ok:"):
                try:
                    return json.loads(res[3:])
                except Exception:  # noqa: BLE001
                    return []
            if res == "revoked":
                return []
        return super().register(payload, enforce_limit)

    def is_active(self, sid: str | None) -> bool:
        if not sid:
            return False
        if self._redis is None:
            return super().is_active(sid)
        now = int(time.time())
        try:
            if self._redis.zscore(_REVOKED, sid) is not None:
                return False
            raw = self._redis.hget(_ACTIVE, sid)
            if not raw:
                return False
            e = json.loads(raw)
            return float(e.get("exp") or 0) > now
        except Exception as e:  # noqa: BLE001
            self._fail(e)
            return super().is_active(sid)

    def kick(self, sid: str | None) -> bool:
        if not sid:
            return False
        if self._redis is not None:
            res = self._lua(_KICK_LUA, [sid, str(int(time.time()))])
            if res in ("ok", "missing"):
                return res == "ok"
        return super().kick(sid)

    def kick_user(self, username: str) -> int:
        if not username:
            return 0
        if self._redis is not None:
            res = self._lua(_KICK_USER_LUA, [username, str(int(time.time()))])
            if isinstance(res, int):
                return res
        return super().kick_user(username)

    def active_sessions(self, username: str | None = None) -> list[dict[str, Any]]:
        if self._redis is None:
            return super().active_sessions(username)
        now = int(time.time())
        try:
            raw = self._redis.hgetall(_ACTIVE)
            rows: list[dict[str, Any]] = []
            for sid, v in raw.items():
                e = json.loads(v)
                if float(e.get("exp") or 0) <= now:
                    self._redis.hdel(_ACTIVE, sid)
                    continue
                if not username or e.get("username") == username:
                    rows.append(self._public(e))
            return sorted(rows, key=lambda e: float(e.get("iat") or 0), reverse=True)
        except Exception as e:  # noqa: BLE001
            self._fail(e)
            return super().active_sessions(username)

    def info(self) -> dict[str, Any]:
        d = super().info()
        if self._redis is not None:
            try:
                d["active_count"] = self._redis.hlen(_ACTIVE)
                d["revoked_count"] = self._redis.zcard(_REVOKED)
            except Exception:  # noqa: BLE001
                pass
        return d

    def reset(self) -> None:
        super().reset()
        if self._redis is not None:
            try:
                self._redis.delete(_ACTIVE, _REVOKED)
            except Exception:  # noqa: BLE001
                pass


def build_session_state() -> MemorySessionState | RedisSessionState:
    req = (settings.session_state_backend or "auto").lower()
    if req == "redis":
        if not settings.redis_url:
            raise RuntimeError(
                "SESSION_STATE_BACKEND=redis 明确要求真实 Redis，拒绝退回内存会话状态；REDIS_URL 未配置"
            )
        return RedisSessionState(settings.redis_url, settings.redis_timeout,
                                 settings.session_max_concurrent, strict=True)
    if req == "auto" and settings.redis_url:
        st = RedisSessionState(settings.redis_url, settings.redis_timeout,
                               settings.session_max_concurrent, strict=False)
        st.requested = req
        if st.redis_available:
            return st
    return MemorySessionState(settings.session_max_concurrent)


_state = build_session_state()


def register(payload: dict[str, Any], enforce_limit: bool = True) -> list[str]:
    return _state.register(payload, enforce_limit)


def is_active(sid: str | None) -> bool:
    return _state.is_active(sid)


def revoke(sid: str | None) -> bool:
    return _state.revoke(sid)


def kick(sid: str | None) -> bool:
    return _state.kick(sid)


def kick_user(username: str) -> int:
    return _state.kick_user(username)


def active_sessions(username: str | None = None) -> list[dict[str, Any]]:
    return _state.active_sessions(username)


def state_info() -> dict[str, Any]:
    return _state.info()


def reset_state() -> None:
    _state.reset()
