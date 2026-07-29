"""任务：提交 / 查询 / 结果 / 重试 / 重放回流，以及同步转写。"""
from __future__ import annotations

import logging
import os
import tempfile
from typing import Any, Dict, Optional

from fastapi import (APIRouter, BackgroundTasks, Body, File, Form, HTTPException,
                     Query, UploadFile)
from pydantic import BaseModel

import config
import db
from services import asr_backend, pipeline, worker

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["jobs"])


class JobRequest(BaseModel):
    """提交一个转写任务。audio_url / audio_path 二选一。"""
    audio_url: Optional[str] = None
    audio_path: Optional[str] = None
    title: Optional[str] = None
    language: Optional[str] = None
    platform: Optional[str] = None
    polish: bool = True
    polish_context: Optional[str] = None
    duration_sec: float = 0
    # 回写：sqlite sink
    target: Optional[str] = None
    target_key: Optional[str] = None
    # 回写：webhook sink
    callback_url: Optional[str] = None
    # 幂等键：同一个 external_id 只会有一个活任务
    external_id: Optional[str] = None
    priority: int = 0
    extra_data: Optional[Dict[str, Any]] = None


def _decorate(job: Dict[str, Any]) -> Dict[str, Any]:
    job["page_url"] = f"/job/{job['id']}"
    return job


async def _resolve_sink(req: JobRequest) -> tuple[str, Optional[str], Optional[str]]:
    if req.target:
        target = await db.get_target(req.target)
        if not target:
            raise HTTPException(status_code=400,
                                detail=f"回写目标不存在: {req.target}（先 POST /api/targets 注册）")
        if req.target_key in (None, ""):
            raise HTTPException(status_code=400, detail="给了 target 就必须给 target_key")
        return "sqlite", req.target, str(req.target_key)
    if req.callback_url:
        return "webhook", None, None
    return "none", None, None


@router.post("/jobs")
async def submit_job(req: JobRequest) -> Dict[str, Any]:
    """提交任务。返回任务 id，后台跑，用 GET /api/jobs/{id} 查进度。"""
    if not req.audio_url and not req.audio_path:
        raise HTTPException(status_code=400, detail="audio_url 和 audio_path 至少给一个")
    if req.audio_path and not os.path.isfile(req.audio_path):
        raise HTTPException(status_code=400, detail=f"本机文件不存在: {req.audio_path}")

    if req.external_id:
        existing = await db.find_active_by_external_id(req.external_id)
        if existing:
            # 幂等：同一个 external_id 已经有活任务就复用，不重复跑
            return {"status": "success", "deduplicated": True,
                    "job": _decorate(dict(existing))}

    sink_kind, target_name, target_key = await _resolve_sink(req)
    job_id = await db.create_job(
        external_id=req.external_id,
        title=req.title,
        source_kind="url" if req.audio_url else "path",
        source_ref=req.audio_url or req.audio_path,
        language=req.language or config.ASR_LANGUAGE,
        platform=req.platform,
        polish=1 if req.polish else 0,
        polish_context=req.polish_context,
        duration_sec=req.duration_sec or 0,
        sink_kind=sink_kind,
        target_name=target_name,
        target_key=target_key,
        callback_url=req.callback_url,
        priority=req.priority or 0,
        extra_data=req.extra_data,
    )
    worker.trigger_asr()
    job = await db.get_job(job_id)
    return {"status": "success", "job": _decorate(dict(job))}


@router.post("/jobs/upload")
async def submit_upload(file: UploadFile = File(...),
                        title: Optional[str] = Form(None),
                        language: Optional[str] = Form(None),
                        platform: Optional[str] = Form(None),
                        polish: bool = Form(True),
                        polish_context: Optional[str] = Form(None),
                        target: Optional[str] = Form(None),
                        target_key: Optional[str] = Form(None),
                        callback_url: Optional[str] = Form(None),
                        external_id: Optional[str] = Form(None),
                        priority: int = Form(0)) -> Dict[str, Any]:
    """multipart 上传文件建任务。文件先落 media/ 再排队。"""
    config.MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    suffix = os.path.splitext(file.filename or "")[1] or ".mp3"
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix,
                                     dir=str(config.MEDIA_DIR)) as tmp:
        path = tmp.name
        while chunk := await file.read(1 << 20):
            tmp.write(chunk)

    req = JobRequest(audio_path=path, title=title or file.filename, language=language,
                     platform=platform, polish=polish, polish_context=polish_context,
                     target=target, target_key=target_key, callback_url=callback_url,
                     external_id=external_id, priority=priority)
    sink_kind, target_name, resolved_key = await _resolve_sink(req)
    job_id = await db.create_job(
        external_id=external_id, title=req.title, source_kind="upload",
        source_ref=file.filename or path, local_path=path,
        language=req.language or config.ASR_LANGUAGE, platform=platform,
        polish=1 if polish else 0, polish_context=polish_context,
        sink_kind=sink_kind, target_name=target_name, target_key=resolved_key,
        callback_url=callback_url, priority=priority)
    worker.trigger_asr()
    return {"status": "success", "job": _decorate(dict(await db.get_job(job_id)))}


@router.get("/jobs")
async def list_jobs(status: Optional[str] = Query(None),
                    target: Optional[str] = Query(None),
                    keyword: Optional[str] = Query(None),
                    limit: int = Query(50, ge=1, le=500),
                    offset: int = Query(0, ge=0)) -> Dict[str, Any]:
    if status and status not in config.JOB_STATUSES:
        raise HTTPException(status_code=400, detail=f"未知状态: {status}")
    jobs = await db.list_jobs(status=status, target=target, keyword=keyword,
                              limit=limit, offset=offset)
    return {"status": "success", "jobs": [_decorate(j) for j in jobs],
            "total": await db.count_jobs(status=status, target=target, keyword=keyword),
            "counts": await db.status_counts(), "limit": limit, "offset": offset}


