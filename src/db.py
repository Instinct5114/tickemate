"""数据访问层：SQLite 建表、种子数据、只暴露最小查询接口。

为什么单独抽一层：工具函数（tools.py）只关心"查到什么"，不该关心
表怎么建、连接怎么关。分层的意义在小项目里看不出来，在你要换
PostgreSQL 或者加连接池的时候会救你一命。

SQLite 不需要服务进程，就是一个文件，适合单机项目。
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from typing import Iterator, Optional

from .config import settings

# ------------------------------------------------------------------ 建表语句

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    order_id     TEXT PRIMARY KEY,
    customer_id  TEXT,
    status       TEXT,
    last_trace   TEXT,
    signed       INTEGER DEFAULT 0,
    amount       REAL DEFAULT 0,
    shipped_at   TEXT
);

CREATE TABLE IF NOT EXISTS customers (
    customer_id  TEXT PRIMARY KEY,
    level        TEXT,
    ticket_count INTEGER DEFAULT 0,
    vip          INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS tickets (
    ticket_id    TEXT PRIMARY KEY,
    category     TEXT,
    content      TEXT,
    confidence   REAL,
    need_human   INTEGER DEFAULT 0,
    created_at   TEXT DEFAULT CURRENT_TIMESTAMP
);

-- 人工反馈回流表：客服改过的草稿存在这里，采纳后作为 few-shot 样例
CREATE TABLE IF NOT EXISTS feedback (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id    TEXT,
    ai_draft     TEXT,
    human_reply  TEXT,
    category     TEXT,
    adopted      INTEGER DEFAULT 1,   -- 1=采纳为 few-shot；0=已丢弃(脏反馈不污染)
    created_at   TEXT DEFAULT CURRENT_TIMESTAMP
);

-- 决策快照：每次 run_ticket 落一条完整的"当时发生了什么"。
-- 这是评测闭环的地基：没有它，反馈只有 ai_draft/human_reply，
-- 无法回答"这个 query 当时检索命中了什么、置信度多少、是哪个模型版本做的"。
CREATE TABLE IF NOT EXISTS decisions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id     TEXT,
    query         TEXT,               -- 脱敏后的客户原始描述
    category      TEXT,
    confidence    REAL,
    assigned_expert TEXT,
    kb_sources    TEXT,               -- JSON 数组：命中的知识库 source
    draft_reply   TEXT,
    need_human    INTEGER DEFAULT 0,
    handoff_reason TEXT,
    handoff_reason_code TEXT,         -- 结构化转人工原因码（第④项）
    model         TEXT,               -- 生成模型名（deepseek-chat / offline）
    git_sha       TEXT,               -- 决策发生在哪个构建版本
    prompt_version TEXT,              -- 当时生效的 prompt 版本标签（第⑨项写真实值）
    cost_tier     TEXT,               -- 成本路由档位（第⑥项：rule/cheap/standard）
    cost_tokens   INTEGER DEFAULT 0,  -- 本次 LLM 总 token
    cost_cny      REAL DEFAULT 0,     -- 按单价表估算的费用（元）
    experiment_name TEXT,             -- 灰度/A-B 实验名（第⑧项）
    variant       TEXT,               -- 分流命中的变体名（control/treatment/...）
    customer_id   TEXT,               -- 回放难例时还原真实上下文用（客户号）
    order_id      TEXT,               -- 回放难例时还原真实上下文用（订单号）
    history_json  TEXT,               -- 当轮之前的多轮对话历史（JSON），影子回放用
    created_at    TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_decisions_query ON decisions(query);
CREATE INDEX IF NOT EXISTS idx_decisions_sha ON decisions(git_sha);
CREATE INDEX IF NOT EXISTS idx_decisions_time ON decisions(created_at);

-- 难例池：线上真实 query 中"Agent 没做好"的样本自动沉淀到这里。
-- 触发条件：人工大幅改写 / 标记弃用 / 转人工 / 低置信度。
-- 这些才是真正值得回归的样本——比自己出题自己答的静态集有价值得多。
CREATE TABLE IF NOT EXISTS hard_cases (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    query         TEXT NOT NULL,
    source        TEXT,               -- 期望命中的知识库 source（从决策的命中推断或人工标注）
    category      TEXT,
    reason        TEXT,               -- 为什么进池：rewritten/discarded/escalated/low_confidence
    ticket_id     TEXT,
    decision_id   INTEGER,
    resolved      INTEGER DEFAULT 0,  -- 1=已修复（用于观察趋势）
    thread_id     TEXT,               -- 触发时的会话号，回放时用同一上下文
    human_reply   TEXT,               -- 当时人工最终回复，作为复测对照基准
    ai_draft      TEXT,               -- 当时 AI 草稿，便于前后对比
    prompt_version TEXT,              -- 触发时的生效 Prompt 版本
    resolved_by   TEXT,               -- manual / auto（自动复测通过）
    resolved_at   TEXT,
    resolved_note TEXT,               -- 修复依据/自动复测结论
    last_check_at TEXT,               -- 最近一次服务端回放复测时间
    last_check_env TEXT,              -- 最近复测时的配置指纹（版本未变不重复跑）
    last_check_result TEXT,           -- 最近复测结论（自然语言）
    created_at    TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_hard_cases_resolved ON hard_cases(resolved);

-- 成本事件明细（第⑥项）：每次真实 LLM 调用一行，可按决策/档位/阶段/模型归因。
CREATE TABLE IF NOT EXISTS cost_events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    decision_id   INTEGER,
    ticket_id     TEXT,
    tier          TEXT,
    route_reasons TEXT,               -- JSON 数组：为什么落到此档
    stage         TEXT,               -- classify/act/draft/selfcheck
    model         TEXT,
    prompt_tokens INTEGER DEFAULT 0,
    completion_tokens INTEGER DEFAULT 0,
    estimated_cost_cny REAL DEFAULT 0,
    priced        INTEGER DEFAULT 1,  -- 0=单价表未收录模型，费用不估算
    created_at    TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_cost_events_decision ON cost_events(decision_id);
CREATE INDEX IF NOT EXISTS idx_cost_events_tier ON cost_events(tier);
CREATE INDEX IF NOT EXISTS idx_cost_events_time ON cost_events(created_at);

-- 全量合规审计（第⑦项）：带哈希链，任何读写留痕且可验篡改
CREATE TABLE IF NOT EXISTS audit_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    actor       TEXT NOT NULL DEFAULT 'anonymous',
    action      TEXT NOT NULL,
    target      TEXT NOT NULL DEFAULT '',
    method      TEXT NOT NULL DEFAULT '',
    path        TEXT NOT NULL DEFAULT '',
    status      INTEGER NOT NULL DEFAULT 0,
    detail      TEXT NOT NULL DEFAULT '',
    ip_hash     TEXT NOT NULL DEFAULT '',
    prev_hash   TEXT NOT NULL DEFAULT '',
    row_hash    TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_events(ts);
CREATE INDEX IF NOT EXISTS idx_audit_actor ON audit_events(actor);
CREATE INDEX IF NOT EXISTS idx_audit_action ON audit_events(action);

-- 灰度发布与 A/B 实验（第⑧项）：配置、流量比例、护栏与回滚原因
CREATE TABLE IF NOT EXISTS experiments (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL UNIQUE,
    status          TEXT NOT NULL DEFAULT 'draft',
    traffic_pct     INTEGER NOT NULL DEFAULT 0,
    variants        TEXT NOT NULL DEFAULT '[]',
    primary_metric  TEXT NOT NULL DEFAULT 'adopted_rate',
    guardrails      TEXT NOT NULL DEFAULT '{}',
    baseline_variant TEXT NOT NULL DEFAULT 'control',
    rollback_reason TEXT NOT NULL DEFAULT '',
    created_at      TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at      TEXT DEFAULT CURRENT_TIMESTAMP,
    rolled_back_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_experiments_status ON experiments(status);

-- Prompt 版本注册表（第⑨项）：正文 + sha256 + 生命周期，UNIQUE(name,version)
CREATE TABLE IF NOT EXISTS prompt_versions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,       -- classify / draft / selfcheck
    version         TEXT NOT NULL,       -- builtin / v1 / v2 ...
    content         TEXT NOT NULL,       -- system 模板正文
    content_sha256  TEXT NOT NULL,       -- 正文指纹，防止"同版本号不同内容"
    status          TEXT NOT NULL DEFAULT 'draft',  -- builtin/draft/active/archived
    changelog       TEXT NOT NULL DEFAULT '',
    created_by      TEXT NOT NULL DEFAULT '',
    created_at      TEXT DEFAULT CURRENT_TIMESTAMP,
    activated_at    TEXT NOT NULL DEFAULT '',
    UNIQUE(name, version)
);
CREATE INDEX IF NOT EXISTS idx_prompt_versions_status ON prompt_versions(status);

-- 激活历史（第⑨项）：只追加，不覆盖；回滚按真实激活序列回溯
CREATE TABLE IF NOT EXISTS prompt_activation_log (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT NOT NULL,
    version       TEXT NOT NULL,
    actor         TEXT NOT NULL DEFAULT '',
    activated_at  TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_prompt_activation_name ON prompt_activation_log(name, id);
"""

