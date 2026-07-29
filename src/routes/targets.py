"""回写目标：注册 / 列出 / 改 / 删 / 自检。

一个 target 描述「哪个库的哪张表、哪几列装什么」。注册是一次性的管理动作，
注册时就实测连接并校验表和列真的存在 —— 配错了当场报，不用等跑任务才炸。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, Body, HTTPException
from pydantic import BaseModel

import db
from services import sinks

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/targets", tags=["targets"])


class TargetRequest(BaseModel):
    name: str
    db_path: str
    table: str
    key_column: str = "id"
    raw_column: Optional[str] = None
    polished_column: Optional[str] = None
    chars_column: Optional[str] = None
    status_column: Optional[str] = None
    status_done: str = "done"
    status_failed: str = "failed"
    provider_column: Optional[str] = None
    error_column: Optional[str] = None
    description: Optional[str] = None
    enabled: bool = True


@router.get("")
async def list_targets() -> Dict[str, Any]:
    return {"status": "success", "targets": await db.list_targets()}


@router.post("")
async def create_target(req: TargetRequest) -> Dict[str, Any]:
    """注册（或覆盖）一个回写目标。校验 + 实测连接都过了才存。"""
    try:
        target = sinks.validate_target(req.model_dump())
        probe = await sinks.probe_target(target)
    except sinks.TargetError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 — 连不上目标库也算配置问题
        raise HTTPException(status_code=400,
                            detail=f"连接目标库失败: {exc}") from exc

    await db.upsert_target(**target)
    return {"status": "success", "target": await db.get_target(target["name"]),
            "probe": probe}


@router.get("/{name}")
async def get_target(name: str) -> Dict[str, Any]:
    target = await db.get_target(name)
    if not target:
        raise HTTPException(status_code=404, detail="回写目标不存在")
    return {"status": "success", "target": target}


@router.patch("/{name}")
async def patch_target(name: str,
                       enabled: Optional[bool] = Body(None, embed=True),
                       description: Optional[str] = Body(None, embed=True)
                       ) -> Dict[str, Any]:
    target = await db.get_target(name)
    if not target:
        raise HTTPException(status_code=404, detail="回写目标不存在")
    if enabled is not None:
        await db.execute("UPDATE asr_targets SET enabled = ? WHERE name = ?",
                         (1 if enabled else 0, name))
    if description is not None:
        await db.execute("UPDATE asr_targets SET description = ? WHERE name = ?",
                         (description, name))
    return {"status": "success", "target": await db.get_target(name)}


@router.delete("/{name}")
async def delete_target(name: str) -> Dict[str, Any]:
    if not await db.get_target(name):
        raise HTTPException(status_code=404, detail="回写目标不存在")
    pending = await db.count_jobs(target=name)
    await db.delete_target(name)
    return {"status": "success", "deleted": name, "jobs_referencing": pending,
            "note": "历史任务记录保留，只是它们的回写目标没了"}


@router.post("/{name}/test")
async def test_target(name: str) -> Dict[str, Any]:
    """重跑一次自检：库连得上吗、表在吗、列都还在吗。"""
    target = await db.get_target(name)
    if not target:
        raise HTTPException(status_code=404, detail="回写目标不存在")
    try:
        probe = await sinks.probe_target(target)
    except Exception as exc:  # noqa: BLE001
        message = f"{type(exc).__name__}: {exc}"
        await db.note_target_write(name, error=message)
        return {"status": "error", "ok": False, "message": message}
    return {"status": "success", **probe}