@router.get("/jobs/{job_id}")
async def get_job(job_id: int) -> Dict[str, Any]:
    job = await db.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="任务不存在")
    job["extra_data"] = db.load_json(job.get("extra_data"), {})
    return {"status": "success", "job": _decorate(job)}


@router.get("/jobs/{job_id}/result")
async def get_result(job_id: int) -> Dict[str, Any]:
    """只要结果的精简口 —— 给调用方轮询用。"""
    job = await db.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="任务不存在")
    return {
        "status": "success",
        "job_id": job_id,
        "external_id": job.get("external_id"),
        "job_status": job.get("status"),
        "ready": job.get("status") in ("done", "skipped", "failed"),
        "provider": job.get("provider"),
        "raw_text": job.get("raw_text") or "",
        "text": job.get("polished_text") or job.get("raw_text") or "",
        "chars": job.get("polished_chars") or job.get("raw_chars") or 0,
        "error": job.get("error"),
        "sink_error": job.get("sink_error"),
    }


@router.post("/jobs/{job_id}/retry")
async def retry_job(job_id: int, background: BackgroundTasks,
                    force: bool = Body(False, embed=True),
                    wait: bool = Body(False, embed=True)) -> Dict[str, Any]:
    """重试。失败/中断的再点一次即可 —— 已有转写结果会从润色续跑，不白跑一遍 ASR。

    ``force=true`` 强制全量重来（重下载 + 重转写）。
    """
    job = await db.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="任务不存在")
    await db.execute(
        "UPDATE asr_jobs SET status = 'queued', attempts = 0, error = NULL WHERE id = ?",
        (job_id,))
    if wait:
        return {"status": "success",
                "result": await pipeline.process_job(job_id, force=force)}
    background.add_task(pipeline.process_job, job_id, force=force)
    return {"status": "success", "job_id": job_id, "job_status": "queued", "force": force}


@router.post("/jobs/{job_id}/deliver")
async def redeliver(job_id: int) -> Dict[str, Any]:
    """把已完成任务的结果重新回流一次（回写目标/webhook 当时挂了的补一刀）。"""
    job = await db.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="任务不存在")
    return {"status": "success", **await pipeline.deliver(job_id)}


@router.post("/jobs/{job_id}/cancel")
async def cancel_job(job_id: int) -> Dict[str, Any]:
    job = await db.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="任务不存在")
    if job["status"] in ("done", "failed", "skipped"):
        return {"status": "success", "job_id": job_id, "job_status": job["status"],
                "message": "任务已结束，无需取消"}
    await db.update_job(job_id, status="cancelled", finished_at=None)
    return {"status": "success", "job_id": job_id, "job_status": "cancelled"}


# ==================== 队列 ====================

@router.get("/queue/stats")
async def queue_stats() -> Dict[str, Any]:
    return {"status": "success", **await worker.status(),
            "config": {"asr_concurrency": config.ASR_CONCURRENCY,
                       "polish_concurrency": config.POLISH_CONCURRENCY,
                       "polish_enabled": config.POLISH_ENABLED,
                       "max_attempts": config.MAX_ATTEMPTS,
                       "asr_backend": config.ASR_BACKEND_URL,
                       "polish_url": config.POLISH_URL if config.POLISH_ENABLED else None,
                       "keep_audio": config.KEEP_AUDIO}}


@router.post("/queue/run")
async def queue_run(retry_failed: bool = Body(False, embed=True)) -> Dict[str, Any]:
    reset = await db.reset_failed() if retry_failed else 0
    worker.trigger_asr()
    worker.trigger_polish()
    return {"status": "success", "reset_count": reset, "message": "后台排空已触发"}


@router.post("/queue/reap")
async def queue_reap() -> Dict[str, Any]:
    return {"status": "success", **await worker.reap_once()}


@router.get("/queue/backend")
async def backend_health() -> Dict[str, Any]:
    """ASR 后端探活 —— 队列不动时先看这里。"""
    try:
        payload = await asr_backend.health()
    except asr_backend.ASRError as exc:
        return {"status": "error", "healthy": False, "message": str(exc),
                "url": config.ASR_BACKEND_URL}
    return {"status": "success", "healthy": True, "url": config.ASR_BACKEND_URL,
            "backend": payload, "ffmpeg": asr_backend.has_ffmpeg()}


# ==================== 同步转写 ====================

@router.post("/transcribe")
async def transcribe_now(file: Optional[UploadFile] = File(None),
                         path: Optional[str] = Form(None),
                         language: Optional[str] = Form(None),
                         polish: bool = Form(True),
                         context: Optional[str] = Form(None),
                         platform: Optional[str] = Form(None),
                         duration_sec: float = Form(0)) -> Dict[str, Any]:
    """同步转写：不进队列、不写库，等结果。给小文件和调试用。"""
    tmp_path: Optional[str] = None
    try:
        if file is not None:
            suffix = os.path.splitext(file.filename or "")[1] or ".mp3"
            with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                tmp_path = tmp.name
                while chunk := await file.read(1 << 20):
                    tmp.write(chunk)
            audio_path = tmp_path
        elif path:
            if not os.path.isfile(path):
                raise HTTPException(status_code=404, detail=f"文件不存在: {path}")
            audio_path = path
        else:
            raise HTTPException(status_code=400, detail="需要上传 file 或给出 path")

        try:
            result = await pipeline.transcribe_now(
                audio_path, language=language, polish=polish, context=context,
                platform=platform, duration_sec=duration_sec)
        except asr_backend.ASRError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return {"status": "success", **result}
    finally:
        if tmp_path:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