SEED_CUSTOMERS = [
    ("C001", "普通", 3, 0),
    ("C002", "金牌", 27, 1),
    ("C003", "银牌", 11, 0),
    ("C004", "普通", 1, 0),
    # ---- 扩充：仿真客户画像（注册时长/层级/历史工单量参考真实客服系统分布）
    ("C005", "普通", 2, 0),
    ("C006", "银牌", 9, 0),
    ("C007", "金牌", 34, 1),
    ("C008", "普通", 1, 0),
    ("C009", "银牌", 15, 0),
    ("C010", "普通", 5, 0),
    ("C011", "金牌", 48, 1),
    ("C012", "普通", 0, 0),
]

SEED_ORDERS = [
    ("A1001", "C001", "已签收", "2026-10-28 09:12 已由本人签收", 1, 199.0, "2026-10-26"),
    ("A1002", "C002", "运输中", "2026-10-31 18:40 到达杭州转运中心", 0, 899.0, "2026-10-30"),
    ("A1003", "C003", "异常", "2026-10-30 11:20 因地址不详暂存网点", 0, 59.0, "2026-10-29"),
    ("A1004", "C002", "已发货", "2026-11-01 08:05 已出库", 0, 1299.0, "2026-11-01"),
    ("A1005", "C004", "异常", "2026-10-25 14:00 派送失败，联系不上收件人", 0, 39.0, "2026-10-24"),
    # ---- 扩充：仿真订单池（状态/轨迹/金额按真实电商订单规律生成）
    ("A1006", "C005", "待发货", "2026-11-06 10:15 订单已创建，等待仓库出库", 0, 129.0, ""),
    ("A1007", "C006", "已发货", "2026-11-05 16:32 已从上海仓发出", 0, 429.0, "2026-11-05"),
    ("A1008", "C007", "运输中", "2026-11-05 21:08 到达广州转运中心", 0, 1680.0, "2026-11-04"),
    ("A1009", "C008", "运输中", "2026-11-05 09:47 到达武汉转运中心", 0, 89.0, "2026-11-03"),
    ("A1010", "C009", "已签收", "2026-11-04 12:30 已由本人签收", 1, 259.0, "2026-11-02"),
    ("A1011", "C010", "派送中", "2026-11-06 08:20 派送中，快递员张师傅 138****2391", 0, 159.0, "2026-11-04"),
    ("A1012", "C011", "已签收", "2026-11-03 19:05 已由本人签收", 1, 2199.0, "2026-11-01"),
    ("A1013", "C012", "待发货", "2026-11-06 14:40 订单已创建，等待仓库出库", 0, 59.9, ""),
    ("A1014", "C005", "派送失败", "2026-11-05 15:10 派送失败，收件人电话未接通", 0, 79.0, "2026-11-03"),
    ("A1015", "C006", "运输中", "2026-11-06 06:55 离开南京转运中心，发往成都", 0, 319.0, "2026-11-04"),
    ("A1016", "C007", "异常", "2026-11-04 22:30 包裹外包装破损，转运站已登记", 0, 599.0, "2026-11-03"),
    ("A1017", "C009", "已签收", "2026-11-02 11:22 已由本人签收", 1, 45.0, "2026-10-31"),
    ("A1018", "C002", "已退货", "2026-11-01 16:00 退货已签收，退款处理中", 1, 899.0, "2026-10-28"),
    ("A1019", "C010", "运输中", "2026-11-06 09:12 到达西安转运中心", 0, 239.0, "2026-11-05"),
    ("A1020", "C003", "拦截中", "2026-11-05 18:00 客户申请拦截退回，待网点确认", 0, 149.0, "2026-11-04"),
    ("A1021", "C011", "已发货", "2026-11-06 07:40 已从北京仓发出", 0, 999.0, "2026-11-06"),
    ("A1022", "C008", "运输中", "2026-11-05 23:15 到达长沙转运中心", 0, 199.0, "2026-11-04"),
    ("A1023", "C001", "已签收", "2026-11-01 10:05 已由本人签收", 1, 69.0, "2026-10-30"),
    ("A1024", "C007", "派送中", "2026-11-06 09:30 派送中，快递员李师傅 137****8865", 0, 449.0, "2026-11-04"),
    ("A1025", "C009", "异常", "2026-11-03 13:45 因地址不详暂存网点，等待客户联系", 0, 129.0, "2026-11-01"),
    ("A1026", "C012", "运输中", "2026-11-06 05:20 离开深圳转运中心，发往厦门", 0, 299.0, "2026-11-05"),
    ("A1027", "C005", "已签收", "2026-10-29 18:40 已由本人签收", 1, 35.0, "2026-10-27"),
    ("A1028", "C006", "已发货", "2026-11-06 08:00 已从杭州仓发出", 0, 559.0, "2026-11-06"),
    ("A1029", "C010", "待发货", "2026-11-06 11:30 订单已创建，商品备货中", 0, 799.0, ""),
    ("A1030", "C003", "运输中", "2026-11-05 14:50 到达郑州转运中心", 0, 219.0, "2026-11-03"),
    ("A1031", "C002", "派送失败", "2026-11-04 17:25 派送失败，客户要求放到驿站", 0, 69.0, "2026-11-02"),
    ("A1032", "C011", "运输中", "2026-11-06 10:02 到达重庆转运中心", 0, 1299.0, "2026-11-04"),
    ("A1033", "C008", "已签收", "2026-10-31 14:15 已由本人签收", 1, 159.0, "2026-10-29"),
    ("A1034", "C009", "已退货", "2026-10-30 11:00 退货已签收，退款已原路退回", 1, 399.0, "2026-10-26"),
    ("A1035", "C004", "运输中", "2026-11-06 07:15 到达上海转运中心", 0, 49.9, "2026-11-05"),
    ("A1036", "C007", "已签收", "2026-10-28 20:10 已由本人签收", 1, 1580.0, "2026-10-26"),
    ("A1037", "C010", "异常", "2026-11-05 16:40 天气原因航班延误，发货延迟", 0, 88.0, "2026-11-04"),
    ("A1038", "C005", "运输中", "2026-11-06 08:45 到达天津转运中心", 0, 269.0, "2026-11-04"),
    ("A1039", "C006", "已签收", "2026-11-02 09:50 已由代收点签收", 1, 129.0, "2026-10-31"),
    ("A1040", "C012", "派送中", "2026-11-06 10:30 派送中，快递员王师傅 139****5527", 0, 189.0, "2026-11-04"),
    ("A1041", "C003", "已发货", "2026-11-06 09:20 已从成都仓发出", 0, 349.0, "2026-11-06"),
    ("A1042", "C009", "拦截中", "2026-11-05 20:15 客户申请修改地址后重新发出", 0, 99.0, "2026-11-03"),
    ("A1043", "C002", "已签收", "2026-10-27 15:35 已由本人签收", 1, 759.0, "2026-10-25"),
    ("A1044", "C011", "待发货", "2026-11-06 12:50 订单已创建，等待仓库出库", 0, 2199.0, ""),
    ("A1045", "C008", "运输中", "2026-11-06 04:30 离开北京转运中心，发往哈尔滨", 0, 519.0, "2026-11-04"),
]

