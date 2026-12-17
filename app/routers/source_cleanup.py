"""Authenticated control plane for durable user-account cleanup."""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.core.dependencies import get_current_user
from app.services.source_cleanup import current_runtime

router = APIRouter(prefix="/api/source-cleanup", tags=["source-cleanup"])


class ScanRequest(BaseModel):
    chat_ids: list[int] = Field(default_factory=list)
    incremental: bool = False
    dry_run: bool = False
    operation_scope: Literal['cleanup', 'dedupe', 'tags'] | None = None
    limit: int = Field(default=0, ge=0)


class ControlRequest(BaseModel):
    operation: Literal["pause", "resume", "cancel"]


def runtime():
    value = current_runtime()
    if value is None:
        raise HTTPException(503, "清洗运行时尚未初始化")
    return value


@router.get("")
async def report(_: str = Depends(get_current_user)):
    return runtime().report()


@router.post("/verify")
async def verify(
    limit: int = 50, completed_after: float = 0, after_action_id: int = 0,
    job_id: str | None = None, _: str = Depends(get_current_user)
):
    if not 1 <= limit <= 50:
        raise HTTPException(400, "核验数量必须为 1–50")
    if completed_after < 0 or after_action_id < 0:
        raise HTTPException(400, "完成时间不能为负数")
    if not runtime().client or not runtime().client.is_connected():
        raise HTTPException(409, "用户账号尚未连接")
    return await runtime().verify_completed(limit, completed_after, after_action_id, job_id)


@router.post("/jobs")
async def submit(payload: ScanRequest, _: str = Depends(get_current_user)):
    r = runtime()
    if not r.account:
        raise HTTPException(409, "用户账号会话尚未就绪")
    ids = payload.chat_ids or r.chat_ids
    if any(c not in r.chat_ids for c in ids):
        raise HTTPException(400, "包含非管理群组")
    try:
        return {"job_ids": [r.submit(c, payload.incremental, payload.dry_run, payload.operation_scope, payload.limit) for c in ids]}
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get('/jobs/{job_id}/preview')
async def preview(job_id: str, after_key: str = '', limit: int = 100, _: str = Depends(get_current_user)):
    r = runtime()
    job = r.db.get_job(job_id)
    if not job or job['task_type'] != 'source_cleanup':
        raise HTTPException(404, '清洗任务不存在')
    if not 1 <= limit <= 500:
        raise HTTPException(400, '分页数量必须为1–500')
    rows = [dict(row) for row in r.db._conn.execute(
        'SELECT * FROM source_cleanup_previews WHERE job_id=? AND source_key>? ORDER BY source_key LIMIT ?',
        (job_id, after_key, limit))]
    return {'items': rows, 'next_key': rows[-1]['source_key'] if rows else after_key, 'has_more': len(rows) == limit}


@router.post("/jobs/{job_id}")
async def control(
    job_id: str, payload: ControlRequest, _: str = Depends(get_current_user)
):
    try:
        runtime().control(job_id, payload.operation)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    return {"success": True}


@router.post("/pause")
async def pause(_: str = Depends(get_current_user)):
    runtime()._paused = True
    runtime().store.defer_scope("pause:source_cleanup", 253402300799)
    return {"success": True}


@router.post('/inspect/{chat_id}/{message_id}')
async def inspect(chat_id: int, message_id: int, _: str = Depends(get_current_user)):
    if message_id < 1:
        raise HTTPException(400, '消息ID必须为正数')
    try:
        return await runtime().inspect_message(chat_id, message_id)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/resume")
async def resume(_: str = Depends(get_current_user)):
    runtime()._paused = False
    with runtime().db._conn:
        runtime().db._conn.execute(
            "DELETE FROM source_cleanup_schedule WHERE scope='pause:source_cleanup'"
        )
    return {"success": True}


@router.post("/actions/{action_id}/retry")
async def retry(action_id: int, _: str = Depends(get_current_user)):
    r = runtime()
    try:
        row = r.store.get(action_id)
    except TypeError:
        raise HTTPException(404, "动作不存在")
    if row["account_id"] != r.account:
        raise HTTPException(409, "动作属于另一账号")
    if row["state"] not in {"blocked", "review"}:
        raise HTTPException(409, "动作并非待重试状态")
    # Retain the exact original random IDs. Never invent a new copy on retry.
    targets = r.store.recovered_targets(action_id)
    state = (
        "copied"
        if targets and all(targets) and row["operation"] in {'copy', 'tag'}
        else row["resume_state"]
    )
    if state == "copied":
        r.store.copied(action_id, targets)
    r.store.update(action_id, state=state, next_run_at=0, attempts=0, last_error="")
    return {"success": True}
