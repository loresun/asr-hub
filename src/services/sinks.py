"""结果回流：写进调用方项目的 SQLite，或回调 webhook。

## 为什么 target 必须预先注册

表名、列名没法用 SQL 参数占位，只能拼进语句。如果允许每次请求现给表名列名，
等于开了个注入口子。所以：**注册是一次性的管理动作**（要过标识符白名单校验 +
实测连接 + 校验表和列真的存在），跑任务时只给 target 名字和主键值，
后者是参数化绑定的。

## 跨进程写别人的库安全吗

安全，前提是对方开了 WAL（podcast-hub / xhs-hub 都开了）。这边同样 WAL +
``busy_timeout``，写的是单行 UPDATE，毫秒级，撞锁会自动等。
只 UPDATE 声明过的那几列，不 DELETE、不改结构、不建库。
"""
from __future__ import annotations

import logging
import os
import re
from typing import Any, Dict, List, Optional

import aiosqlite
import httpx

import config

logger = logging.getLogger(__name__)

_IDENT = re.compile(config.IDENTIFIER_PATTERN)

# 注册时必填 / 选填的标识符字段
_REQUIRED_IDENTS = ("table", "key_column")
_OPTIONAL_IDENTS = ("raw_column", "polished_column", "chars_column",
                    "status_column", "provider_column", "error_column")


class TargetError(ValueError):
    """target 配置有问题（校验期就该发现，不该等到跑任务才炸）。"""


def _check_ident(name: str, value: str) -> str:
    if not _IDENT.match(value or ""):
        raise TargetError(
            f"{name} 只能是字母/数字/下划线且不以数字开头，收到: {value!r}")
    return value


def validate_target(payload: Dict[str, Any]) -> Dict[str, Any]:
    """把注册请求规整成一份可存的 target 配置，校验不过直接抛。"""
    name = (payload.get("name") or "").strip()
    if not _IDENT.match(name):
        raise TargetError(f"target 名字只能是字母/数字/下划线，收到: {name!r}")

    db_path = os.path.expanduser((payload.get("db_path") or "").strip())
    if not db_path:
        raise TargetError("db_path 必填")
    if not os.path.isfile(db_path):
        # 刻意不给建新库：写不进已有项目 = 配错了，早报错比默默建个空库好
        raise TargetError(f"db_path 指向的文件不存在: {db_path}")

    out: Dict[str, Any] = {
        "name": name,
        "description": (payload.get("description") or "").strip() or None,
        "db_path": db_path,
        "status_done": (payload.get("status_done") or "done").strip(),
        "status_failed": (payload.get("status_failed") or "failed").strip(),
        "enabled": 1 if payload.get("enabled", True) else 0,
    }
    for field in _REQUIRED_IDENTS:
        value = (payload.get(field) or "").strip()
        if not value:
            raise TargetError(f"{field} 必填")
        out[field] = _check_ident(field, value)
    for field in _OPTIONAL_IDENTS:
        value = (payload.get(field) or "").strip()
        out[field] = _check_ident(field, value) if value else None

    if not (out["raw_column"] or out["polished_column"]):
        raise TargetError("raw_column 和 polished_column 至少要给一个，否则写回去什么都不写")
    return out


def _writable_columns(target: Dict[str, Any]) -> List[str]:
    return [target[f] for f in _OPTIONAL_IDENTS if target.get(f)]


async def probe_target(target: Dict[str, Any]) -> Dict[str, Any]:
    """连一次目标库，确认表在、列在。注册时跑一遍，管理页也能手动重跑。"""
    db_path = target["db_path"]
    if not os.path.isfile(db_path):
        raise TargetError(f"db_path 指向的文件不存在: {db_path}")
    async with aiosqlite.connect(db_path) as conn:
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA busy_timeout=10000")
        async with conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table','view') "
                "AND name = ?", (target["table"],)) as cur:
            if await cur.fetchone() is None:
                raise TargetError(f"表不存在: {target['table']}")
        # PRAGMA 不吃参数占位，所以表名必须是校验过的标识符 —— validate_target 保证了
        async with conn.execute(f'PRAGMA table_info("{target["table"]}")') as cur:
            existing = {row["name"] for row in await cur.fetchall()}

        wanted = [target["key_column"], *_writable_columns(target)]
        missing = [c for c in wanted if c not in existing]
        if missing:
            raise TargetError(
                f"表 {target['table']} 里没有这些列: {', '.join(missing)}")

        async with conn.execute(
                f'SELECT COUNT(*) AS n FROM "{target["table"]}"') as cur:
            row = await cur.fetchone()
            rows = int(row["n"]) if row else 0

    return {"ok": True, "table": target["table"], "rows": rows,
            "writable_columns": _writable_columns(target)}


async def _apply(target: Dict[str, Any], key: Any, assignments: Dict[str, Any]) -> int:
    """对目标表的一行做 UPDATE。列名来自已校验的配置，值全部参数化绑定。"""
    if not assignments:
        return 0
    sets = ", ".join(f'"{col}" = ?' for col in assignments)
    sql = (f'UPDATE "{target["table"]}" SET {sets} '
           f'WHERE "{target["key_column"]}" = ?')
    async with aiosqlite.connect(target["db_path"]) as conn:
        await conn.execute("PRAGMA busy_timeout=10000")
        cur = await conn.execute(sql, (*assignments.values(), key))
        await conn.commit()
        return cur.rowcount


async def write_success(target: Dict[str, Any], key: Any, *, raw_text: str,
                        polished_text: str, provider: Optional[str] = None) -> int:
    """把转写结果写进调用方那一行。返回受影响行数（0 = 主键没匹配上）。"""
    assignments: Dict[str, Any] = {}
    if target.get("raw_column"):
        assignments[target["raw_column"]] = raw_text
    if target.get("polished_column"):
        assignments[target["polished_column"]] = polished_text
    if target.get("chars_column"):
        assignments[target["chars_column"]] = len(polished_text or raw_text or "")
    if target.get("status_column"):
        assignments[target["status_column"]] = target.get("status_done") or "done"
    if target.get("provider_column") and provider:
        assignments[target["provider_column"]] = provider
    if target.get("error_column"):
        assignments[target["error_column"]] = None      # 上次的错误清掉
    return await _apply(target, key, assignments)


async def write_failure(target: Dict[str, Any], key: Any, error: str) -> int:
    """任务失败也回一笔，免得调用方那行永远悬在"处理中"。"""
    assignments: Dict[str, Any] = {}
    if target.get("status_column"):
        assignments[target["status_column"]] = target.get("status_failed") or "failed"
    if target.get("error_column"):
        assignments[target["error_column"]] = (error or "")[:500]
    return await _apply(target, key, assignments)


async def deliver_webhook(url: str, payload: Dict[str, Any]) -> int:
    """POST 一份结果给调用方。返回 HTTP 状态码；不可达返回 0。"""
    try:
        async with httpx.AsyncClient(timeout=config.CALLBACK_TIMEOUT,
                                     trust_env=False) as client:
            resp = await client.post(url, json=payload,
                                     headers={"X-Caller": "asr-hub"})
        return resp.status_code
    except Exception as exc:  # noqa: BLE001 — 回调失败不该影响任务本身的成败
        logger.warning("webhook 回调失败 %s: %r", url, exc)
        return 0