# 20 条历史工单，让 ticket_stats 的统计结果有真实感
SEED_TICKETS = [
    ("T-001", "物流异常", "我的快递三天没动了"),
    ("T-002", "退款售后", "申请退款一直没人处理"),
    ("T-003", "物流异常", "快递显示签收但我没收到"),
    ("T-004", "账号问题", "手机号换了登不上"),
    ("T-005", "产品使用", "导出的表格打不开"),
    ("T-006", "退款售后", "七天无理由退货运费谁出"),
    ("T-007", "物流异常", "同城快递超过一天还没到"),
    ("T-008", "退款售后", "退款多久到账"),
    ("T-009", "账号问题", "账号被异地登录了"),
    ("T-010", "产品使用", "导出的 CSV 中文乱码"),
    ("T-011", "物流异常", "包裹显示派送中但没收到电话"),
    ("T-012", "退款售后", "商家拒绝退货怎么办"),
    ("T-013", "物流异常", "地址写错了能改吗"),
    ("T-014", "账号问题", "忘记密码且邮箱停用"),
    ("T-015", "产品使用", "批量导入总是失败"),
    ("T-016", "退款售后", "已经发货了还能退款吗"),
    ("T-017", "物流异常", "包裹破损了谁负责"),
    ("T-018", "账号问题", "想注销账号"),
    ("T-019", "产品使用", "打印出来的小票格式不对"),
    ("T-020", "物流异常", "帮我查一下单号 A1002 到哪了"),
    # ---- 扩充：仿真历史工单池（类别分布与真实客服工单结构一致）
    ("T-101", "物流异常", "订单 A1008 三天了还显示在广州转运中心，是不是丢了"),
    ("T-102", "退款售后", "A1018 的退款到现在还没到账，都五天了"),
    ("T-103", "账号问题", "收不到验证码短信，登不进去"),
    ("T-104", "产品使用", "批量导出订单时提示内存不足"),
    ("T-105", "物流异常", "A1014 派送失败，快递员没打电话就走了"),
    ("T-106", "退款售后", "换货的运费应该谁承担"),
    ("T-107", "物流异常", "A1016 包裹破了，里面的东西碎了一角"),
    ("T-108", "账号问题", "想解绑银行卡，找不到入口"),
    ("T-109", "产品使用", "电子发票开出来抬头是错的能重开吗"),
    ("T-110", "其他", "你们双十一有什么优惠活动"),
    ("T-111", "物流异常", "A1025 提示地址不详，但我地址没填错啊"),
    ("T-112", "退款售后", "已经发货了还能拦截退回来吗"),
    ("T-113", "账号问题", "密码改了之后别的设备都登不上了"),
    ("T-114", "产品使用", "手机端上传图片一直转圈失败"),
    ("T-115", "物流异常", "同城件发了一天半还没到"),
    ("T-116", "退款售后", "退款是退回支付宝还是银行卡"),
    ("T-117", "其他", "能帮我推荐一款适合送礼的商品吗"),
    ("T-118", "账号问题", "账号提示存在风险被限制了"),
    ("T-119", "产品使用", "打印面单时条码扫不出来"),
    ("T-120", "物流异常", "A1031 派送失败，我要求放驿站但是没放"),
    ("T-121", "退款售后", "退货寄回去了，什么时候能收到退款"),
    ("T-122", "物流异常", "A1037 说天气延误，到底还要等多久"),
    ("T-123", "账号问题", "别人用我的手机号注册了账号怎么办"),
    ("T-124", "产品使用", "导出的对账单金额和后台对不上"),
    ("T-125", "其他", "你们的发货范围覆盖新疆西藏吗"),
    ("T-126", "退款售后", "七天无理由退货，吊牌剪了还能退吗"),
    ("T-127", "物流异常", "A1042 让我改地址，怎么改完还没动"),
    ("T-128", "账号问题", "更换绑定手机号需要多长时间生效"),
    ("T-129", "产品使用", "软件登录后一直提示网络异常"),
    ("T-130", "其他", "开企业户发票需要提供什么资料"),
]


