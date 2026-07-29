"""HTML 页面。数据一律由 Alpine 调同一套 /api 拿 —— 页面能看到的，脚本也一定拿得到。"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

import config

router = APIRouter(tags=["pages"])

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


def _page(request: Request, name: str, **ctx: Any) -> HTMLResponse:
    return templates.TemplateResponse(request, name,
                                      {"version": config.APP_VERSION, **ctx})


@router.get("/", response_class=HTMLResponse)
async def page_jobs(request: Request):
    return _page(request, "jobs.html")


@router.get("/job/{job_id}", response_class=HTMLResponse)
async def page_job(request: Request, job_id: int):
    return _page(request, "job_detail.html", job_id=job_id)


@router.get("/targets", response_class=HTMLResponse)
async def page_targets(request: Request):
    return _page(request, "targets.html")
