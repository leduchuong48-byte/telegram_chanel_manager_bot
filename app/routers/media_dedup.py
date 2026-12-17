"""Authenticated media consolidation controls, sharing the owning runtime."""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.core.dependencies import get_current_user
from app.services.source_cleanup import current_runtime

router = APIRouter(prefix="/api/media-dedup", tags=["media-dedup"])


class PreviewRequest(BaseModel):
    chat_id: int
    rebuild_tags: bool = False
    watch: bool = False
    write_limit: int = Field(default=0, ge=0, le=10000)
    match_mode: Literal["approximate", "exact"] = "approximate"


class ControlRequest(BaseModel):
    operation: Literal["pause", "resume", "cancel"]


def runtime():
    r = current_runtime()
    if r is None or not r.account:
        raise HTTPException(503, "用户账号尚未就绪")
    return r


@router.get("")
async def report(_: str = Depends(get_current_user)):
    r = runtime()
    return {
        "runtime": r.status(),
        "runs": r.media.list_runs(),
        "chats": [
            {"chat_id": c, "capability": r.store.chat(r.account, c)["capability"]}
            for c in r.chat_ids
        ],
    }


@router.post("/runs")
async def preview(payload: PreviewRequest, _: str = Depends(get_current_user)):
    r = runtime()
    try:
        rid = r.media.preview(
            payload.chat_id,
            {
                "rebuild_tags": payload.rebuild_tags,
                "watch": payload.watch,
                "write_limit": payload.write_limit,
                "match_mode": payload.match_mode,
            },
        )
        return r.media.report(rid)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/runs/{rid}")
async def detail(
    rid: str, after: int = 0, limit: int = 100, _: str = Depends(get_current_user)
):
    try:
        return {
            "run": runtime().media.report(rid),
            "items": runtime().media.details(rid, after, limit),
        }
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post("/runs/{rid}/execute")
async def execute(rid: str, _: str = Depends(get_current_user)):
    try:
        runtime().media.execute(rid)
        return runtime().media.report(rid)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/runs/{rid}/control")
async def control(
    rid: str, payload: ControlRequest, _: str = Depends(get_current_user)
):
    try:
        runtime().media.control(rid, payload.operation)
        return runtime().media.report(rid)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