# ------------------------------------------------------------------ 连接

def _seed_date(ticket_id: str) -> str:
    """给种子工单一个确定的、分布在近 30 天的创建时间。

    用 id 里的数字做确定性映射（不用随机），这样每次重建库结果一致，
    评测可复现；days 过滤也才有真实意义（7 天 / 30 天 / 全量结果不同）。
    """
    import re
    from datetime import datetime, timedelta, timezone

    m = re.search(r"(\d+)", ticket_id)
    n = int(m.group(1)) if m else 0
    days_ago = n % 45                      # 0~44 天前，跨 45 天便于分档验证
    base = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return base.strftime("%Y-%m-%d %H:%M:%S")


def _ensure_dir(path: str) -> None:
    d = os.path.dirname(os.path.abspath(path))
    if d:
        os.makedirs(d, exist_ok=True)


@contextmanager
def get_conn(immediate: bool = False) -> Iterator[sqlite3.Connection]:
    """连接上下文：按配置返回 SQLite 或 PostgreSQL 连接，用完提交/关闭、出错回滚。

    SQLite 并发加固：WAL 模式 + busy_timeout（单机上限）；
    immediate=True 用 BEGIN IMMEDIATE 抢占写锁，保护「先查后写」的读-改-写
    场景（人工入队、客户补充、备注），避免用户连发多条时并发升级锁失败或丢消息；
    多实例生产配 DATABASE_URL + psycopg 切 PostgreSQL，业务 SQL 无需改动。
    """
    from .storage import get_pg_conn, resolve_backend
    if resolve_backend() == "postgres":
        with get_pg_conn() as pg:
            yield pg  # type: ignore[misc]
        return
    _ensure_dir(settings.sqlite_path)
    conn = sqlite3.connect(settings.sqlite_path, timeout=10,
                           isolation_level=None if immediate else "")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    if immediate:
        conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# 双后端共享的轻量列迁移清单：新增列时只改这里，SQLite 与 PostgreSQL
# 启动时都执行，避免"本地正常、生产 500"的 schema 漂移。
DECISION_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("handoff_reason_code", "TEXT"),
    ("cost_tier", "TEXT"),
    ("cost_tokens", "INTEGER DEFAULT 0"),
    ("cost_cny", "REAL DEFAULT 0"),
    ("experiment_name", "TEXT"),
    ("variant", "TEXT"),
    ("customer_id", "TEXT"),
    ("order_id", "TEXT"),
    ("history_json", "TEXT"),
)
HARD_CASE_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("thread_id", "TEXT"),
    ("human_reply", "TEXT"),
    ("ai_draft", "TEXT"),
    ("prompt_version", "TEXT"),
    ("resolved_by", "TEXT"),
    ("resolved_at", "TEXT"),
    ("resolved_note", "TEXT"),
    ("last_check_at", "TEXT"),
    ("last_check_env", "TEXT"),
    ("last_check_result", "TEXT"),
)
FEEDBACK_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("adopted", "INTEGER DEFAULT 1"),
    ("decision_id", "INTEGER"),
    ("query", "TEXT"),
    ("edit_ratio", "REAL DEFAULT 0"),
)


