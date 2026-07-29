"""把任务的音频弄到本地：远程直链下载 / 本机路径直接用 / 上传文件已落盘。

下载带 Chrome UA（有些 CDN 拦默认 UA）、``trust_env=False``（不继承 pm2 的
ALL_PROXY，代理只走显式配置的）、断点续传（大文件中途断了从字节数接着下）。
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import unquote, urlparse

import httpx

import config

logger = logging.getLogger(__name__)

_EXT_BY_TYPE = {
    "audio/mpeg": ".mp3", "audio/mp3": ".mp3",
    "audio/mp4": ".m4a", "audio/x-m4a": ".m4a", "audio/aac": ".m4a",
    "audio/ogg": ".ogg", "audio/wav": ".wav", "audio/x-wav": ".wav",
    "video/mp4": ".mp4",
}


class FetchError(RuntimeError):
    def __init__(self, message: str, http_status: Optional[int] = None):
        super().__init__(message)
        self.http_status = http_status


def guess_ext(url: str, content_type: Optional[str] = None) -> str:
    kind = (content_type or "").split(";")[0].strip().lower()
    if kind in _EXT_BY_TYPE:
        return _EXT_BY_TYPE[kind]
    path = unquote(urlparse(url).path).lower()
    for ext in (".mp3", ".m4a", ".wav", ".ogg", ".aac", ".flac", ".mp4", ".mov", ".webm"):
        if path.endswith(ext):
            return ext
    return ".mp3"


def _declared_total(resp: httpx.Response, resume_from: int) -> Optional[int]:
    content_range = resp.headers.get("content-range") or ""
    if "/" in content_range:
        tail = content_range.rsplit("/", 1)[-1].strip()
        if tail.isdigit():
            return int(tail)
    length = resp.headers.get("content-length")
    if length and length.isdigit():
        return int(length) + resume_from
    return None


async def _stream(url: str, dest: str, *, resume_from: int = 0) -> Optional[int]:
    headers = {"User-Agent": config.USER_AGENT}
    if resume_from > 0:
        headers["Range"] = f"bytes={resume_from}-"
    kwargs: Dict[str, Any] = {"timeout": config.DOWNLOAD_TIMEOUT,
                              "follow_redirects": True, "trust_env": False}
    if config.HTTP_PROXY:
        kwargs["proxy"] = config.HTTP_PROXY
    async with httpx.AsyncClient(**kwargs) as client:
        async with client.stream("GET", url, headers=headers) as resp:
            if resp.status_code not in (200, 206):
                raise FetchError(f"下载 HTTP {resp.status_code}: {url[:120]}",
                                 resp.status_code)
            # 请求了 Range 却回 200 = 服务端不认续传，只能从头重下（否则写出错位文件）
            restart = resume_from > 0 and resp.status_code == 200
            total = _declared_total(resp, 0 if restart else resume_from)
            mode = "ab" if (resume_from > 0 and not restart) else "wb"
            with open(dest, mode) as fh:
                async for chunk in resp.aiter_bytes(chunk_size=1 << 20):
                    fh.write(chunk)
    if not os.path.exists(dest) or os.path.getsize(dest) == 0:
        raise FetchError("下载结果为空")
    return total


async def download(url: str, job_id: int) -> str:
    """把直链下到 media/{job_id}{ext}，多轮续传直到下全。返回本地路径。"""
    config.MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    dest = str(config.MEDIA_DIR / f"{job_id}{guess_ext(url)}")
    if os.path.exists(dest):
        os.remove(dest)      # 每个任务从干净状态起步，避免残留拼接

    last_exc: Optional[BaseException] = None
    for round_no in range(1, config.RESUME_MAX_ROUNDS + 1):
        have = os.path.getsize(dest) if os.path.exists(dest) else 0
        try:
            total = await _stream(url, dest, resume_from=have)
        except Exception as exc:  # noqa: BLE001 — 断了就从断点接着下
            last_exc = exc
            got = os.path.getsize(dest) if os.path.exists(dest) else 0
            logger.warning("下载第 %d 轮中断（已下 %.1fMB）：%s",
                           round_no, got / 1e6, str(exc)[:120])
            if got <= have and round_no >= 3:
                break         # 连续三轮零推进，别空转
            continue
        size = os.path.getsize(dest)
        if total is None or size >= total:
            return dest
        logger.info("续传中 job=%s：%.1f/%.1fMB", job_id, size / 1e6, total / 1e6)
    raise last_exc or FetchError(f"下载未完成：{config.RESUME_MAX_ROUNDS} 轮续传仍未下全")


async def resolve(job: Dict[str, Any]) -> str:
    """按 source_kind 把音频弄到本地，返回可读路径。"""
    kind = job.get("source_kind") or "url"
    ref = job.get("source_ref") or ""

    if kind == "path":
        if not os.path.isfile(ref):
            raise FetchError(f"本机文件不存在: {ref}")
        return ref

    if kind == "upload":
        path = job.get("local_path") or ref
        if not os.path.isfile(path):
            raise FetchError(f"上传的文件已不在: {path}")
        return path

    if kind == "url":
        return await download(ref, int(job["id"]))

    raise FetchError(f"未知的 source_kind: {kind}")


def cleanup(job: Dict[str, Any], path: Optional[str]) -> None:
    """删掉我们自己下载/接收的临时文件。**别人本机的原文件绝不碰。**"""
    if config.KEEP_AUDIO or not path:
        return
    if (job.get("source_kind") or "url") == "path":
        return                     # 调用方指过来的文件，不是我们的，不能删
    try:
        # 只删 media 目录里的，双保险
        if Path(path).resolve().is_relative_to(config.MEDIA_DIR.resolve()):
            os.remove(path)
    except (OSError, ValueError):
        logger.debug("清理临时音频失败（忽略）：%s", path)
