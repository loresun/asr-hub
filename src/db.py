"""数据层：SQLite（aiosqlite）+ 建表 + 仓储方法。

两张表：
  asr_jobs     任务队列 + 转写产出
  asr_targets  回写目标（"哪个库的哪张表、哪几列装什么"）

零配置：库文件启动时自建。整个目录拷给别人就能跑。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any, Dict, List, Optional, Sequence

import aiosqlite

import config

logger = logging.getLogger(__name__)

_conn: Optional[aiosqlite.Connection] = None
_write_lock = asyncio.Lock()

# 列表口不拉大字段（raw_text / polished_text），看板要的是字数
_JOB_LIST_COLUMNS = """
    id, external_id, title, source_kind, source_ref, language, platform,
    status, provider, error, attempts, polish, polish_context,
    duration_sec, bytes, raw_chars, polished_chars,
    sink_kind, target_name, target_key, callback_url, callback_status,
    priority, created_at, updated_at, started_at, finished_at
"""


# ==================== 连接 ====================

async def init_pool() -> aiosqlite.Connection:
    global _conn
    if _conn is None:
        config.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        _conn = await aiosqlite.connect(str(config.DB_PATH))
        _conn.row_factory = aiosqlite.Row
        await _conn.execute("PRAGMA journal_mode=WAL")
        await _conn.execute("PRAGMA synchronous=NORMAL")
        await _conn.execute("PRAGMA busy_timeout=10000")
        await _conn.commit()
        logger.info("SQLite 就绪 %s", config.DB_PATH)
    return _conn


async def close_pool() -> None:
    global _conn
    if _conn is not None:
        await _conn.close()
        _conn = None


def _require_conn() -> aiosqlite.Connection:
    if _conn is None:
        raise RuntimeError("数据库未初始化，先 await init_pool()")
    return _conn


async def fetch_all(sql: str, args: Sequence[Any] = ()) -> List[Dict[str, Any]]:
    async with _require_conn().execute(sql, tuple(args)) as cur:
        return [dict(r) for r in await cur.fetchall()]


async def fetch_one(sql: str, args: Sequence[Any] = ()) -> Optional[Dict[str, Any]]:
    async with _require_conn().execute(sql, tuple(args)) as cur:
        row = await cur.fetchone()
        return dict(row) if row is not None else None


async def execute(sql: str, args: Sequence[Any] = ()) -> int:
    conn = _require_conn()
    async with _write_lock:
        cur = await conn.execute(sql, tuple(args))
        await conn.commit()
        return cur.rowcount


async def ping() -> bool:
    try:
        await fetch_one("SELECT 1 AS ok")
        return True
    except Exception:  # noqa: BLE001
        logger.warning("SQLite ping 失败", exc_info=True)
        return False


# ==================== 建表 ====================

CREATE_JOBS_SQL = """
CREATE TABLE IF NOT EXISTS asr_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    external_id TEXT,
    title TEXT,
    source_kind TEXT NOT NULL DEFAULT 'url',
    source_ref TEXT NOT NULL,
    local_path TEXT,
    language TEXT NOT NULL DEFAULT 'zh',
    platform TEXT,
    status TEXT NOT NULL DEFAULT 'queued',
    provider TEXT,
    error TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    polish INTEGER NOT NULL DEFAULT 1,
    polish_context TEXT,
    duration_sec REAL NOT NULL DEFAULT 0,
    bytes INTEGER NOT NULL DEFAULT 0,
    raw_text TEXT,
    polished_text TEXT,
    raw_chars INTEGER NOT NULL DEFAULT 0,
    polished_chars INTEGER NOT NULL DEFAULT 0,
    sink_kind TEXT NOT NULL DEFAULT 'none',
    target_name TEXT,
    target_key TEXT,
    sink_error TEXT,
    callback_url TEXT,
    callback_status INTEGER,
    priority INTEGER NOT NULL DEFAULT 0,
    extra_data TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    started_at TEXT,
    finished_at TEXT
)
"""

# 幂等键：同一个 external_id 只允许有一个"活着"的任务（done/failed 之后可以再提）
CREATE_JOBS_EXTERNAL_IDX = """
CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_external_active
ON asr_jobs(external_id)
WHERE external_id IS NOT NULL AND status NOT IN ('done', 'failed', 'cancelled', 'skipped')
"""

CREATE_TARGETS_SQL = """
CREATE TABLE IF NOT EXISTS asr_targets (
    name TEXT PRIMARY KEY,
    description TEXT,
    db_path TEXT NOT NULL,
    "table" TEXT NOT NULL,
    key_column TEXT NOT NULL DEFAULT 'id',
    raw_column TEXT,
    polished_column TEXT,
    chars_column TEXT,
    status_column TEXT,
    status_done TEXT DEFAULT 'done',
    status_failed TEXT DEFAULT 'failed',
    provider_column TEXT,
    error_column TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    last_write_at TEXT,
    last_error TEXT,
    write_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
)
"""

_TOUCH_TRIGGER = """
CREATE TRIGGER IF NOT EXISTS trg_asr_jobs_touch
AFTER UPDATE ON asr_jobs
FOR EACH ROW
WHEN NEW.updated_at = OLD.updated_at
BEGIN
    UPDATE asr_jobs SET updated_at = datetime('now', 'localtime') WHERE id = NEW.id;
