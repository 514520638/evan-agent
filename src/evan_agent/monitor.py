"""本人用量明细。调用关联信息通过 ContextVar 在异步任务和工作线程间传递。"""

import json
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta
from hashlib import sha256
from uuid import uuid4
from zoneinfo import ZoneInfo

from evan_agent.conversation_db import private_connection

ZONE = ZoneInfo("Asia/Shanghai")
current = ContextVar("usage_trace", default=None)
DEFAULTS = dict(
    daily=0,
    weekly=0,
    spike=3,
    turn=100000,
    visitor=500000,
    failures=5,
    remaining=20,
    background=100000,
)


class BudgetReached(RuntimeError):
    pass


def brief(text):
    text = re.sub(
        r"(?i)(?:sk-|ark-|bearer\s+|password\s*[=:]|token\s*[=:]|密码[：:])\S+|[\w.-]+@[\w.-]+|\d{7,}",
        "***",
        str(text),
    )
    return " ".join(text.split())[:100]


@contextmanager
def trace(root, role, label, *, actor="", question=None, key=None):
    context = dict(
        root=root,
        role=role,
        label=brief(label),
        trace=key or uuid4().hex,
        actor=sha256(actor.encode()).hexdigest()[:16] if actor else "",
        question=question,
    )
    token = current.set(context)
    try:
        yield context
    finally:
        current.reset(token)


def connect(root):
    db = private_connection(root / "usage.sqlite3")
    db.row_factory = sqlite3.Row
    db.executescript("""
    CREATE TABLE IF NOT EXISTS events(
      id INTEGER PRIMARY KEY, ts INTEGER, day TEXT, trace TEXT, actor TEXT, role TEXT,
      label TEXT, question INTEGER, feature TEXT, model TEXT, input INTEGER, output INTEGER,
      total INTEGER, failed INTEGER, cost REAL, extras TEXT);
    CREATE INDEX IF NOT EXISTS usage_day ON events(day,feature);
    CREATE INDEX IF NOT EXISTS usage_trace ON events(trace);
    CREATE INDEX IF NOT EXISTS usage_ts ON events(ts);
    CREATE TABLE IF NOT EXISTS limits(id INTEGER PRIMARY KEY, config TEXT);
    CREATE TABLE IF NOT EXISTS reports(period TEXT PRIMARY KEY, start TEXT, end TEXT, body TEXT);
    """)
    return db


def limits(db):
    row = db.execute("SELECT config FROM limits WHERE id=1").fetchone()
    return {**DEFAULTS, **(json.loads(row[0]) if row else {})}