def migrate_columns(cur, dialect: str = "sqlite") -> None:
    """补齐新旧库之间新增的列（幂等）。PG 用 ADD COLUMN IF NOT EXISTS。"""
    from .chat_feedback import CHAT_FEEDBACK_MIGRATIONS
    tables = (
        ("decisions", DECISION_MIGRATIONS),
        ("hard_cases", HARD_CASE_MIGRATIONS),
        ("feedback", FEEDBACK_MIGRATIONS),
        ("chat_feedback", CHAT_FEEDBACK_MIGRATIONS),
    )
    if dialect == "postgres":
        existing = {r[0] for r in cur.execute(
            "SELECT table_name FROM information_schema.tables"
            " WHERE table_schema = current_schema()"
        ).fetchall()}
        for table, cols in tables:
            if table not in existing:
                continue
            for col, ddl in cols:
                cur.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} {ddl}")
        if "chat_feedback" in existing:
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_cf_decision"
                " ON chat_feedback(decision_id, kind)"
            )
        return
    for table, cols in tables:
        info = cur.execute(f"PRAGMA table_info({table})").fetchall()
        if not info:  # 表尚未建立时跳过，由 init_*_schema 建表后再迁移
            continue
        present = {r[1] for r in info}
        for col, ddl in cols:
            if col not in present:
                cur.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
    if cur.execute("PRAGMA table_info(chat_feedback)").fetchall():
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_cf_decision"
            " ON chat_feedback(decision_id, kind)"
        )


def init_db(reset: bool = False) -> None:
    """建表并灌入种子数据。幂等，可反复执行。

    reset=True 会先删表，仅用于本地调试，不要在 CI 里开。
    """
    from .storage import init_postgres_db, resolve_backend, seed_postgres_data
    if resolve_backend() == "postgres":
        init_postgres_db(reset=reset)
        with get_conn() as conn:
            migrate_columns(conn.cursor(), "postgres")
        seed_postgres_data(SEED_CUSTOMERS, SEED_ORDERS, SEED_TICKETS, _seed_date)
        from .prompt_registry import bootstrap_builtin
        bootstrap_builtin()
        return
    with get_conn() as conn:
        cur = conn.cursor()
        if reset:
            for t in ("audit_events", "cost_events", "human_events", "human_queue",
                      "hard_cases", "decisions", "feedback", "tickets", "customers", "orders",
                      "chat_feedback", "experiments", "prompt_versions", "prompt_activation_log"):
                cur.execute(f"DROP TABLE IF EXISTS {t}")
        cur.executescript(SCHEMA)
        # 知识库注册表建表（第②项）。放在这里而非单独入口，保证任何
        # init_db 调用方都自动具备注册表，不会出现"表不存在"的竞态。
        from .kb_registry import init_kb_registry
        init_kb_registry(cur)
        # 人工闭环建表（第④项）
        from .human_loop import init_human_loop
        init_human_loop(cur)
        # 用户对话反馈（赞踩 + 满意度）
        from .chat_feedback import init_chat_feedback
        init_chat_feedback(cur)
        # 内置 prompt 基线登记（第⑨项）：复用同一事务，幂等
        from .prompt_registry import bootstrap_builtin
        bootstrap_builtin(cur)
        # 轻量迁移：旧库可能没有下列列，补上（幂等），与 PG 共用同一份清单
        migrate_columns(cur, "sqlite")
        cur.executemany("INSERT OR IGNORE INTO customers VALUES (?,?,?,?)", SEED_CUSTOMERS)
        cur.executemany("INSERT OR IGNORE INTO orders VALUES (?,?,?,?,?,?,?)", SEED_ORDERS)
        cur.executemany(
            "INSERT OR IGNORE INTO tickets(ticket_id, category, content, created_at) VALUES (?,?,?,?)",
            [(tid, cat, content, _seed_date(tid)) for tid, cat, content in SEED_TICKETS],
        )
        # 回填：按种子 id 精确匹配，把历史库里挤在同一天的种子工单
        # 重新分布到近 30 天，让 days 过滤真实可验证。
        # 只动 SEED_TICKETS 里的 id（确定性集合），不碰用户真实提交的工单；
        # _seed_date 是确定性的，重复执行幂等。
        for tid, _cat, _content in SEED_TICKETS:
            cur.execute(
                "UPDATE tickets SET created_at=? WHERE ticket_id=?",
                (_seed_date(tid), tid),
            )


# ------------------------------------------------------------------ 查询接口

def query_order(order_id: str) -> Optional[dict]:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM orders WHERE order_id = ?", (order_id.strip().upper(),)
        ).fetchone()
    return dict(row) if row else None


def orders_by_customer(customer_id: str) -> list[dict]:
    """后端下发某登录客户的订单列表，前端不再维护硬编码副本。"""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM orders WHERE customer_id=? ORDER BY order_id",
            (customer_id.strip().upper(),),
        ).fetchall()
    return [dict(r) for r in rows]


def query_customer(customer_id: str) -> Optional[dict]:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM customers WHERE customer_id = ?", (customer_id.strip().upper(),)
        ).fetchone()
    return dict(row) if row else None