END
"""

_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_jobs_status ON asr_jobs(status)",
    "CREATE INDEX IF NOT EXISTS idx_jobs_created ON asr_jobs(created_at)",
    "CREATE INDEX IF NOT EXISTS idx_jobs_target ON asr_jobs(target_name)",
    "CREATE INDEX IF NOT EXISTS idx_jobs_pick ON asr_jobs(status, priority DESC, id)",
)


async def init_db() -> None:
    conn = _require_conn()
    async with _write_lock:
        await conn.execute(CREATE_JOBS_SQL)
        await conn.execute(CREATE_TARGETS_SQL)
        await conn.execute(CREATE_JOBS_EXTERNAL_IDX)
        await conn.execute(_TOUCH_TRIGGER)
        for sql in _INDEXES:
            await conn.execute(sql)
        await conn.commit()
    logger.info("表结构就绪：asr_jobs / asr_targets")


def _dump_json(value: Any) -> Optional[str]:
    if value is None or isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return None


def load_json(value: Any, fallback: Any = None) -> Any:
    if value in (None, ""):
        return {} if fallback is None else fallback
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return {} if fallback is None else fallback


# ==================== 任务 ====================

_JOB_INSERT_FIELDS = (
    "external_id", "title", "source_kind", "source_ref", "local_path", "language",
    "platform", "polish", "polish_context", "duration_sec", "sink_kind",
    "target_name", "target_key", "callback_url", "priority",
)


async def create_job(**fields: Any) -> int:
    extra = _dump_json(fields.pop("extra_data", None))
    payload = {k: v for k, v in fields.items() if k in _JOB_INSERT_FIELDS}
    cols = [*payload.keys(), "extra_data"]
    vals = [*payload.values(), extra]
    conn = _require_conn()
    async with _write_lock:
        cur = await conn.execute(
            f"INSERT INTO asr_jobs ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' for _ in cols)})", vals)
        await conn.commit()
    return int(cur.lastrowid)


async def get_job(job_id: int) -> Optional[Dict[str, Any]]:
    return await fetch_one("SELECT * FROM asr_jobs WHERE id = ?", (job_id,))


async def find_active_by_external_id(external_id: str) -> Optional[Dict[str, Any]]:
    """幂等：同一个 external_id 已经有活任务就复用它，不重复跑。"""
    return await fetch_one(
        "SELECT * FROM asr_jobs WHERE external_id = ? "
        "AND status NOT IN ('done', 'failed', 'cancelled', 'skipped') "
        "ORDER BY id DESC LIMIT 1", (external_id,))


def _job_filters(status: Optional[str], target: Optional[str],
                 keyword: Optional[str]) -> tuple[str, List[Any]]:
    where: List[str] = []
    args: List[Any] = []
    if status:
        where.append("status = ?")
        args.append(status)
    if target:
        where.append("target_name = ?")
        args.append(target)
    if keyword:
        where.append("(title LIKE ? OR source_ref LIKE ? OR external_id LIKE ?)")
        args.extend([f"%{keyword}%"] * 3)
    return (f"WHERE {' AND '.join(where)}" if where else ""), args


async def list_jobs(*, status: Optional[str] = None, target: Optional[str] = None,
                    keyword: Optional[str] = None, limit: int = 50,
                    offset: int = 0) -> List[Dict[str, Any]]:
    clause, args = _job_filters(status, target, keyword)
    return await fetch_all(
        f"SELECT {_JOB_LIST_COLUMNS} FROM asr_jobs {clause} "
        f"ORDER BY id DESC LIMIT ? OFFSET ?", (*args, limit, offset))


async def count_jobs(*, status: Optional[str] = None, target: Optional[str] = None,
                     keyword: Optional[str] = None) -> int:
    clause, args = _job_filters(status, target, keyword)
    row = await fetch_one(f"SELECT COUNT(*) AS n FROM asr_jobs {clause}", args)
    return int(row["n"]) if row else 0


async def claim_batch(status: str, limit: int, *,
                      exclude_with_raw: bool = False) -> List[Dict[str, Any]]:
    """取一批待处理任务（高优先级在前，同优先级先进先出）。"""
    clause = "WHERE status = ?"
    args: List[Any] = [status]
    if exclude_with_raw:
        # ASR 泳道只拉真欠转写的；已有 raw 的只欠润色，交给润色泳道
        clause += " AND (raw_text IS NULL OR raw_text = '')"
    return await fetch_all(
        f"SELECT id FROM asr_jobs {clause} ORDER BY priority DESC, id ASC LIMIT ?",
        (*args, limit))


async def update_job(job_id: int, *, bump_attempts: bool = False, **fields: Any) -> None:
    allowed = ("status", "provider", "error", "local_path", "raw_text", "polished_text",
               "raw_chars", "polished_chars", "bytes", "duration_sec", "sink_error",
               "callback_status", "started_at", "finished_at", "title")
    payload = {k: v for k, v in fields.items() if k in allowed}
    sets = [f"{k} = ?" for k in payload]
    args: List[Any] = list(payload.values())
    if bump_attempts:
        sets.append("attempts = attempts + 1")
    if not sets:
        return
    args.append(job_id)
    await execute(f"UPDATE asr_jobs SET {', '.join(sets)} WHERE id = ?", args)


async def save_raw(job_id: int, raw_text: str, provider: str) -> None:
    """转写一出结果就落 raw 并置 polish_pending —— ASR 机位到此为止。"""
    await execute(
        "UPDATE asr_jobs SET raw_text = ?, raw_chars = ?, provider = ?, "
        "status = 'polish_pending', error = NULL WHERE id = ?",
        (raw_text, len(raw_text), provider, job_id))


async def save_result(job_id: int, *, raw_text: str, polished_text: str) -> None:
    await execute(
        "UPDATE asr_jobs SET raw_text = ?, polished_text = ?, raw_chars = ?, "
        "polished_chars = ?, status = 'done', error = NULL, "
        "finished_at = datetime('now','localtime') WHERE id = ?",
        (raw_text, polished_text, len(raw_text), len(polished_text), job_id))


async def status_counts() -> Dict[str, int]:
    rows = await fetch_all("SELECT status, COUNT(*) AS n FROM asr_jobs GROUP BY status")
    return {r["status"]: int(r["n"]) for r in rows}


async def reclaim_stale(minutes: int) -> int:
    placeholders = ", ".join("?" for _ in config.TRANSIENT_STATUSES)
    return await execute(
        f"UPDATE asr_jobs SET status = 'queued' WHERE status IN ({placeholders}) "
        f"AND updated_at < datetime('now', 'localtime', ?)",
        (*config.TRANSIENT_STATUSES, f"-{int(minutes)} minutes"))


async def reset_failed(*, target: Optional[str] = None) -> int:
    clause = "WHERE status = 'failed'"
    args: List[Any] = []
    if target:
        clause += " AND target_name = ?"
        args.append(target)
    return await execute(
        f"UPDATE asr_jobs SET status = 'queued', attempts = 0, error = NULL {clause}", args)


async def overview_stats() -> Dict[str, Any]:
    row = await fetch_one(
        "SELECT COUNT(*) AS total, "
        "COALESCE(SUM(raw_chars), 0) AS raw_chars, "
        "COALESCE(SUM(polished_chars), 0) AS polished_chars, "
        "COALESCE(SUM(bytes), 0) AS bytes FROM asr_jobs")
    return {
        "jobs": int((row or {}).get("total") or 0),
        "raw_chars": int((row or {}).get("raw_chars") or 0),
        "polished_chars": int((row or {}).get("polished_chars") or 0),
        "audio_bytes": int((row or {}).get("bytes") or 0),
        "by_status": await status_counts(),
    }


async def db_stats() -> Dict[str, Any]:
    size = os.path.getsize(config.DB_PATH) if os.path.exists(config.DB_PATH) else 0
    return {"path": str(config.DB_PATH), "size_bytes": size}


# ==================== 回写目标 ====================

TARGET_COLUMNS = (
    "name", "description", "db_path", "table", "key_column", "raw_column",
    "polished_column", "chars_column", "status_column", "status_done",
    "status_failed", "provider_column", "error_column", "enabled",
)


async def upsert_target(**fields: Any) -> None:
    payload = {k: v for k, v in fields.items() if k in TARGET_COLUMNS}
    cols = [f'"{k}"' if k == "table" else k for k in payload]
    updates = ", ".join(f"{c} = excluded.{c}" for c in cols if c != "name")
    await execute(
        f"INSERT INTO asr_targets ({', '.join(cols)}) "
        f"VALUES ({', '.join('?' for _ in cols)}) "
        f"ON CONFLICT(name) DO UPDATE SET {updates}, "
        f"updated_at = datetime('now','localtime')",
        list(payload.values()))


async def get_target(name: str) -> Optional[Dict[str, Any]]:
    return await fetch_one("SELECT * FROM asr_targets WHERE name = ?", (name,))


async def list_targets() -> List[Dict[str, Any]]:
    return await fetch_all("SELECT * FROM asr_targets ORDER BY name")


async def delete_target(name: str) -> int:
    return await execute("DELETE FROM asr_targets WHERE name = ?", (name,))


async def note_target_write(name: str, *, error: Optional[str] = None) -> None:
    if error:
        await execute("UPDATE asr_targets SET last_error = ?, "
                      "updated_at = datetime('now','localtime') WHERE name = ?",
                      (error[:500], name))
    else:
        await execute("UPDATE asr_targets SET write_count = write_count + 1, "
                      "last_write_at = datetime('now','localtime'), last_error = NULL, "
                      "updated_at = datetime('now','localtime') WHERE name = ?", (name,))
