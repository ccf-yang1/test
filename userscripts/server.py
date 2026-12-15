#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""EasyCon —— 点击记录采集与可视化服务

零第三方依赖：仅使用 Python 标准库（http.server + sqlite3）。
启动：python server.py           # 默认 0.0.0.0:8000
      python server.py 9000      # 指定端口
      EASYCON_PORT=9000 python server.py

接口：
    GET  /health                      健康检查，返回 200 + JSON
    POST /updatedata                  提交一大段文本（每行一条）
    GET  /api/summary                 全局概览（连续天数、峰值时段等）
    GET  /api/stats/today?day=        当天 24 小时分布
    GET  /api/stats/week?day=         本周 7 天汇总 + 本周时段分布
    GET  /api/records?offset=&limit=&kind=&q=&day=
    GET  /api/heatmap?weeks=8         近 N 周 星期×小时 热力图
    GET  /api/calendar?month=YYYY-MM  当月日历（每天的点击量）
    GET  /api/trend?days=30           近 N 天趋势
    GET  /api/config                  当前生效的解析配置（示例行、规则数）
    GET  /api/export.csv?from=&to=    导出 CSV
"""

from __future__ import annotations

import copy
import csv
import hashlib
import io
import json
import mimetypes
import os
import re
import sqlite3
import sys
import threading
import traceback
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
CONFIG_PATH = Path(os.environ.get("EASYCON_CONFIG") or (BASE_DIR / "config.json"))

DEFAULT_CONFIG = {
    "server": {"host": "0.0.0.0", "port": 8000},
    "database": "sqlite.db",
    "parsing": {
        "example_line": "时间： 2026年11月11日 13:01",
        "hour_only_uses_today": True,
        "time_patterns": [
            r"(?P<year>\d{4})\s*年\s*(?P<month>\d{1,2})\s*月\s*(?P<day>\d{1,2})\s*[日号]?\s*"
            r"(?P<hour>\d{1,2})\s*[:：时]\s*(?P<minute>\d{1,2})(?:\s*[:：分]\s*(?P<second>\d{1,2}))?",
            r"(?P<year>\d{4})\s*[-/.]\s*(?P<month>\d{1,2})\s*[-/.]\s*(?P<day>\d{1,2})\s*[T\s]+"
            r"(?P<hour>\d{1,2})\s*[:：]\s*(?P<minute>\d{1,2})(?:\s*[:：]\s*(?P<second>\d{1,2}))?",
            r"(?P<month>\d{1,2})\s*月\s*(?P<day>\d{1,2})\s*[日号]?\s*"
            r"(?P<hour>\d{1,2})\s*[:：]\s*(?P<minute>\d{1,2})",
            r"(?:时间|time)\s*[:：]?\s*(?P<hour>\d{1,2})\s*[:：]\s*(?P<minute>\d{1,2})",
        ],
    },
}


def _deep_merge(base: dict, override: dict) -> dict:
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], value)
        else:
            base[key] = value
    return base


def load_config(path: Path) -> dict:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    if path.is_file():
        try:
            user = json.loads(path.read_text(encoding="utf-8-sig"))
            if isinstance(user, dict):
                _deep_merge(cfg, user)
        except (OSError, json.JSONDecodeError) as exc:
            print(f"[配置] 读取 {path} 失败，改用默认配置：{exc}")
    return cfg


CONFIG = load_config(CONFIG_PATH)
_DB_VALUE = str(CONFIG.get("database") or "sqlite.db")
DB_PATH = Path(
    os.environ.get("EASYCON_DB")
    or (Path(_DB_VALUE) if os.path.isabs(_DB_VALUE) else BASE_DIR / _DB_VALUE)
)
HOST = os.environ.get("EASYCON_HOST") or str(CONFIG["server"].get("host") or "0.0.0.0")
PORT = int(
    os.environ.get("EASYCON_PORT")
    or (sys.argv[1] if len(sys.argv) > 1 else CONFIG["server"].get("port") or 8000)
)
MAX_BODY = 8 * 1024 * 1024


def compile_patterns() -> list:
    patterns = []
    for raw in CONFIG["parsing"].get("time_patterns") or []:
        try:
            patterns.append(re.compile(str(raw), re.IGNORECASE))
        except re.error as exc:
            print(f"[配置] 忽略非法正则 {raw!r}：{exc}")
    if not patterns:
        print("[配置] time_patterns 为空，所有行都会按备注保存")
    return patterns


TIME_PATTERNS = compile_patterns()

WEEKDAY_CN = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
TS_FMT = "%Y-%m-%d %H:%M:%S"

SCHEMA = """
CREATE TABLE IF NOT EXISTS records (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    raw           TEXT    NOT NULL,              -- 原始行（已规范化空白）
    raw_key       TEXT    NOT NULL UNIQUE,       -- 去重键：规范化后的整行内容
    kind          TEXT    NOT NULL,              -- click | note
    occurred_at   TEXT,                          -- 'YYYY-MM-DD HH:MM:SS'，备注可能为 NULL
    day           TEXT,                          -- 'YYYY-MM-DD'
    hour          INTEGER,                       -- 0-23
    seen_count    INTEGER NOT NULL DEFAULT 1,    -- 重复提交次数
    first_seen_at TEXT    NOT NULL,
    last_seen_at  TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_records_day      ON records(day);
CREATE INDEX IF NOT EXISTS idx_records_kind_day ON records(kind, day);
CREATE INDEX IF NOT EXISTS idx_records_time     ON records(occurred_at DESC);

CREATE TABLE IF NOT EXISTS sync_state (
    id            INTEGER PRIMARY KEY CHECK (id = 1),
    length        INTEGER NOT NULL DEFAULT 0,
    sha256        TEXT    NOT NULL DEFAULT '',
    last_click_ts TEXT,
    updated_at    TEXT
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS imports (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    received_at   TEXT    NOT NULL,
    source        TEXT,
    total_lines   INTEGER NOT NULL DEFAULT 0,
    saved         INTEGER NOT NULL DEFAULT 0,
    duplicated    INTEGER NOT NULL DEFAULT 0,
    skipped       INTEGER NOT NULL DEFAULT 0
);
"""

SCHEMA_VERSION = 3

_db_lock = threading.Lock()
_db_ready = False


# --------------------------------------------------------------------------- #
# 数据库
# --------------------------------------------------------------------------- #
def _ensure_schema(conn: sqlite3.Connection, from_version: int = 0) -> None:
    conn.executescript(SCHEMA)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
    except sqlite3.DatabaseError:
        pass
    if from_version < 3:
        # v3 迁移：不再统计重复次数，把历史 seen_count 统一归 1
        conn.execute("UPDATE records SET seen_count = 1 WHERE seen_count != 1")
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.commit()


def connect() -> sqlite3.Connection:
    """打开连接；缺表/删库会自动建表，并从 v1 平滑迁移到当前 schema 版本。"""
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    try:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    except sqlite3.DatabaseError:
        version = 0
    if version < SCHEMA_VERSION:
        with _db_lock:
            try:
                version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            except sqlite3.DatabaseError:
                version = 0
            if version < SCHEMA_VERSION:
                _ensure_schema(conn, version)

    # 记录总数计数器（避免每次写入都 COUNT(*) 全表扫描）
    try:
        if conn.execute("SELECT 1 FROM meta WHERE key = 'records_count'").fetchone() is None:
            with _db_lock:
                if conn.execute("SELECT 1 FROM meta WHERE key = 'records_count'").fetchone() is None:
                    total = int(conn.execute("SELECT COUNT(*) FROM records").fetchone()[0])
                    conn.execute(
                        "INSERT INTO meta(key, value) VALUES('records_count', ?)", (total,)
                    )
                    conn.commit()
    except sqlite3.DatabaseError:
        pass
    return conn


def init_db() -> None:
    global _db_ready
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = connect()
    conn.close()
    _db_ready = True


# --------------------------------------------------------------------------- #
# 解析
# --------------------------------------------------------------------------- #
def normalize_line(line: str) -> str:
    s = line.replace("\u3000", " ").replace("\r", " ").replace("\t", " ")
    return re.sub(r"\s+", " ", s).strip()


def parse_line(line: str, now: datetime | None = None) -> dict | None:
    """解析一行：用 config.json 里的 time_patterns 在整行中搜索时间。

    - 时间可以出现在任意位置（行首、行中、加任意前后缀）
    - 匹配不上时间的非空行作为 note 保存
    """
    text = normalize_line(line)
    if not text:
        return None
    now = now or datetime.now()
    base = {"raw": text, "raw_key": text, "occurred_at": None, "day": None, "hour": None}

    for pattern in TIME_PATTERNS:
        match = pattern.search(text)
        if not match:
            continue

        groups = {
            key: (int(value) if value not in (None, "") else None)
            for key, value in match.groupdict().items()
        }
        hour = groups.get("hour") or 0
        minute = groups.get("minute") or 0
        second = groups.get("second") or 0
        month = groups.get("month")
        day = groups.get("day")
        year = groups.get("year") or now.year

        try:
            if month is None or day is None:
                if not CONFIG["parsing"].get("hour_only_uses_today", True):
                    return {**base, "kind": "note"}
                dt = now.replace(hour=hour, minute=minute, second=second, microsecond=0)
                if dt > now:
                    dt -= timedelta(days=1)
            else:
                dt = datetime(year, month, day, hour, minute, second)
        except ValueError:
            return {**base, "kind": "note"}

        return {
            **base,
            "kind": "click",
            "occurred_at": dt.strftime(TS_FMT),
            "day": dt.strftime("%Y-%m-%d"),
            "hour": dt.hour,
        }

    return {**base, "kind": "note"}


# --------------------------------------------------------------------------- #
# 写入
# --------------------------------------------------------------------------- #
def _load_sync_state(conn):
    row = conn.execute(
        "SELECT length, sha256, last_click_ts FROM sync_state WHERE id = 1"
    ).fetchone()
    return dict(row) if row else None


def ingest_text(text: str, source: str = "http") -> dict:
    """写入一大段文本。

    - 已存在的行直接跳过，不写库、不累加 seen_count；
    - 若本次文本是在上次文本末尾纯追加，只解析新增的后缀（增量模式）；
    - 否则走全量模式，用临时表 + 一条 INSERT ... SELECT 批量入库。
    """
    now = datetime.now()
    now_iso = now.strftime(TS_FMT)
    norm = text.replace("\r\n", "\n").replace("\r", "\n")
    received_lines = norm.count("\n") + (0 if norm.endswith("\n") or not norm else 1)
    result = {
        "received_lines": received_lines,
        "saved": 0,
        "duplicated": 0,
        "skipped": 0,
        "clicks": 0,
        "notes": 0,
        "parsed_lines": 0,
        "mode": "full",
    }

    conn = connect()
    try:
        with conn:
            state = _load_sync_state(conn)
            last_click_ts = None
            delta_lines = None

            if (state and state["length"]
                    and len(norm) >= state["length"]
                    and norm[state["length"] - 1] == "\n"
                    and hashlib.sha256(norm[: state["length"]].encode("utf-8")).hexdigest()
                    == state["sha256"]):
                # 纯追加：只处理新增部分
                delta_lines = norm[state["length"]:].splitlines()
                last_click_ts = state["last_click_ts"]
                result["mode"] = "incremental"
            else:
                delta_lines = norm.splitlines()

            rows = []
            for raw in delta_lines:
                parsed = parse_line(raw, now)
                if parsed is None:
                    result["skipped"] += 1
                    continue
                if parsed["kind"] == "click":
                    last_click_ts = parsed["occurred_at"]
                elif last_click_ts:
                    # 备注行继承上一条时间行的时间，保证倒序列表中的位置符合原文顺序
                    parsed["occurred_at"] = last_click_ts
                    parsed["day"] = last_click_ts[:10]
                    parsed["hour"] = int(last_click_ts[11:13])
                rows.append((
                    parsed["raw"],
                    parsed["raw_key"],
                    parsed["kind"],
                    parsed["occurred_at"],
                    parsed["day"],
                    parsed["hour"],
                ))
            result["parsed_lines"] = len(rows)

            if rows:
                conn.execute(
                    "CREATE TEMP TABLE IF NOT EXISTS stage ("
                    " raw TEXT, raw_key TEXT PRIMARY KEY, kind TEXT,"
                    " occurred_at TEXT, day TEXT, hour INTEGER)"
                )
                conn.execute("DELETE FROM stage")
                conn.executemany("INSERT OR IGNORE INTO stage VALUES(?,?,?,?,?,?)", rows)

                new_by_kind = {
                    r[0]: int(r[1])
                    for r in conn.execute(
                        "SELECT s.kind, COUNT(*) FROM stage s"
                        " WHERE NOT EXISTS (SELECT 1 FROM records r WHERE r.raw_key = s.raw_key)"
                        " GROUP BY s.kind"
                    ).fetchall()
                }
                before = conn.total_changes
                conn.execute(
                    "INSERT INTO records(raw, raw_key, kind, occurred_at, day, hour,"
                    " seen_count, first_seen_at, last_seen_at)"
                    " SELECT raw, raw_key, kind, occurred_at, day, hour, 1, ?, ? FROM stage s"
                    " WHERE NOT EXISTS (SELECT 1 FROM records r WHERE r.raw_key = s.raw_key)",
                    (now_iso, now_iso),
                )
                saved = int(conn.total_changes - before)
                result["saved"] = saved
                result["clicks"] = int(new_by_kind.get("click", 0))
                result["notes"] = int(new_by_kind.get("note", 0))
                result["duplicated"] = result["parsed_lines"] - saved

                conn.execute(
                    "UPDATE meta SET value = value + ? WHERE key = 'records_count'", (saved,)
                )

            conn.execute(
                "INSERT INTO sync_state(id, length, sha256, last_click_ts, updated_at)"
                " VALUES(1, ?, ?, ?, ?)"
                " ON CONFLICT(id) DO UPDATE SET length = excluded.length,"
                " sha256 = excluded.sha256, last_click_ts = excluded.last_click_ts,"
                " updated_at = excluded.updated_at",
                (len(norm), hashlib.sha256(norm.encode("utf-8")).hexdigest(), last_click_ts, now_iso),
            )
            conn.execute(
                "INSERT INTO imports(received_at, source, total_lines, saved, duplicated, skipped)"
                " VALUES(?,?,?,?,?,?)",
                (now_iso, source, received_lines, result["saved"], result["duplicated"], result["skipped"]),
            )

            row = conn.execute("SELECT value FROM meta WHERE key = 'records_count'").fetchone()
            result["total_records"] = int(row[0]) if row else 0
    finally:
        conn.close()
    return result


# --------------------------------------------------------------------------- #
# 查询
# --------------------------------------------------------------------------- #
def _today_str() -> str:
    return date.today().strftime("%Y-%m-%d")


def _parse_day(value: str | None, fallback: str | None = None) -> str:
    if value:
        try:
            return date.fromisoformat(value.strip()).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return fallback or _today_str()


def _hourly_map(conn, day: str) -> list[dict]:
    rows = conn.execute(
        "SELECT hour, COUNT(*) AS c, COALESCE(SUM(seen_count), 0) AS s"
        " FROM records WHERE kind = 'click' AND day = ? GROUP BY hour",
        (day,),
    ).fetchall()
    data = {int(r["hour"]): (int(r["c"]), int(r["s"])) for r in rows if r["hour"] is not None}
    return [
        {"hour": h, "count": data.get(h, (0, 0))[0], "submissions": data.get(h, (0, 0))[1]}
        for h in range(24)
    ]


def _day_total(conn, day: str) -> tuple[int, int]:
    row = conn.execute(
        "SELECT COUNT(*) AS c, COALESCE(SUM(seen_count), 0) AS s"
        " FROM records WHERE kind = 'click' AND day = ?",
        (day,),
    ).fetchone()
    return int(row["c"]), int(row["s"])


def stats_today(conn, day: str) -> dict:
    hourly = _hourly_map(conn, day)
    total = sum(h["count"] for h in hourly)
    submissions = sum(h["submissions"] for h in hourly)
    notes = conn.execute(
        "SELECT COUNT(*) FROM records WHERE kind = 'note' AND day = ?", (day,)
    ).fetchone()[0]
    y_day = (date.fromisoformat(day) - timedelta(days=1)).strftime("%Y-%m-%d")
    yesterday_total, _ = _day_total(conn, y_day)
    peak = max(hourly, key=lambda h: h["count"]) if total else {"hour": None, "count": 0}
    active_hours = sum(1 for h in hourly if h["count"] > 0)
    last = conn.execute(
        "SELECT occurred_at, last_seen_at FROM records WHERE kind = 'click' AND day = ?"
        " ORDER BY COALESCE(occurred_at, last_seen_at) DESC LIMIT 1",
        (day,),
    ).fetchone()
    return {
        "day": day,
        "hourly": hourly,
        "total": total,
        "submissions": submissions,
        "notes": int(notes),
        "active_hours": active_hours,
        "avg_per_active_hour": round(total / active_hours, 1) if active_hours else 0,
        "peak_hour": peak["hour"],
        "peak_hour_count": peak["count"],
        "yesterday_day": y_day,
        "yesterday_total": yesterday_total,
        "delta_vs_yesterday": total - yesterday_total,
        "last_record_at": last["occurred_at"] if last else None,
        "last_ingest_at": last["last_seen_at"] if last else None,
    }


def stats_week(conn, day: str) -> dict:
    d = date.fromisoformat(day)
    monday = d - timedelta(days=d.weekday())
    sunday = monday + timedelta(days=6)
    prev_monday = monday - timedelta(days=7)
    prev_sunday = monday - timedelta(days=1)

    rows = conn.execute(
        "SELECT day, COUNT(*) AS c, COALESCE(SUM(seen_count), 0) AS s"
        " FROM records WHERE kind = 'click' AND day BETWEEN ? AND ? GROUP BY day",
        (monday.isoformat(), sunday.isoformat()),
    ).fetchall()
    by_day = {r["day"]: (int(r["c"]), int(r["s"])) for r in rows}
    today = _today_str()

    days = []
    for i in range(7):
        cur = monday + timedelta(days=i)
        key = cur.isoformat()
        count, subs = by_day.get(key, (0, 0))
        days.append(
            {
                "day": key,
                "label": WEEKDAY_CN[i],
                "short": key[5:],
                "count": count,
                "submissions": subs,
                "is_today": key == today,
                "is_future": key > today,
            }
        )

    prev_row = conn.execute(
        "SELECT COUNT(*) AS c FROM records WHERE kind = 'click' AND day BETWEEN ? AND ?",
        (prev_monday.isoformat(), prev_sunday.isoformat()),
    ).fetchone()
    prev_total = int(prev_row["c"])
    total = sum(x["count"] for x in days)
    active_days = sum(1 for x in days if x["count"] > 0)
    best = max(days, key=lambda x: x["count"]) if total else None

    hour_rows = conn.execute(
        "SELECT hour, COUNT(*) AS c FROM records WHERE kind = 'click'"
        " AND day BETWEEN ? AND ? GROUP BY hour",
        (monday.isoformat(), sunday.isoformat()),
    ).fetchall()
    counts = {int(r["hour"]): int(r["c"]) for r in hour_rows if r["hour"] is not None}
    hourly = [{"hour": h, "count": counts.get(h, 0)} for h in range(24)]

    return {
        "day": day,
        "week_start": monday.isoformat(),
        "week_end": sunday.isoformat(),
        "days": days,
        "hourly": hourly,
        "total": total,
        "prev_total": prev_total,
        "delta_vs_prev": total - prev_total,
        "daily_avg": round(total / 7, 1),
        "active_days": active_days,
        "best_day": best,
        "peak_hour": max(hourly, key=lambda h: h["count"])["hour"] if total else None,
    }


def heatmap(conn, weeks: int = 8) -> dict:
    weeks = max(1, min(weeks, 26))
    today = date.today()
    monday = today - timedelta(days=today.weekday()) - timedelta(weeks=weeks - 1)
    start = monday.isoformat()
    end = (monday + timedelta(days=weeks * 7 - 1)).isoformat()

    rows = conn.execute(
        "SELECT day, hour, COUNT(*) AS c FROM records WHERE kind = 'click'"
        " AND day BETWEEN ? AND ? GROUP BY day, hour",
        (start, end),
    ).fetchall()

    grid = [[0] * 24 for _ in range(7)]
    total = 0
    for r in rows:
        if r["hour"] is None:
            continue
        wd = (date.fromisoformat(r["day"]).weekday()) % 7
        grid[wd][int(r["hour"])] += int(r["c"])
        total += int(r["c"])

    weekday_totals = [sum(row) for row in grid]
    hour_totals = [sum(grid[wd][h] for wd in range(7)) for h in range(24)]
    return {
        "weeks": weeks,
        "start_day": start,
        "end_day": end,
        "grid": grid,
        "total": total,
        "max": max((max(row) for row in grid), default=0),
        "weekday_totals": weekday_totals,
        "hour_totals": hour_totals,
        "weekday_labels": WEEKDAY_CN,
    }


def trend(conn, days: int = 30) -> dict:
    days = max(1, min(days, 366))
    end = date.today()
    start = end - timedelta(days=days - 1)
    rows = conn.execute(
        "SELECT day, COUNT(*) AS c, COALESCE(SUM(seen_count), 0) AS s FROM records"
        " WHERE kind = 'click' AND day BETWEEN ? AND ? GROUP BY day",
        (start.isoformat(), end.isoformat()),
    ).fetchall()
    by_day = {r["day"]: (int(r["c"]), int(r["s"])) for r in rows}
    points = []
    for i in range(days):
        cur = start + timedelta(days=i)
        key = cur.isoformat()
        count, subs = by_day.get(key, (0, 0))
        points.append({"day": key, "count": count, "submissions": subs})
    return {"days": days, "start_day": start.isoformat(), "end_day": end.isoformat(), "points": points}


def calendar_month(conn, month: str) -> dict:
    try:
        first = datetime.strptime((month or "").strip() or date.today().strftime("%Y-%m"), "%Y-%m").date().replace(day=1)
    except ValueError:
        first = date.today().replace(day=1)
    next_first = first.replace(year=first.year + 1, month=1) if first.month == 12 else first.replace(month=first.month + 1)
    last = next_first - timedelta(days=1)

    rows = conn.execute(
        "SELECT day, COUNT(*) AS c, COALESCE(SUM(seen_count), 0) AS s FROM records"
        " WHERE kind = 'click' AND day BETWEEN ? AND ? GROUP BY day",
        (first.isoformat(), last.isoformat()),
    ).fetchall()
    by_day = {r["day"]: (int(r["c"]), int(r["s"])) for r in rows}

    today = _today_str()
    days = []
    for offset in range(last.day):
        cur = first + timedelta(days=offset)
        key = cur.isoformat()
        count, submissions = by_day.get(key, (0, 0))
        days.append(
            {
                "day": key,
                "dom": cur.day,
                "weekday": cur.weekday(),
                "count": count,
                "submissions": submissions,
                "is_today": key == today,
            }
        )

    return {
        "month": first.strftime("%Y-%m"),
        "first_weekday": first.weekday(),
        "days": days,
        "total": sum(d["count"] for d in days),
        "max": max((d["count"] for d in days), default=0),
        "active_days": sum(1 for d in days if d["count"]),
        "prev_month": (first - timedelta(days=1)).strftime("%Y-%m"),
        "next_month": next_first.strftime("%Y-%m"),
        "today": today,
    }


def health_payload() -> tuple[dict, int]:
    data = {
        "ok": True,
        "status": "ok",
        "service": "easycon",
        "version": "1.2",
        "time": datetime.now().astimezone().isoformat(timespec="seconds"),
        "db": str(DB_PATH.name),
    }
    try:
        conn = connect()
        try:
            data["records"] = int(conn.execute("SELECT COUNT(*) FROM records").fetchone()[0])
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return {"ok": False, "status": "degraded", "service": "easycon", "error": str(exc)}, 503
    return data, 200


def summary(conn) -> dict:
    total_row = conn.execute(
        "SELECT COUNT(*) AS c, COALESCE(SUM(seen_count), 0) AS s,"
        " MIN(day) AS first_day, MAX(day) AS last_day FROM records WHERE kind = 'click'"
    ).fetchone()
    note_total = conn.execute("SELECT COUNT(*) FROM records WHERE kind = 'note'").fetchone()[0]
    today = _today_str()
    today_count, _ = _day_total(conn, today)

    day_rows = conn.execute(
        "SELECT day, COUNT(*) AS c FROM records WHERE kind = 'click' AND day IS NOT NULL"
        " GROUP BY day ORDER BY day"
    ).fetchall()
    counts = {r["day"]: int(r["c"]) for r in day_rows}

    # 连续天数（以最近一次有记录的那天为终点，若今天没记录则从昨天起算）
    streak = 0
    longest = 0
    if counts:
        all_days = sorted(counts)
        run = 0
        prev = None
        for d in all_days:
            cur = date.fromisoformat(d)
            run = run + 1 if prev and (cur - prev).days == 1 else 1
            longest = max(longest, run)
            prev = cur
        cursor = date.today() if counts.get(today) else date.today() - timedelta(days=1)
        while cursor.isoformat() in counts:
            streak += 1
            cursor -= timedelta(days=1)

    hour_rows = conn.execute(
        "SELECT hour, COUNT(*) AS c FROM records WHERE kind = 'click' AND hour IS NOT NULL"
        " GROUP BY hour"
    ).fetchall()
    hour_counts = {int(r["hour"]): int(r["c"]) for r in hour_rows}
    peak_hour = max(hour_counts, key=hour_counts.get) if hour_counts else None

    weekday_avg = []
    for wd in range(7):
        days = [d for d in counts if date.fromisoformat(d).weekday() == wd]
        total = sum(counts[d] for d in days)
        weekday_avg.append(
            {
                "label": WEEKDAY_CN[wd],
                "days": len(days),
                "total": total,
                "avg": round(total / len(days), 1) if days else 0,
            }
        )

    best_row = conn.execute(
        "SELECT day, COUNT(*) AS c FROM records WHERE kind = 'click' AND day IS NOT NULL"
        " GROUP BY day ORDER BY c DESC LIMIT 1"
    ).fetchone()

    return {
        "today": today,
        "today_total": today_count,
        "total_clicks": int(total_row["c"]),
        "total_submissions": int(total_row["s"]),
        "total_notes": int(note_total),
        "first_day": total_row["first_day"],
        "last_day": total_row["last_day"],
        "active_days": len(counts),
        "streak": streak,
        "longest_streak": longest,
        "peak_hour": peak_hour,
        "peak_hour_count": hour_counts.get(peak_hour, 0) if peak_hour is not None else 0,
        "best_day": {"day": best_row["day"], "count": int(best_row["c"])} if best_row else None,
        "weekday_avg": weekday_avg,
        "duplicate_saved": max(int(total_row["s"]) - int(total_row["c"]), 0),
    }


def list_records(conn, offset: int, limit: int, kind: str, q: str, day: str) -> dict:
    where = []
    params: list = []
    if kind in ("click", "note"):
        where.append("kind = ?")
        params.append(kind)
    if q:
        where.append("raw LIKE ?")
        params.append(f"%{q}%")
    if day:
        where.append("day = ?")
        params.append(day)
    clause = (" WHERE " + " AND ".join(where)) if where else ""

    total = conn.execute("SELECT COUNT(*) FROM records" + clause, params).fetchone()[0]
    rows = conn.execute(
        "SELECT id, raw, kind, occurred_at, day, hour, seen_count, last_seen_at"
        " FROM records" + clause +
        " ORDER BY COALESCE(occurred_at, last_seen_at) DESC, id DESC LIMIT ? OFFSET ?",
        (*params, limit, offset),
    ).fetchall()
    return {
        "total": int(total),
        "offset": offset,
        "limit": limit,
        "has_more": offset + limit < int(total),
        "items": [dict(r) for r in rows],
    }


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class Handler(BaseHTTPRequestHandler):
    server_version = "EasyCon/1.2"
    protocol_version = "HTTP/1.1"

    # ---- 工具 ---------------------------------------------------------- #
    def _send(self, status: int, body: bytes, content_type: str, extra: dict | None = None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, data, status: int = 200):
        body = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _error(self, status: int, message: str):
        self._json({"ok": False, "error": message}, status)

    def _query(self) -> dict:
        return {k: v[-1] for k, v in parse_qs(urlparse(self.path).query).items()}

    def _body(self) -> bytes:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length > MAX_BODY:
            raise ApiError(413, "请求体过大（上限 8MB）")
        return self.rfile.read(length) if length > 0 else b""

    def _int(self, qs: dict, key: str, default: int, low: int, high: int) -> int:
        try:
            value = int(qs.get(key, default))
        except (TypeError, ValueError):
            value = default
        return max(low, min(value, high))

    # ---- 路由 ---------------------------------------------------------- #
    def do_OPTIONS(self):  # noqa: N802
        self._send(204, b"", "text/plain")

    def do_HEAD(self):  # noqa: N802
        self.do_GET()

    def do_GET(self):  # noqa: N802
        path = urlparse(self.path).path
        try:
            if path in ("/health", "/healthz", "/api/health"):
                payload, status = health_payload()
                return self._json(payload, status)

            if path.startswith("/api/") or path in ("/summary", "/stats/today"):
                return self._api_get(path)

            return self._static(path)
        except ApiError as exc:
            return self._error(exc.status, exc.message)
        except Exception:  # pragma: no cover - 兜底
            traceback.print_exc()
            return self._error(500, "服务内部错误")

    def do_POST(self):  # noqa: N802
        path = urlparse(self.path).path
        try:
            if path in ("/updatedata", "/api/updatedata", "/updateData", "/api/updateData"):
                return self._updatedata()
            raise ApiError(404, "接口不存在")
        except ApiError as exc:
            return self._error(exc.status, exc.message)
        except Exception:  # pragma: no cover - 兜底
            traceback.print_exc()
            return self._error(500, "服务内部错误")

    # ---- 具体实现 ------------------------------------------------------ #
    def _api_get(self, path: str):
        qs = self._query()
        conn = connect()
        try:
            if path == "/api/summary":
                return self._json({"ok": True, **summary(conn)})
            if path == "/api/stats/today":
                return self._json({"ok": True, **stats_today(conn, _parse_day(qs.get("day")))})
            if path == "/api/stats/week":
                return self._json({"ok": True, **stats_week(conn, _parse_day(qs.get("day")))})
            if path == "/api/records":
                return self._json(
                    {
                        "ok": True,
                        **list_records(
                            conn,
                            offset=self._int(qs, "offset", 0, 0, 10_000_000),
                            limit=self._int(qs, "limit", 50, 1, 200),
                            kind=qs.get("kind", ""),
                            q=qs.get("q", "").strip(),
                            day=_parse_day(qs.get("day")) if qs.get("day") else "",
                        ),
                    }
                )
            if path == "/api/heatmap":
                return self._json({"ok": True, **heatmap(conn, self._int(qs, "weeks", 8, 1, 26))})
            if path == "/api/trend":
                return self._json({"ok": True, **trend(conn, self._int(qs, "days", 30, 1, 366))})
            if path == "/api/calendar":
                return self._json({"ok": True, **calendar_month(conn, qs.get("month", ""))})
            if path == "/api/config":
                parsing = CONFIG.get("parsing") or {}
                return self._json(
                    {
                        "ok": True,
                        "example_line": parsing.get("example_line", ""),
                        "pattern_count": len(TIME_PATTERNS),
                        "hour_only_uses_today": bool(parsing.get("hour_only_uses_today", True)),
                    }
                )
            if path == "/api/export.csv":
                return self._export_csv(conn, qs)
            raise ApiError(404, "接口不存在")
        finally:
            conn.close()

    def _export_csv(self, conn, qs: dict):
        start = _parse_day(qs.get("from"), "0000-01-01") if qs.get("from") else "0000-01-01"
        end = _parse_day(qs.get("to"), "9999-12-31") if qs.get("to") else "9999-12-31"
        rows = conn.execute(
            "SELECT occurred_at, day, hour, kind, seen_count, raw FROM records"
            " WHERE day BETWEEN ? AND ? ORDER BY COALESCE(occurred_at, last_seen_at) DESC, id DESC",
            (start, end),
        ).fetchall()
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["时间", "日期", "小时", "类型", "重复次数", "原始内容"])
        for r in rows:
            writer.writerow(
                [r["occurred_at"] or "", r["day"] or "", r["hour"] if r["hour"] is not None else "",
                 r["kind"], r["seen_count"], r["raw"]]
            )
        body = ("\ufeff" + buf.getvalue()).encode("utf-8")
        self._send(
            200,
            body,
            "text/csv; charset=utf-8",
            {"Content-Disposition": 'attachment; filename="easycon-records.csv"'},
        )

    def _updatedata(self):
        raw = self._body()
        ctype = (self.headers.get("Content-Type") or "").lower()
        text = ""

        if "application/json" in ctype:
            try:
                payload = json.loads(raw.decode("utf-8") or "{}")
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise ApiError(400, "JSON 解析失败")
            if isinstance(payload, dict):
                for key in ("text", "content", "data", "lines"):
                    if isinstance(payload.get(key), str):
                        text = payload[key]
                        break
                if not text and isinstance(payload.get("lines"), list):
                    text = "\n".join(str(x) for x in payload["lines"])
            elif isinstance(payload, list):
                text = "\n".join(str(x) for x in payload)
            else:
                text = str(payload)
        elif "application/x-www-form-urlencoded" in ctype:
            form = parse_qs(raw.decode("utf-8", errors="replace"))
            text = (form.get("text") or form.get("content") or form.get("data") or [""])[0]
        else:
            text = raw.decode("utf-8", errors="replace")

        text = text.replace("\r\n", "\n").replace("\r", "\n")
        if not text.strip():
            raise ApiError(400, "请求体为空")

        source = "api"
        result = ingest_text(text, source)
        if result.get("mode") == "incremental":
            message = f"增量同步：新增 {result['saved']} 条"
            if result["duplicated"]:
                message += f"，本次重复 {result['duplicated']} 条"
        else:
            message = f"新增 {result['saved']} 条，重复 {result['duplicated']} 条"
        result.update({"ok": True, "message": message})
        self._json(result)

    def _static(self, path: str):
        if path in ("/", "/index.html"):
            target = STATIC_DIR / "index.html"
        else:
            target = (STATIC_DIR / path.lstrip("/")).resolve()
            if STATIC_DIR.resolve() not in target.parents and target != STATIC_DIR.resolve():
                raise ApiError(403, "禁止访问")
        if not target.is_file():
            raise ApiError(404, "资源不存在")
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        cache = "no-cache" if target.suffix in (".html", ".js", ".css") else "public, max-age=3600"
        self._send(200, target.read_bytes(), ctype, {"Cache-Control": cache})

    def log_message(self, fmt: str, *args):  # 精简日志
        sys.stderr.write("[%s] %s\n" % (datetime.now().strftime("%H:%M:%S"), fmt % args))


def lan_addresses() -> list[str]:
    """列出本机可用的局域网 IPv4 地址，优先 192.168 / 10.x / 172.16-31。"""
    import socket

    found: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addr = info[4][0]
            if not addr.startswith("127."):
                found.add(addr)
    except OSError:
        pass

    def rank(addr: str) -> int:
        if addr.startswith("192.168."):
            return 0
        if addr.startswith("10."):
            return 1
        if addr.startswith("172.") and 16 <= int(addr.split(".")[1] or 0) <= 31:
            return 2
        if addr.startswith("169.254."):
            return 9
        return 3

    return sorted(found, key=rank)


def main() -> None:
    init_db()
    try:
        server = ThreadingHTTPServer((HOST, PORT), Handler)
    except OSError as exc:
        text = str(exc)
        if "in use" in text.lower() or "10048" in text or "address already in use" in text.lower():
            print(f"[启动失败] 端口 {PORT} 已被占用，EasyCon 没有启动。")
            print(f"  查看占用：netstat -ano | findstr :{PORT}")
            print(f"  换一个端口：python server.py {PORT + 1}")
            print("  （浏览器里看到的 503 也可能来自占用该端口的其他程序）")
            raise SystemExit(1) from exc
        raise
    server.daemon_threads = True
    print("EasyCon 已启动")
    print(f"  监听地址 : {HOST}:{PORT}" + ("（仅本机可访问）" if HOST in ("127.0.0.1", "localhost") else "（局域网可访问）"))
    print(f"  本机访问 : http://127.0.0.1:{PORT}")
    lan = lan_addresses()
    if HOST in ("127.0.0.1", "localhost"):
        print("  局域网   : 未开放（当前 EASYCON_HOST=127.0.0.1，改成 0.0.0.0 才能用手机访问）")
    elif lan:
        for addr in lan:
            print(f"  局域网   : http://{addr}:{PORT}")
        print("             ↑ iPhone 与电脑连同一 WiFi 后访问上面地址")
    else:
        print("  局域网   : 未检测到局域网 IP，可在命令行执行 ipconfig 查看")
    print(f"  数据库   : {DB_PATH}")
    print("  接口     : GET /health    POST /updatedata")
    print("  提示     : 首次运行若弹出防火墙提示，请允许「专用网络」")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