def ticket_stats(days: int | None = None) -> dict:
    """统计工单分类分布。

    days=None 表示全量；传 N 则只统计最近 N 天（按 created_at）。
    种子数据的 created_at 分布在近 30 天，所以 days=7 与 days=30 结果不同，
    过滤是真实生效的，不是语义占位。
    """
    with get_conn() as conn:
        if days is None:
            rows = conn.execute(
                "SELECT category, COUNT(*) AS n FROM tickets GROUP BY category ORDER BY n DESC"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT category, COUNT(*) AS n FROM tickets"
                " WHERE created_at >= datetime('now', ?) GROUP BY category ORDER BY n DESC",
                (f"-{int(days)} days",),
            ).fetchall()
    total = sum(r["n"] for r in rows)
    return {
        "total": total,
        "days": days,
        "by_category": {r["category"]: r["n"] for r in rows},
    }


def save_ticket(ticket_id: str, content: str, category: str = "",
                confidence: float = 0.0, need_human: bool = False) -> None:
    with get_conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO tickets(ticket_id, category, content, confidence, need_human)"
            " VALUES (?,?,?,?,?)",
            (ticket_id, category, content, confidence, int(need_human)),
        )


def save_feedback(ticket_id: str, ai_draft: str, human_reply: str, category: str = "",
                  adopted: bool = True) -> int:
    """人工改过的草稿写回，作为后续 few-shot 样例的来源。

    adopted=False 用于标记脏反馈（误操作/不适用），这类不进 few-shot。
    """
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO feedback(ticket_id, ai_draft, human_reply, category, adopted)"
            " VALUES (?,?,?,?,?)",
            (ticket_id, ai_draft, human_reply, category, int(adopted)),
        )
        return int(cur.lastrowid or 0)


def recent_feedback(limit: int = 3, adopted_only: bool = True) -> list[dict]:
    """取出最近若干条采纳的人工回复，作为 few-shot 素材。

    只取采纳的：脏反馈进 few-shot 会把模型带偏，这是反馈闭环的质量闸门。
    """
    with get_conn() as conn:
        where = "WHERE adopted=1" if adopted_only else ""
        rows = conn.execute(
            f"SELECT ticket_id, ai_draft, human_reply, category FROM feedback"
            f" {where} ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


def mark_adopted(feedback_id: int, adopted: bool) -> bool:
    """标记某条反馈是否采纳。返回是否命中。"""
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE feedback SET adopted=? WHERE id=?", (int(adopted), feedback_id)
        )
        return cur.rowcount > 0


def feedback_stats() -> dict:
    """反馈闭环看板：总量、采纳量、采纳率、涉及分类。"""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT COUNT(*) AS n, SUM(adopted) AS adopted, category FROM feedback"
            " GROUP BY category"
        ).fetchall()
    total = sum(r["n"] for r in rows)
    adopted = sum(r["adopted"] or 0 for r in rows)
    return {
        "total": total,
        "adopted": adopted,
        "adopt_rate": round(adopted / total, 3) if total else 0.0,
        "by_category": {r["category"]: r["n"] for r in rows},
    }


# ------------------------------------------------------------------ 评测闭环（决策快照 / 难例池 / 归因）

import json as _json


def save_decision(
    ticket_id: str,
    query: str,
    category: str = "",
    confidence: float = 0.0,
    assigned_expert: str = "",
    kb_sources: list[str] | None = None,
    draft_reply: str = "",
    need_human: bool = False,
    handoff_reason: str = "",
    handoff_reason_code: str = "",
    model: str = "",
    git_sha: str = "",
    prompt_version: str = "",
    cost_tier: str = "",
    cost_tokens: int = 0,
    cost_cny: float = 0.0,
    experiment_name: str = "",
    variant: str = "",
    customer_id: str = "",
    order_id: str = "",
    history: list[dict] | None = None,
) -> int:
    """落一条决策快照。失败绝不影响主流程——这是可观测性，不是业务。

    customer_id / order_id / history 为"影子回放"保留真实上下文：
    难例修复验证要用当时同一客户、同一订单、同一段多轮历史重跑，
    而不是让运营去门户把问题重新敲一遍（线上用户不会给你第二次提问机会）。
    """
    try:
        with get_conn() as conn:
            cur = conn.execute(
                "INSERT INTO decisions(ticket_id, query, category, confidence,"
                " assigned_expert, kb_sources, draft_reply, need_human, handoff_reason,"
                " handoff_reason_code, model, git_sha, prompt_version,"
                " cost_tier, cost_tokens, cost_cny, experiment_name, variant,"
                " customer_id, order_id, history_json)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (ticket_id, query, category, confidence, assigned_expert,
                 _json.dumps(kb_sources or [], ensure_ascii=False), draft_reply,
                 int(need_human), handoff_reason, handoff_reason_code,
                 model, git_sha, prompt_version, cost_tier, cost_tokens, cost_cny,
                 experiment_name, variant, customer_id or "", order_id or "",
                 _json.dumps(history or [], ensure_ascii=False)),
            )
            return int(cur.lastrowid or 0)
    except Exception:  # noqa: BLE001 - 快照写入失败不该让工单处理失败
        return 0


def get_decision(decision_id: int) -> dict | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM decisions WHERE id=?", (decision_id,)).fetchone()
    if not row:
        return None
    d = dict(row)
    d["kb_sources"] = _json.loads(d.get("kb_sources") or "[]")
    return d


def _edit_ratio(ai_draft: str, human_reply: str) -> float:
    """草稿被改写的幅度：1 - 字符序列相似度。0=原样采纳，1=完全重写。"""
    from difflib import SequenceMatcher
    a, b = (ai_draft or "").strip(), (human_reply or "").strip()
    if not a and not b:
        return 0.0
    if not a or not b:
        return 1.0
    return round(1.0 - SequenceMatcher(None, a, b).ratio(), 3)