def configure(root, changes):
    if not changes or any(
        k not in DEFAULTS
        or type(v) is not int
        or not 0 <= v <= (100 if k == "remaining" else 10**12)
        for k, v in changes.items()
    ):
        raise ValueError("请检查用量阈值。")
    with closing(connect(root)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        result = {**limits(db), **changes}
        db.execute("INSERT OR REPLACE INTO limits VALUES(1,?)", (json.dumps(result),))
        return result


def budget():
    """以已回传的 Token 为准，超额后拦截后续请求。"""
    ctx = current.get()
    if not ctx:
        return
    with closing(connect(ctx["root"])) as db:
        config = limits(db)
        if not (config["daily"] or config["weekly"]):
            return
        today = datetime.now(ZONE).date()
        for field, start in [
            ("daily", today),
            ("weekly", today - timedelta(days=today.weekday())),
        ]:
            if config[field]:
                used = db.execute(
                    "SELECT sum(total) FROM events WHERE day BETWEEN ? AND ?",
                    (str(start), str(today)),
                ).fetchone()[0]
                if (used or 0) >= config[field]:
                    raise BudgetReached("已达到 Agent Token 预算，请在模型用量中调整。")


# 标准服务公开价，按单次请求的输入长度选择 M3 档位。
RATES = {
    "MiniMax-M4": (5, 20),
    "MiniMax-M4-Highspeed": (10, 40),
    "MiniMax-M3.1-Flash": (1, 4),
    "MiniMax-M3": (2.1, 8.4),
}


def estimate(model, incoming, outgoing, details):
    if model in RATES:
        a, b = RATES[model]
        factor = 2 if model == "MiniMax-M3" and incoming > 512000 else 1
        return (incoming * a + outgoing * b) * factor / 1_000_000
    if model.startswith("MiniMax-H3-Image"):
        ref = details.get("imageInput", 0)
        speed = 2 if model.endswith("Highspeed") else 1
        return ((incoming - ref) * 15 + speed * (ref * 10 + outgoing * 25)) / 1_000_000
    if model.startswith("speech-2.8-") and details.get("characters"):
        return details["characters"] * (2 if model.endswith("turbo") else 3.5) / 10000
    if model == "asr-1.0" and details.get("seconds"):
        return details["seconds"] * 2.5 / 3600


def capture(record):
    ctx = current.get()
    if not ctx:
        return
    event = record["event"]
    if event.startswith("model."):
        feature = "本人聊天" if ctx["role"] == "owner" else "访客聊天"
    elif event.startswith("usage."):
        feature = record["feature"]
    elif event == "turn.end":
        feature = "本轮耗时"
    elif event.startswith("tool."):
        feature = "MCP 工具" if record.get("mcp") else "工具调用"
    elif event.startswith("summary."):
        feature = "摘要压缩"
    else:
        return
    usage = record.get("usage") or {}
    model = record.get("model") or record.get("requested_model") or ""
    incoming = usage.get("input_tokens", usage.get("prompt_tokens"))
    outgoing = usage.get("output_tokens", usage.get("completion_tokens"))
    total = usage.get("total_tokens")
    if total is None and (incoming is not None or outgoing is not None):
        total = (incoming or 0) + (outgoing or 0)
    extras = {
        k: record[k]
        for k in (
            "duration_ms",
            "error_type",
            "status",
            "tool",
            "mcp",
            "messages_before",
            "messages_after",
            "characters",
            "seconds",
            "images",
            "dimensions",
            "references",
            "bytes",
            "results",
            "chapter",
            "batch",
            "batches",
            "attempt",
            "source",
            "hits",
            "trigger",
            "voice",
            "before_tokens",
            "after_tokens",
            "first_text_ms",
            "pages",
            "query",
        )
        if k in record
    }
    if "archive_hits" in ctx and feature in ("本人聊天", "访客聊天"):
        extras["hits"] = ctx.pop("archive_hits")
    if "batch" in ctx:
        extras.update(
            batch=ctx["batch"], batches=ctx["batches"], attempt=ctx["attempt"]
        )
    if event.startswith("summary.") and "before_tokens" in extras:
        extras["trigger"] = record.get("trigger", "历史摘要")
    if "generated_images" in usage:
        extras["images"] = usage["generated_images"]
    if "image_tokens" in (usage.get("input_tokens_details") or {}):
        extras["imageInput"] = usage["input_tokens_details"]["image_tokens"]
    priced = (
        (incoming is not None and outgoing is not None)
        or extras.get("characters")
        or extras.get("seconds")
    )
    cost = estimate(model, incoming or 0, outgoing or 0, extras) if priced else None
    failed = event.endswith(".error") or record.get("status") == "error"
    now = datetime.now(ZONE)
    with closing(connect(ctx["root"])) as db, db:
        db.execute(
            """INSERT INTO events(ts,day,trace,actor,role,label,question,feature,model,input,output,total,failed,cost,extras)
                      VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                int(now.timestamp()),
                str(now.date()),
                ctx["trace"],
                ctx["actor"],
                ctx["role"],
                ctx["label"],
                ctx["question"],
                feature,
                model,
                incoming,
                outgoing,
                total,
                failed,
                cost,
                json.dumps(extras, ensure_ascii=False),
            ),
        )


def details(root, feature, start, end, offset, trace_id):
    with closing(connect(root)) as db:
        if trace_id:
            condition, args = "trace=?", (trace_id,)
        else:
            condition, args = "day BETWEEN ? AND ? AND feature=?", (start, end, feature)
        order = "ASC" if trace_id else "DESC"
        rows = db.execute(
            f"SELECT * FROM events WHERE {condition} ORDER BY id {order} LIMIT 31 OFFSET ?",
            (*args, offset),
        ).fetchall()
        items = [dict(row) for row in rows[:30]]
        for item in items:
            item["extras"] = json.loads(item["extras"])
            item.pop("actor")
        guest_db = root / "guest_questions.sqlite3"
        if guest_db.exists():
            with closing(private_connection(guest_db)) as guests:
                for item in items:
                    if item["question"]:
                        region = guests.execute(
                            "SELECT region FROM guest_questions WHERE id=?",
                            (item["question"],),
                        ).fetchone()
                        item["region"] = region[0] if region else None
        totals = db.execute(
            f"""SELECT count(*),sum(total),sum(cost),sum(failed),
            sum(feature IN ('本人聊天','访客聊天')), sum(feature IN ('工具调用','MCP 工具'))
            FROM events WHERE {condition}""",
            args,
        ).fetchone()
        return dict(
            items=items,
            more=len(rows) > 30,
            count=totals[0],
            total=totals[1],
            cost=totals[2],
            failed=totals[3],
            model_calls=totals[4],
            tool_calls=totals[5],
        )


def maintain(root):
    today = datetime.now(ZONE).date()
    with closing(connect(root)) as db, db:
        db.execute(
            "DELETE FROM events WHERE day<?", (str(today - timedelta(days=183)),)
        )
        db.execute(
            "DELETE FROM reports WHERE end<?", (str(today - timedelta(days=183)),)
        )
        for kind, end, span in [
            ("日报", today - timedelta(days=1), 1),
            ("周报", today - timedelta(days=today.weekday() + 1), 7),
        ]:
            period = kind + " " + str(end)
            if db.execute("SELECT 1 FROM reports WHERE period=?", (period,)).fetchone():
                continue
            start = end - timedelta(days=span - 1)
            rows = db.execute(
                """SELECT feature,sum(total) tokens,sum(cost) cost,sum(failed) failures,count(*) calls
                FROM events WHERE day BETWEEN ? AND ? AND feature NOT IN ('工具调用','摘要压缩','本轮耗时')
                GROUP BY feature ORDER BY tokens DESC""",
                (str(start), str(end)),
            ).fetchall()
            db.execute(
                "INSERT INTO reports VALUES(?,?,?,?)",
                (period, str(start), str(end), json.dumps([dict(r) for r in rows])),
            )


def overview(root):
    today = datetime.now(ZONE).date()
    with closing(connect(root)) as db:
        cfg = limits(db)
        alerts = []

        def alert(key, value, text):
            if cfg[key] and value >= cfg[key]:
                alerts.append(text)

        week = str(today - timedelta(days=today.weekday()))
        daily, weekly, previous, background = db.execute(
            """SELECT sum(CASE WHEN day=? THEN total END),
          sum(CASE WHEN day>=? THEN total END),sum(CASE WHEN day<? THEN total END),
          sum(CASE WHEN role='background' AND day=? THEN total END) FROM events WHERE day>=?""",
            (str(today), week, str(today), str(today), str(today - timedelta(days=7))),
        ).fetchone()
        alert("daily", daily or 0, "Agent 今日预算已用完")
        alert("weekly", weekly or 0, "Agent 本周预算已用完")
        alert(
            "background",
            background or 0,
            f"今日后台任务已消耗 {background or 0:,} Token",
        )
        if previous:
            ratio = (daily or 0) * 7 / previous
            alert("spike", ratio, f"今日用量为前七天日均的 {ratio:.1f} 倍")
        for field, sql, arg, label in [
            (
                "turn",
                'SELECT max(n) FROM (SELECT sum(total) n FROM events WHERE day=? AND role!="background" GROUP BY trace)',
                str(today),
                "今日单轮最高",
            ),
            (
                "visitor",
                "SELECT max(n) FROM (SELECT sum(total) n FROM events WHERE ts>=? AND role='guest' AND actor!='' GROUP BY actor)",
                int(time.time()) - 3600,
                "近一小时单个访客会话最高",
            ),
        ]:
            count = db.execute(sql, (arg,)).fetchone()[0] or 0
            alert(field, count, f"{label} {count:,} Token")
        for feature, count in db.execute(
            "SELECT feature,count(*) FROM events WHERE failed=1 AND ts>=? GROUP BY feature",
            (int(time.time()) - 600,),
        ):
            alert("failures", count, f"{feature} 近 10 分钟失败 {count} 次")
        reports = [
            dict(period=r[0], start=r[1], end=r[2], rows=json.loads(r[3]))
            for r in db.execute(
                "SELECT period,start,end,body FROM reports ORDER BY end DESC LIMIT 16"
            )
        ]
        return dict(
            config=cfg,
            alerts=alerts,
            reports=reports,
            daily=daily or 0,
            weekly=weekly or 0,
        )
