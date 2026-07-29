"""单个任务的处理管线：取音频 → 转写 → 落 raw（释放机位）→ 润色 → 回流。

解耦润色是关键：转写一完成就落 raw + `polish_pending`，立刻把 ASR 机位还回去；
润色由并发更高的独立泳道跑。下载/转写是机器瓶颈，润色是网络等待，混一条泳道
会被几个慢润色把队列堵死。

续跑：已有 raw 的任务再进来直接从润色起，不重下不重转。
"""
from __future__ import annotations

import logging
import os
from typing import Any, Dict, Optional

import config
import db
from services import asr_backend, fetcher, polish_client, sinks

logger = logging.getLogger(__name__)

# 转出 ≥1 个字就算数；完全为空判 skipped（纯音乐 / 无人声）
MIN_TEXT_LEN = 1


async def process_job(job_id: int, *, force: bool = False) -> Dict[str, Any]:
    job = await db.get_job(job_id)
    if not job:
        return {"status": "failed", "reason": "not_found", "id": job_id}
    if job["status"] in ("done", "cancelled") and not force:
        return {"status": "skipped", "reason": f"already_{job['status']}", "id": job_id}

    saved_raw = (job.get("raw_text") or "").strip()
    if saved_raw and not force:
        return await _polish_and_finish(job, saved_raw)

    if not force and int(job.get("attempts") or 0) >= config.MAX_ATTEMPTS:
        await _fail(job, f"已自动重试 {job['attempts']} 次，需人工重试")
        return {"status": "failed", "reason": "max_attempts", "id": job_id}

    audio_path: Optional[str] = None
    try:
        await db.update_job(job_id, status="fetching", bump_attempts=True,
                            started_at=_now(), error=None)
        audio_path = await fetcher.resolve(job)
        size = os.path.getsize(audio_path) if os.path.exists(audio_path) else 0

        await db.update_job(job_id, status="transcribing", local_path=audio_path,
                            bytes=size)
        result = await asr_backend.transcribe(
            audio_path, language=job.get("language"), platform=job.get("platform"),
            duration_sec=float(job.get("duration_sec") or 0))
        raw_text = (result.get("text") or "").strip()

        if len(raw_text) < MIN_TEXT_LEN:
            await db.update_job(job_id, status="skipped",
                                error="转写结果为空（疑似纯音乐 / 无人声）",
                                finished_at=_now())
            fetcher.cleanup(job, audio_path)
            return {"status": "skipped", "reason": "empty_transcript", "id": job_id}

        # 落 raw + polish_pending：ASR 机位到此为止
        await db.save_raw(job_id, raw_text, result.get("provider") or "asr-backend")
        fetcher.cleanup(job, audio_path)
        return {"status": "polish_pending", "id": job_id, "chars": len(raw_text)}

    except Exception as exc:  # noqa: BLE001 — 单条失败不能拖垮队列
        logger.exception("任务处理失败 id=%s", job_id)
        fetcher.cleanup(job, audio_path)
        await _fail(job, str(exc))
        return {"status": "failed", "id": job_id, "error": str(exc)}


async def _polish_and_finish(job: Dict[str, Any], raw_text: str) -> Dict[str, Any]:
    job_id = int(job["id"])
    await db.update_job(job_id, status="polishing")
    try:
        polished = raw_text
        if job.get("polish") and config.POLISH_ENABLED:
            polished = await polish_client.polish(
                raw_text, context=job.get("polish_context") or job.get("title")) or raw_text
        await db.save_result(job_id, raw_text=raw_text, polished_text=polished)
    except Exception as exc:  # noqa: BLE001
        logger.exception("润色/入库失败 id=%s", job_id)
        # 润色阶段挂了不该丢 raw：回 polish_pending 等下一轮，而不是 failed
        await db.update_job(job_id, status="polish_pending", error=str(exc)[:500])
        return {"status": "polish_pending", "id": job_id, "error": str(exc)}

    # 结果已经安全落库，后面的回流失败都只记一笔，不改任务状态
    await deliver(job_id)
    return {"status": "done", "id": job_id, "chars": len(polished)}