def save_feedback_with_context(
    ticket_id: str,
    ai_draft: str,
    human_reply: str,
    category: str = "",
    adopted: bool = True,
    decision_id: int | None = None,
    query: str = "",
) -> dict:
    """带决策上下文的反馈写入，并**自动沉淀难例**。

    难例触发规则（任一命中即入池）：
    - 人工大幅改写（edit_ratio >= 0.35）：说明 AI 草稿离可用还差得远；
    - 标记弃用（adopted=False）：脏反馈，但同样是"这单没做好"的信号；
    - 关联决策里 need_human=True：Agent 自己放弃了；
    - 关联决策里 confidence 低于阈值：分类就没把握。

    返回写入结果与是否沉淀了难例。
    """
    ratio = _edit_ratio(ai_draft, human_reply)
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO feedback(ticket_id, ai_draft, human_reply, category, adopted,"
            " decision_id, query, edit_ratio) VALUES (?,?,?,?,?,?,?,?)",
            (ticket_id, ai_draft, human_reply, category, int(adopted),
             decision_id, query, ratio),
        )
        fid = int(cur.lastrowid or 0)

    reasons: list[str] = []
    if ratio >= 0.35:
        reasons.append("rewritten")
    if not adopted:
        reasons.append("discarded")
    source = ""
    prompt_version = ""
    decision_conf = 1.0
    if decision_id:
        d = get_decision(decision_id)
        if d:
            if d.get("need_human"):
                reasons.append("escalated")
            decision_conf = d.get("confidence", 1.0) or 1.0
            if decision_conf < 0.6:
                reasons.append("low_confidence")
            srcs = d.get("kb_sources") or []
            source = srcs[0] if srcs else ""
            prompt_version = d.get("prompt_version") or ""

    hard_case_id = 0
    if reasons:
        hard_case_id = add_hard_case(
            query=query or (ai_draft[:120] if ai_draft else ticket_id),
            source=source, category=category, reason="+".join(dict.fromkeys(reasons)),
            ticket_id=ticket_id, decision_id=decision_id or 0,
            thread_id=ticket_id, human_reply=human_reply, ai_draft=ai_draft,
            prompt_version=prompt_version,
        )
    return {
        "feedback_id": fid,
        "edit_ratio": ratio,
        "hard_case_id": hard_case_id,
        "hard_case_reasons": reasons,
    }


def add_hard_case(query: str, source: str = "", category: str = "", reason: str = "",
                  ticket_id: str = "", decision_id: int = 0, thread_id: str = "",
                  human_reply: str = "", ai_draft: str = "", prompt_version: str = "",
                  conn=None) -> int:
    """往难例池加一条。去重：同 query + 同 reason 不重复入池。

    conn 可选：在同一事务中写入时传入现有连接，避免嵌套连接导致写锁冲突。
    """
    def _insert(c):
        exists = c.execute(
            "SELECT id FROM hard_cases WHERE query=? AND reason=? AND resolved=0",
            (query, reason),
        ).fetchone()
        if exists:
            return int(exists["id"])
        cur = c.execute(
            "INSERT INTO hard_cases(query, source, category, reason, ticket_id, decision_id,"
            " thread_id, human_reply, ai_draft, prompt_version)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (query, source, category, reason, ticket_id, decision_id,
             thread_id or ticket_id, human_reply, ai_draft, prompt_version),
        )
        return int(cur.lastrowid or 0)

    if conn is not None:
        return _insert(conn)
    with get_conn(immediate=True) as c:
        return _insert(c)


def list_hard_cases(include_resolved: bool = False, limit: int = 200) -> list[dict]:
    with get_conn() as conn:
        where = "" if include_resolved else "WHERE resolved=0"
        rows = conn.execute(
            f"SELECT * FROM hard_cases {where} ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return [dict(r) for r in rows]


def resolve_hard_case(case_id: int, resolved: bool = True, by: str = "manual",
                      note: str = "", conn=None) -> bool:
    """关闭/重开难例。by 区分人工确认与自动复测通过，便于回答"这条到底修没修"。"""
    def _update(c):
        if resolved:
            cur = c.execute(
                "UPDATE hard_cases SET resolved=1, resolved_by=?, resolved_at=CURRENT_TIMESTAMP,"
                " resolved_note=? WHERE id=?",
                (by or "manual", note or "", case_id),
            )
        else:
            cur = c.execute(
                "UPDATE hard_cases SET resolved=0, resolved_by=NULL, resolved_at=NULL,"
                " resolved_note=NULL WHERE id=?",
                (case_id,),
            )
        return cur.rowcount > 0

    if conn is not None:
        return _update(conn)
    with get_conn(immediate=True) as c:
        return _update(c)


def hard_case_stats() -> dict:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT reason, resolved, resolved_by, COUNT(*) AS n FROM hard_cases"
            " GROUP BY reason, resolved, resolved_by"
        ).fetchall()
    total = sum(r["n"] for r in rows)
    open_n = sum(r["n"] for r in rows if not r["resolved"])
    by_reason: dict[str, int] = {}
    for r in rows:
        by_reason[r["reason"]] = by_reason.get(r["reason"], 0) + r["n"]
    return {
        "total": total,
        "open": open_n,
        "resolved": total - open_n,
        "auto_resolved": sum(r["n"] for r in rows if r["resolved"] and r["resolved_by"] == "auto"),
        "manual_resolved": sum(r["n"] for r in rows
                               if r["resolved"] and r["resolved_by"] != "auto"),
        "by_reason": by_reason,
    }


