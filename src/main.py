"""asr-hub :8314 —— 通用 ASR 任务服务。

丢一个音视频进来，负责排队、下载、转写、润色，然后把结果写回**你自己项目的 SQLite**
（或回调 webhook，或你自己来取）。

唯一的真依赖是一个 ASR 后端（默认 coli-asr-service :8011，可换成任何提供
POST /asr/batch 的服务）。润色是可选的，关掉之后整条链照样跑。
"""
from __future__ import annotations

import asyncio
import logging
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

sys.path.insert(0, str(Path(__file__).resolve().parent))

import config          # noqa: E402
import db              # noqa: E402
from routes import jobs, pages, targets                     # noqa: E402
from services import asr_backend, polish_client, worker      # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger("asr-hub")

_background: set = set()


@asynccontextmanager
async def lifespan(app: FastAPI):
    config.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    config.MEDIA_DIR.mkdir(parents=True, exist_ok=True)

    await db.init_pool()
    await db.init_db()
    logger.info("asr-hub v%s 启动，DB=%s，ASR 后端=%s",
                config.APP_VERSION, config.masked_dsn(), config.ASR_BACKEND_URL)

    # 进程重启时队列里可能还有活，还可能留下中间态孤儿：先自愈再捡一遍
    await worker.reap_once()
    worker.trigger_asr()
    worker.trigger_polish()
    task = asyncio.create_task(worker.periodic_drain())
    _background.add(task)
    task.add_done_callback(_background.discard)

    try:
        yield
    finally:
        for pending in list(_background):
            pending.cancel()
        await db.close_pool()
        logger.info("asr-hub 已停止")


app = FastAPI(
    title="asr-hub",
    description="通用 ASR 任务服务：排队 / 转写 / 润色 / 把结果写回你自己的 SQLite",
    version=config.APP_VERSION,
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"], allow_credentials=False,
    allow_methods=["*"], allow_headers=["*"],
)

STATIC_DIR = Path(__file__).resolve().parent / "static"
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

app.include_router(jobs.router)
app.include_router(targets.router)
app.include_router(pages.router)


@app.get("/healthz", tags=["system"])
async def healthz() -> Dict[str, Any]:
    """存活 + 依赖连通性。哪个依赖不通这里会直说。"""
    db_ok = await db.ping()
    try:
        await asr_backend.health()
        asr_ok = True
        asr_message = None
    except asr_backend.ASRError as exc:
        asr_ok = False
        asr_message = str(exc)
    polish_ok = await polish_client.health()
    # DB 和 ASR 后端是硬依赖；润色挂了只是不润色，不影响转写
    healthy = db_ok and asr_ok
    return {
        "status": "ok" if healthy else "degraded",
        "version": config.APP_VERSION,
        "checks": {"db": db_ok, "asr_backend": asr_ok, "polish": polish_ok},
        "asr_backend_url": config.ASR_BACKEND_URL,
        "message": asr_message,
    }


@app.get("/api/system/status", tags=["system"])
async def system_status() -> Dict[str, Any]:
    return {
        "status": "success",
        "app": {"name": config.APP_NAME, "version": config.APP_VERSION,
                "port": config.PORT},
        "db": {"engine": "sqlite", "connected": await db.ping(), **await db.db_stats()},
        "queue": await worker.status(),
        "dependencies": {
            "asr_backend": config.ASR_BACKEND_URL,
            "polish_enabled": config.POLISH_ENABLED,
            "polish_url": config.POLISH_URL if config.POLISH_ENABLED else None,
            "ffmpeg": asr_backend.has_ffmpeg(),
        },
        "pipeline": {
            "asr_concurrency": config.ASR_CONCURRENCY,
            "polish_concurrency": config.POLISH_CONCURRENCY,
            "max_attempts": config.MAX_ATTEMPTS,
            "keep_audio": config.KEEP_AUDIO,
            "media_dir": str(config.MEDIA_DIR),
        },
        "targets": await db.list_targets(),
        "stats": await db.overview_stats(),
    }