async def deliver(job_id: int) -> Dict[str, Any]:
    """把结果送回调用方：写目标库 / 回调 webhook。可单独重放。"""
    job = await db.get_job(job_id)
    if not job:
        return {"ok": False, "error": "not_found"}
    kind = job.get("sink_kind") or "none"
    raw_text = job.get("raw_text") or ""
    polished = job.get("polished_text") or raw_text

    if kind == "sqlite":
        return await _deliver_sqlite(job, raw_text, polished)
    if kind == "webhook":
        return await _deliver_webhook(job, raw_text, polished)
    return {"ok": True, "sink": "none"}


async def _deliver_sqlite(job: Dict[str, Any], raw_text: str,
                          polished: str) -> Dict[str, Any]:
    job_id = int(job["id"])
    name = job.get("target_name")
    target = await db.get_target(name) if name else None
    if not target:
        message = f"回写目标不存在: {name}"
        await db.update_job(job_id, sink_error=message)
        return {"ok": False, "error": message}
    if not target.get("enabled"):
        message = f"回写目标已停用: {name}"
        await db.update_job(job_id, sink_error=message)
        return {"ok": False, "error": message}

    try:
        rows = await sinks.write_success(target, job.get("target_key"),
                                         raw_text=raw_text, polished_text=polished,
                                         provider=job.get("provider"))
    except Exception as exc:  # noqa: BLE001
        message = f"{type(exc).__name__}: {exc}"[:400]
        logger.warning("回写目标库失败 job=%s target=%s: %s", job_id, name, message)
        await db.update_job(job_id, sink_error=message)
        await db.note_target_write(name, error=message)
        return {"ok": False, "error": message}

    if rows == 0:
        # 主键没匹配上：多半是 target_key 给错了，说清楚比静默成功强
        message = (f"回写没有命中任何行（{target['table']}.{target['key_column']} = "
                   f"{job.get('target_key')!r}）")
        await db.update_job(job_id, sink_error=message)
        await db.note_target_write(name, error=message)
        return {"ok": False, "error": message, "rows": 0}

    await db.update_job(job_id, sink_error=None)
    await db.note_target_write(name)
    return {"ok": True, "sink": "sqlite", "target": name, "rows": rows}


async def _deliver_webhook(job: Dict[str, Any], raw_text: str,
                           polished: str) -> Dict[str, Any]:
    job_id = int(job["id"])
    url = job.get("callback_url")
    if not url:
        return {"ok": False, "error": "没有 callback_url"}
    status = await sinks.deliver_webhook(url, {
        "job_id": job_id,
        "external_id": job.get("external_id"),
        "status": job.get("status"),
        "title": job.get("title"),
        "provider": job.get("provider"),
        "raw_text": raw_text,
        "text": polished,
        "chars": len(polished),
    })
    ok = 200 <= status < 300
    await db.update_job(job_id, callback_status=status,
                        sink_error=None if ok else f"webhook 返回 HTTP {status}")
    return {"ok": ok, "sink": "webhook", "http_status": status}


async def _fail(job: Dict[str, Any], error: str) -> None:
    """标失败，并把失败也回流给调用方（免得对方那行永远悬着）。"""
    job_id = int(job["id"])
    await db.update_job(job_id, status="failed", error=(error or "")[:500],
                        finished_at=_now())
    if (job.get("sink_kind") or "none") != "sqlite":
        return
    target = await db.get_target(job.get("target_name") or "")
    if not target or not target.get("enabled"):
        return
    try:
        await sinks.write_failure(target, job.get("target_key"), error)
    except Exception:  # noqa: BLE001 — 回写失败状态本身失败了，只记日志
        logger.warning("回写失败状态时又失败了 job=%s", job_id, exc_info=True)


def _now() -> str:
    import time
    return time.strftime("%Y-%m-%d %H:%M:%S")


async def transcribe_now(audio_path: str, *, language: Optional[str] = None,
                         polish: bool = True, context: Optional[str] = None,
                         platform: Optional[str] = None,
                         duration_sec: float = 0) -> Dict[str, Any]:
    """同步转写，不进队列、不写库。给小文件和调试用。"""
    result = await asr_backend.transcribe(audio_path, language=language,
                                          platform=platform, duration_sec=duration_sec)
    raw_text = (result.get("text") or "").strip()
    polished = raw_text
    if polish and raw_text and config.POLISH_ENABLED:
        polished = await polish_client.polish(raw_text, context=context) or raw_text
    return {"raw_text": raw_text, "text": polished,
            "provider": result.get("provider") or "asr-backend",
            "chars": len(polished),
            "polished": bool(polish and raw_text and config.POLISH_ENABLED)}