def feedback_stats_by_version() -> dict:
    """按构建版本归因采纳率/改写率——回答"这次改动到底有没有变好"。

    没有这个，prompt/模型改了也只能拍脑袋说"感觉好点了"。
    """
    with get_conn() as conn:
        # 反馈通过 decision_id 关联到版本；没关联的单列到 unknown
        rows = conn.execute(
            "SELECT COALESCE(d.git_sha,'unknown') AS sha,"
            " COUNT(*) AS n, SUM(f.adopted) AS adopted,"
            " AVG(f.edit_ratio) AS avg_edit"
            " FROM feedback f LEFT JOIN decisions d ON f.decision_id=d.id"
            " GROUP BY sha ORDER BY n DESC"
        ).fetchall()
    by_version = {}
    for r in rows:
        n = r["n"]
        by_version[r["sha"]] = {
            "n": n,
            "adopt_rate": round((r["adopted"] or 0) / n, 3) if n else 0.0,
            "avg_edit_ratio": round(r["avg_edit"] or 0, 3),
        }
    # 转人工率按版本（决策快照里直接有）
    with get_conn() as conn:
        erows = conn.execute(
            "SELECT git_sha, COUNT(*) AS n, SUM(need_human) AS esc"
            " FROM decisions GROUP BY git_sha"
        ).fetchall()
    for r in erows:
        sha = r["git_sha"] or "unknown"
        v = by_version.setdefault(sha, {"n": 0, "adopt_rate": 0.0, "avg_edit_ratio": 0.0})
        v["decisions"] = r["n"]
        v["escalate_rate"] = round((r["esc"] or 0) / r["n"], 3) if r["n"] else 0.0
    return by_version


# ------------------------------------------------------------------ 成本归因（第⑥项）

def save_cost_events(
    decision_id: int,
    ticket_id: str,
    tier: str,
    reasons: list[str] | None,
    usage: list[dict] | None,
) -> int:
    """落每次真实 LLM 调用的成本明细；rule 档 usage 为空则不写行。"""
    rows = [u for u in (usage or []) if isinstance(u, dict)]
    if not rows:
        return 0
    try:
        with get_conn() as conn:
            conn.executemany(
                "INSERT INTO cost_events(decision_id, ticket_id, tier, route_reasons,"
                " stage, model, prompt_tokens, completion_tokens, estimated_cost_cny, priced)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                [
                    (decision_id, ticket_id, tier,
                     _json.dumps(reasons or [], ensure_ascii=False),
                     r.get("stage", ""), r.get("model", ""),
                     int(r.get("prompt_tokens") or 0),
                     int(r.get("completion_tokens") or 0),
                     float(r.get("estimated_cost_cny") or 0.0),
                     int(bool(r.get("priced", True))))
                    for r in rows
                ],
            )
        return len(rows)
    except Exception:  # noqa: BLE001 - 成本埋点不影响工单返回
        return 0


def get_cost_events(decision_id: int) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM cost_events WHERE decision_id=? ORDER BY id", (decision_id,)
        ).fetchall()
    return [dict(r) for r in rows]


def cost_stats(days: int = 7) -> dict:
    """按档位/阶段/模型聚合成本与 token，并附当前单价表供审计。"""
    from .cost import price_table

    day_clause = ""
    params: tuple = ()
    if days > 0:
        day_clause = " WHERE created_at >= datetime('now', ?)"
        params = (f"-{days} days",)
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT tier, stage, model, COUNT(*) AS calls,"
            " SUM(prompt_tokens) AS pin, SUM(completion_tokens) AS pout,"
            " SUM(estimated_cost_cny) AS cost, SUM(priced) AS priced_calls"
            " FROM cost_events" + day_clause +
            " GROUP BY tier, stage, model ORDER BY calls DESC",
            params,
        ).fetchall()
        total_row = conn.execute(
            "SELECT COUNT(*) AS calls, SUM(prompt_tokens) AS pin,"
            " SUM(completion_tokens) AS pout, SUM(estimated_cost_cny) AS cost"
            " FROM cost_events" + day_clause, params,
        ).fetchone()
        tier_rows = conn.execute(
            "SELECT COALESCE(cost_tier,'unknown') AS tier, COUNT(*) AS n,"
            " SUM(cost_tokens) AS tokens, SUM(cost_cny) AS cost"
            " FROM decisions" + day_clause.replace("created_at", "decisions.created_at") +
            " GROUP BY tier ORDER BY n DESC", params,
        ).fetchall()
    by_tier: dict[str, dict] = {}
    by_stage: dict[str, dict] = {}
    by_model: dict[str, dict] = {}
    unpriced: set[str] = set()
    for r in rows:
        for bucket, key in ((by_tier, r["tier"] or "unknown"),
                            (by_stage, r["stage"] or "unknown"),
                            (by_model, r["model"] or "unknown")):
            v = bucket.setdefault(key, {"calls": 0, "prompt_tokens": 0,
                                        "completion_tokens": 0, "estimated_cost_cny": 0.0})
            v["calls"] += int(r["calls"] or 0)
            v["prompt_tokens"] += int(r["pin"] or 0)
            v["completion_tokens"] += int(r["pout"] or 0)
            v["estimated_cost_cny"] = round(
                v["estimated_cost_cny"] + float(r["cost"] or 0.0), 8)
        if int(r["priced_calls"] or 0) < int(r["calls"] or 0):
            unpriced.add(r["model"] or "unknown")
    return {
        "period_days": days,
        "total_calls": int(total_row["calls"] or 0),
        "total_prompt_tokens": int(total_row["pin"] or 0),
        "total_completion_tokens": int(total_row["pout"] or 0),
        "total_tokens": int(total_row["pin"] or 0) + int(total_row["pout"] or 0),
        "total_estimated_cost_cny": round(float(total_row["cost"] or 0.0), 8),
        "by_tier": by_tier,
        "by_stage": by_stage,
        "by_model": by_model,
        "decisions_by_tier": {
            r["tier"]: {"n": int(r["n"] or 0), "tokens": int(r["tokens"] or 0),
                        "estimated_cost_cny": round(float(r["cost"] or 0.0), 8)}
            for r in tier_rows
        },
        "prices": price_table(),
        "unpriced_models": sorted(unpriced),
        "note": "按 COST_PRICE_JSON 单价估算（元/百万 token），非账单实付金额",
    }
