"""自动化工作流 API。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ValidationError

from ..services import watcher, workflow
from ..services import workflow_store as store

router = APIRouter(prefix="/api/workflow", tags=["workflow"])


class WatchRequest(BaseModel):
    inbox: str = ""
    interval: float = 10.0


@router.get("/defaults")
def get_defaults() -> dict[str, Any]:
    return workflow.load_defaults()


@router.post("/run")
def run_workflow(payload: dict[str, Any]) -> dict[str, Any]:
    """提交一个一键出片任务，立即返回 job_id，后台执行。"""
    try:
        job_id = workflow.submit(payload, source="api")
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors()) from exc
    return {"job_id": job_id, "status": "queued"}


@router.get("/jobs")
def list_jobs(limit: int = 50, status: str | None = None) -> dict[str, Any]:
    jobs = store.list_jobs(limit=limit, status=status)
    for job in jobs:
        job.pop("config", None)
    return {"jobs": jobs}


@router.get("/jobs/{job_id}")
def get_job(job_id: str) -> dict[str, Any]:
    job = store.get_job(job_id, with_logs=True)
    if not job:
        raise HTTPException(status_code=404, detail="任务不存在")
    return job


@router.post("/jobs/{job_id}/cancel")
def cancel_job(job_id: str) -> dict[str, Any]:
    if not workflow.cancel(job_id):
        raise HTTPException(status_code=404, detail="任务不存在")
    return {"ok": True}


@router.post("/jobs/{job_id}/retry")
def retry_job(job_id: str) -> dict[str, Any]:
    if not workflow.retry(job_id):
        raise HTTPException(status_code=400, detail="只有失败、中断或已取消的任务可以重试")
    return {"ok": True}


@router.post("/jobs/{job_id}/approve")
def approve_job(job_id: str) -> dict[str, Any]:
    if not workflow.approve(job_id):
        raise HTTPException(status_code=400, detail="只有等待确认的任务可以确认")
    return {"ok": True}


@router.get("/watch")
def watch_status() -> dict[str, Any]:
    return watcher.status()


@router.post("/watch/start")
def watch_start(payload: WatchRequest) -> dict[str, Any]:
    try:
        return watcher.start(payload.inbox, payload.interval)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/watch/stop")
def watch_stop() -> dict[str, Any]:
    return watcher.stop()
