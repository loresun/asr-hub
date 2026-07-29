"""asr-hub 配置：全部走环境变量，.env 在进程启动时由 run.py 载入。

外部使用者只需要关心两个：ASR_BACKEND_URL（必需）和 POLISH_URL（可选，不要就关掉）。
其余都有能直接用的默认值。
"""
from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

APP_NAME = "asr-hub"
APP_VERSION = "1.0.0"

# ==================== 服务 ====================
PORT = int(os.getenv("ASR_HUB_PORT", "8314"))
HOST = os.getenv("ASR_HUB_HOST", "0.0.0.0")


def _resolve(raw: str, default_rel: str) -> Path:
    """相对路径一律按项目根解析 —— 免得 pm2 / cron 换了 cwd 就写到别处去。"""
    path = Path(raw or default_rel).expanduser()
    return path if path.is_absolute() else (BASE_DIR / path)


# ==================== 存储 ====================
DB_PATH = _resolve(os.getenv("ASR_HUB_DB_PATH", ""), ".data/asr.db")
# 下载来的临时音频。默认转写完就删 —— asr-hub 是干活的，不是存音频的。
MEDIA_DIR = _resolve(os.getenv("ASR_HUB_MEDIA_DIR", ""), "media")
KEEP_AUDIO = os.getenv("ASR_HUB_KEEP_AUDIO", "0") == "1"

# ==================== ASR 后端（唯一真依赖）====================
# 默认指 coli-asr-service 的调度器(:8011)；单机版是 :8010。
# 任何提供 POST /asr/batch（multipart file → {"text": ...}）的服务都能顶上。
ASR_BACKEND_URL = os.getenv("ASR_BACKEND_URL", "http://127.0.0.1:8011").rstrip("/")
ASR_ENDPOINT = os.getenv("ASR_HUB_ASR_ENDPOINT", "/asr/batch")
ASR_HEALTH_ENDPOINT = os.getenv("ASR_HUB_ASR_HEALTH", "/health")
ASR_SEGMENT = int(os.getenv("ASR_HUB_SEGMENT", "60"))
ASR_TIMEOUT = float(os.getenv("ASR_HUB_ASR_TIMEOUT", "1800"))
ASR_LANGUAGE = os.getenv("ASR_HUB_LANGUAGE", "zh")

# 超长文件：后端一把吃整个文件容易断连，超过阈值先 ffmpeg 切段再逐段识别拼接。
# 没装 ffmpeg 也能用，只是超长文件会直接送给后端（成不成看后端）。
SINGLE_MAX_SEC = int(os.getenv("ASR_HUB_SINGLE_MAX_SEC", "7200"))
CHUNK_SEC = int(os.getenv("ASR_HUB_CHUNK_SEC", "1800"))

# ==================== 润色（可选）====================
POLISH_ENABLED = os.getenv("ASR_HUB_POLISH", "1") == "1"
# 任何接受 {"text": ...} 返回 {"result": ...} 的服务都行；默认是本机 ai-gateway
POLISH_URL = os.getenv("POLISH_URL", "http://127.0.0.1:8310/v1/polish")
POLISH_HEALTH_URL = os.getenv("POLISH_HEALTH_URL", "http://127.0.0.1:8310/healthz")
POLISH_TIMEOUT = float(os.getenv("ASR_HUB_POLISH_TIMEOUT", "180"))
POLISH_PROVIDER = os.getenv("ASR_HUB_POLISH_PROVIDER") or None
POLISH_MODEL = os.getenv("ASR_HUB_POLISH_MODEL") or None
POLISH_CHUNK_CHARS = int(os.getenv("ASR_HUB_POLISH_CHUNK_CHARS", "4000"))

# ==================== 队列 ====================
# 下载+转写泳道：机器瓶颈，压着跑
ASR_CONCURRENCY = int(os.getenv("ASR_HUB_ASR_CONCURRENCY", "2"))
# 润色泳道：纯网络等待，可以放开
POLISH_CONCURRENCY = int(os.getenv("ASR_HUB_POLISH_CONCURRENCY", "6"))
MAX_ATTEMPTS = int(os.getenv("ASR_HUB_MAX_ATTEMPTS", "3"))
# 卡在中间态多久算孤儿（多为进程重启留下的）
STUCK_MINUTES = int(os.getenv("ASR_HUB_STUCK_MINUTES", "30"))
DRAIN_INTERVAL_SEC = int(os.getenv("ASR_HUB_DRAIN_INTERVAL_SEC", "120"))

# ==================== 下载 ====================
DOWNLOAD_TIMEOUT = float(os.getenv("ASR_HUB_DOWNLOAD_TIMEOUT", "600"))
RESUME_MAX_ROUNDS = int(os.getenv("ASR_HUB_RESUME_MAX_ROUNDS", "6"))
# 需要走代理时设；不设就是直连
HTTP_PROXY = os.getenv("ASR_HUB_HTTP_PROXY", "").strip() or None
# 部分 CDN 会拦默认/空 UA
USER_AGENT = os.getenv("ASR_HUB_USER_AGENT", (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"))

# ==================== webhook ====================
CALLBACK_TIMEOUT = float(os.getenv("ASR_HUB_CALLBACK_TIMEOUT", "30"))

# ==================== 常量 ====================
JOB_STATUSES = ("queued", "fetching", "transcribing", "polish_pending",
                "polishing", "done", "failed", "skipped", "cancelled")
# 卡在这些状态里超时的会被 reaper 打回 queued
TRANSIENT_STATUSES = ("fetching", "transcribing", "polishing")
SINK_KINDS = ("none", "sqlite", "webhook")

# target 里所有表名/列名都要过这个 —— 它们没法用 SQL 参数占位，只能拼进语句
IDENTIFIER_PATTERN = r"^[A-Za-z_][A-Za-z0-9_]*$"


def masked_dsn() -> str:
    return f"sqlite://{DB_PATH}"
