"""润色客户端（可选）。

默认打本机 ai-gateway 的 `/v1/polish`，但只要是「收 `{"text": ...}`、回
`{"result": ...}`」的服务都能顶上，`POLISH_URL` 一改即可。整个功能可以关掉
（`ASR_HUB_POLISH=0`），关掉后 polished 就等于 raw。

长文按句末标点切段并发润色再顺序拼接 —— 单次喂太长模型会"缩写丢内容"。
**润色失败永远不算任务失败**：降级返回原文，宁可给粗转写也不要丢数据。
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import List, Optional, Tuple

import httpx

import config

logger = logging.getLogger(__name__)

_SENTENCE_END = re.compile(r"(?<=[。！？!?；;\n])")

_SYSTEM_PROMPT = (
    "你在润色一段语音转写稿。请纠正同音错别字、补标点、合理分段，"
    "保持原意与口语风格，不要翻译、不要缩写、不要添加原文没有的信息。"
    "直接输出润色后的正文，不要加标题、前言或任何说明。"
)

# 模型偶尔还是会顶一行「# 润色后的文稿」之类的标签上去 —— 那不是内容，切掉。
# 只切明确是元描述的那几个词，正常的内容小标题不动。
_CHATTER_HEADING = re.compile(
    r"^\s*#{1,6}\s*(润色|整理|转写|正文|文稿|结果|以下|输出)[^\n]{0,20}\n+")


def split_for_polish(text: str, chunk_chars: Optional[int] = None) -> List[str]:
    """按句末标点切成不超过 chunk_chars 的段；单句超长则硬切。切完拼回去必须等于原文。"""
    limit = chunk_chars or config.POLISH_CHUNK_CHARS
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]

    chunks: List[str] = []
    buf = ""
    for piece in _SENTENCE_END.split(text):
        if not piece:
            continue
        while len(piece) > limit:            # 单句超长，硬切
            if buf:
                chunks.append(buf)
                buf = ""
            chunks.append(piece[:limit])
            piece = piece[limit:]
        if len(buf) + len(piece) > limit:
            chunks.append(buf)
            buf = piece
        else:
            buf += piece
    if buf:
        chunks.append(buf)
    return chunks


async def _polish_chunk(client: httpx.AsyncClient, text: str,
                        context: Optional[str]) -> str:
    payload = {"text": text}
    if config.POLISH_PROVIDER:
        payload["provider"] = config.POLISH_PROVIDER
    if config.POLISH_MODEL:
        payload["model"] = config.POLISH_MODEL
    system = _SYSTEM_PROMPT
    if context:
        system += f"这段内容的标题/背景供你参考：{context[:200]}"
    payload["system"] = system
    resp = await client.post(config.POLISH_URL, json=payload,
                             headers={"X-Caller": "asr-hub"})
    resp.raise_for_status()
    data = resp.json()
    # 兼容几种常见返回形状
    for key in ("result", "text", "output", "content"):
        value = data.get(key) if isinstance(data, dict) else None
        if isinstance(value, str) and value.strip():
            return strip_chatter(value)
    return ""


def strip_chatter(text: str) -> str:
    """切掉模型顶上来的「# 润色后的文稿」这类标签行 —— 那不是转写内容。"""
    return _CHATTER_HEADING.sub("", (text or "").strip()).strip()


async def polish(text: str, *, context: Optional[str] = None,
                 concurrency: int = 3) -> str:
    """润色长文本。任何异常都降级返回原文。"""
    raw = (text or "").strip()
    if not raw or not config.POLISH_ENABLED:
        return raw

    chunks = split_for_polish(raw)
    try:
        async with httpx.AsyncClient(timeout=config.POLISH_TIMEOUT,
                                     trust_env=False) as client:
            if len(chunks) == 1:
                return await _polish_chunk(client, chunks[0], context) or raw

            sem = asyncio.Semaphore(max(1, concurrency))

            async def _one(index: int, chunk: str) -> Tuple[int, str]:
                async with sem:
                    # 上下文只注入首段，后续段避免模型反复复述标题
                    ctx = context if index == 0 else None
                    try:
                        return index, await _polish_chunk(client, chunk, ctx)
                    except Exception as exc:   # noqa: BLE001 — 单段失败用原段兜底
                        logger.warning("润色第 %d 段失败，用原文兜底: %r", index, exc)
                        return index, chunk

            results = await asyncio.gather(*[_one(i, c) for i, c in enumerate(chunks)])
            ordered = [t for _, t in sorted(results, key=lambda x: x[0])]
            return "\n\n".join(t for t in ordered if t).strip() or raw
    except Exception as exc:  # noqa: BLE001
        logger.warning("润色整体失败，降级用原文: %r", exc)
        return raw


async def health() -> Optional[bool]:
    """润色服务是否可达。功能关掉时返回 None（不关心）。"""
    if not config.POLISH_ENABLED:
        return None
    try:
        async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
            resp = await client.get(config.POLISH_HEALTH_URL)
        return resp.status_code == 200
    except Exception:  # noqa: BLE001
        return False
