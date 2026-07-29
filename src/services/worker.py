"""后台排空 worker：两条独立泳道 + 各自单飞锁 + 卡死自愈。

  下载/转写泳道：并发 ASR_HUB_ASR_CONCURRENCY（默认 2），机器瓶颈，压着跑。
  润色泳道      ：并发 ASR_HUB_POLISH_CONCURRENCY（默认 6），纯网络等待，可以放开。

单飞锁是模块级单例，只在单进程单事件循环内有效 —— 本服务就是单进程跑，够用。
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, Optional, Set

import config
import db
from services.pipeline import process_job

logger = logging.getLogger(__name__)

_asr_running = False
_asr_lock = asyncio.Lock()
_polish_running = False
_polish_lock = asyncio.Lock()
_tasks: Set[asyncio.Task] = set()


def is_busy() -> Dict[str, bool]:
    return {"asr_draining": _asr_running, "polish_draining": _polish_running}


async def reap_once() -> Dict[str, int]:
    """把卡在中间态超时的任务打回 queued（多为进程重启留下的孤儿）。"""
    reclaimed = await db.reclaim_stale(config.STUCK_MINUTES)
    if reclaimed:
        logger.warning("[reaper] 重置 %d 个卡死(>%dmin)的任务 → queued",
                       reclaimed, config.STUCK_MINUTES)
    return {"reclaimed": reclaimed}


async def drain_asr(*, concurrency: Optional[int] = None, limit: int = 200) -> int:
    try:
        await reap_once()
    except Exception:  # noqa: BLE001 — 自愈失败不该拦住 drain
        logger.warning("drain 前 reaper 失败（忽略）", exc_info=True)

    # 只拉真欠下载+转写的；已有 raw 的只欠润色，交给润色泳道，
    # 否则慢润色会占满这里的槽，把真欠转写的任务饿死
    pending = await db.claim_batch("queued", limit, exclude_with_raw=True)
    if not pending:
        return 0

    sem = asyncio.Semaphore(max(1, concurrency or config.ASR_CONCURRENCY))
    processed = 0

    async def _one(job_id: int) -> None:
        nonlocal processed
        async with sem:
            try:
                await process_job(job_id)
                processed += 1
            except Exception as exc:  # noqa: BLE001
                logger.warning("process_job 失败 id=%s: %r", job_id, exc)

    await asyncio.gather(*[_one(int(r["id"])) for r in pending], return_exceptions=True)
    logger.info("转写泳道排空完成，处理 %d 条", processed)
    if processed:
        trigger_polish()      # 这批刚落 raw 的直接接上润色，不用等下一次触发
    return processed


async def drain_polish(*, concurrency: Optional[int] = None, limit: int = 500) -> int:
    pending = await db.claim_batch("polish_pending", limit)
    if not pending:
        return 0

    sem = asyncio.Semaphore(max(1, concurrency or config.POLISH_CONCURRENCY))
    processed = 0

    async def _one(job_id: int) -> None:
        nonlocal processed
        async with sem:
            try:
                await process_job(job_id)
                processed += 1
            except Exception as exc:  # noqa: BLE001
                logger.warning("润色续跑失败 id=%s: %r", job_id, exc)

    await asyncio.gather(*[_one(int(r["id"])) for r in pending], return_exceptions=True)
    logger.info("润色泳道排空完成，处理 %d 条", processed)
    return processed


def _spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def trigger_asr(*, concurrency: Optional[int] = None) -> None:
    """fire-and-forget 触发一次转写排空；已有在跑就跳过（单飞）。"""
    async def _runner() -> None:
        global _asr_running
        async with _asr_lock:
            if _asr_running:
                return
            _asr_running = True
        try:
            await drain_asr(concurrency=concurrency)
        finally:
            _asr_running = False

    _spawn(_runner())


def trigger_polish(*, concurrency: Optional[int] = None) -> None:
    async def _runner() -> None:
        global _polish_running
        async with _polish_lock:
            if _polish_running:
                return
            _polish_running = True
        try:
            await drain_polish(concurrency=concurrency)
        finally:
            _polish_running = False

    _spawn(_runner())


async def periodic_drain(interval_sec: Optional[int] = None) -> None:
    """常驻兜底：定期捡起漏网的 queued / polish_pending。

    正常路径是提交任务时就触发，这条只兜"进程重启时队列里还有活"和"触发丢了"。
    """
    interval = interval_sec or config.DRAIN_INTERVAL_SEC
    while True:
        try:
            await asyncio.sleep(interval)
            counts = await db.status_counts()
            if counts.get("queued"):
                trigger_asr()
            if counts.get("polish_pending"):
                trigger_polish()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("兜底扫描异常: %r", exc)


async def status() -> Dict[str, Any]:
    counts = await db.status_counts()
    return {
        "counts": counts,
        "queue_depth": counts.get("queued", 0) + counts.get("polish_pending", 0),
        "in_flight": sum(counts.get(s, 0) for s in config.TRANSIENT_STATUSES),
        "workers": is_busy(),
    }
