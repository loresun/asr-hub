"""ASR 后端客户端 —— asr-hub 唯一的真依赖。

默认指 coli-asr-service 的调度器(:8011)，单机版就指 :8010。换成任何提供
``POST /asr/batch``（multipart 字段 ``file``，返回 ``{"text": ...}`` 或
``{"segments": [{"text": ...}]}``）的服务都能顶上 —— 地址和路径都可配。

超长文件先 ffmpeg 切段再逐段识别拼接：后端一把吃几小时的文件容易 OOM / 断连。
没装 ffmpeg 也不影响正常使用，只是超长文件会原样送给后端。
"""
from __future__ import annotations

import asyncio
import glob
import logging
import os
import shutil
from typing import Any, Dict, List, Optional

import httpx

import config

logger = logging.getLogger(__name__)

# 后端吃不下整文件的典型征兆 —— 只对这几类转分段重试，其余（文件不存在等）照常抛
_CHUNKABLE_MARKERS = ("disconnected", "timeout", "ReadTimeout", "HTTP 5", "connection")


class ASRError(RuntimeError):
    pass


def has_ffmpeg() -> bool:
    return shutil.which("ffmpeg") is not None


async def health() -> Dict[str, Any]:
    """探活。不可达时抛 ASRError，错误信息里带上地址方便排查。"""
    url = f"{config.ASR_BACKEND_URL}{config.ASR_HEALTH_ENDPOINT}"
    try:
        # trust_env=False：后端通常在本机/局域网，绝不能走环境里的 (SOCKS) 代理
        async with httpx.AsyncClient(timeout=8.0, trust_env=False) as client:
            resp = await client.get(url)
    except httpx.HTTPError as exc:
        raise ASRError(f"ASR 后端不可达（{url}）：{exc}") from exc
    if resp.status_code != 200:
        raise ASRError(f"ASR 后端不健康：HTTP {resp.status_code}")
    try:
        return resp.json()
    except ValueError:
        return {"raw": resp.text[:200]}


def _extract_text(payload: Any) -> str:
    if isinstance(payload, str):
        return payload.strip()
    if not isinstance(payload, dict):
        return ""
    text = payload.get("text") or ""
    if not text and isinstance(payload.get("segments"), list):
        text = "".join(seg.get("text") or "" for seg in payload["segments"]
                       if isinstance(seg, dict))
    return (text or "").strip()


async def _post_file(audio_path: str, *, language: str,
                     platform: Optional[str]) -> Dict[str, Any]:
    url = f"{config.ASR_BACKEND_URL}{config.ASR_ENDPOINT}"
    data = {"language": language, "segment": str(config.ASR_SEGMENT)}
    if platform:
        data["platform"] = platform          # coli 调度器据此做平台层加权
    async with httpx.AsyncClient(timeout=config.ASR_TIMEOUT, trust_env=False) as client:
        try:
            with open(audio_path, "rb") as fh:
                files = {"file": (os.path.basename(audio_path), fh,
                                  "application/octet-stream")}
                resp = await client.post(url, files=files, data=data)
        except httpx.HTTPError as exc:
            raise ASRError(f"转写请求失败: {exc}") from exc
    if resp.status_code != 200:
        raise ASRError(f"转写失败 HTTP {resp.status_code}: {resp.text[:200]}")
    try:
        payload = resp.json()
    except ValueError as exc:
        raise ASRError(f"后端返回的不是 JSON: {resp.text[:120]}") from exc
    return {"text": _extract_text(payload), "provider": "asr-backend", "raw": payload}


async def transcribe(audio_path: str, *, language: Optional[str] = None,
                     platform: Optional[str] = None,
                     duration_sec: float = 0) -> Dict[str, Any]:
    """转写一个文件。短的一把过；超长（或单次失败）→ 切段逐段识别再拼。"""
    if not os.path.exists(audio_path):
        raise ASRError(f"音频文件不存在: {audio_path}")
    lang = language or config.ASR_LANGUAGE
    await health()

    too_long = duration_sec and duration_sec > config.SINGLE_MAX_SEC
    if not (too_long and has_ffmpeg()):
        try:
            return await _post_file(audio_path, language=lang, platform=platform)
        except ASRError as exc:
            if not has_ffmpeg() or not any(k in str(exc) for k in _CHUNKABLE_MARKERS):
                raise
            logger.warning("单次转写失败，转分段重试 (%s)：%s", audio_path, exc)

    segments = await _ffmpeg_segment(audio_path, config.CHUNK_SEC)
    if not segments:
        raise ASRError("ffmpeg 切段后无产物")
    logger.info("超长文件分段转写：%s → %d 段", audio_path, len(segments))
    texts: List[str] = []
    provider = "asr-backend"
    try:
        for index, seg_path in enumerate(segments):
            result = await _post_file(seg_path, language=lang, platform=platform)
            texts.append(result["text"])
            provider = result.get("provider", provider)
            logger.info("  段 %d/%d 完成 (%d 字)", index + 1, len(segments), len(texts[-1]))
    finally:
        for seg_path in segments:
            try:
                os.remove(seg_path)
            except OSError:
                pass
    return {"text": "\n".join(t for t in texts if t), "provider": provider,
            "raw": {"chunked": len(segments)}}


async def _ffmpeg_segment(audio_path: str, seg_seconds: int) -> List[str]:
    """切成 seg_seconds 的段并重编码成 16k 单声道 mp3（ASR 友好，体积小）。

    重编码而非 ``-c copy``：copy 出来的分段头容易坏，后端读不出。
    """
    stem = os.path.splitext(audio_path)[0]
    out_template = f"{stem}.seg_%03d.mp3"
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-y", "-loglevel", "error", "-i", audio_path,
        "-f", "segment", "-segment_time", str(seg_seconds),
        "-ac", "1", "-ar", "16000", "-c:a", "libmp3lame", "-q:a", "5", out_template,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    _, err = await proc.communicate()
    if proc.returncode != 0:
        raise ASRError(f"ffmpeg 切段失败: {(err or b'').decode('utf-8', 'replace')[:200]}")
    return sorted(glob.glob(f"{stem}.seg_*.mp3"))
