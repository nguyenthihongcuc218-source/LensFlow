from __future__ import annotations

import threading
import time
import uuid
from datetime import datetime
from typing import Any

from . import renderer, storage


_tasks: dict[str, dict[str, Any]] = {}
_lock = threading.Lock()
_semaphore = threading.Semaphore(2)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def create_task(
    storyboard_id: int,
    output_name: str,
    width: int,
    height: int,
    fps: int,
    audio_settings: dict[str, Any],
    subtitle_settings: dict[str, Any],
    storyboard_data: dict[str, Any],
    output_dir: str = "",
) -> str:
    task_id = uuid.uuid4().hex[:12]
    task = {
        "task_id": task_id,
        "storyboard_id": storyboard_id,
        "output_name": output_name,
        "status": "queued",
        "progress": 0,
        "message": "排队中",
        "report": None,
        "error": None,
        "created_at": _now(),
        "updated_at": _now(),
        "params": {
            "width": width,
            "height": height,
            "fps": fps,
            "audio_settings": audio_settings,
            "subtitle_settings": subtitle_settings,
            "output_dir": output_dir,
        },
        "storyboard_data": storyboard_data,
    }
    with _lock:
        _tasks[task_id] = task
    thread = threading.Thread(target=_run_task, args=(task_id,), daemon=True)
    thread.start()
    return task_id


def _run_task(task_id: str) -> None:
    with _lock:
        task = _tasks.get(task_id)
        if not task:
            return
        if task["status"] == "cancelled":
            return
        task["status"] = "running"
        task["message"] = "渲染中"
        task["updated_at"] = _now()

    with _semaphore:
        try:
            report = renderer.render_storyboard(
                storyboard=task["storyboard_data"],
                output_name=task["output_name"],
                output_dir=task["params"].get("output_dir", ""),
                width=task["params"]["width"],
                height=task["params"]["height"],
                fps=task["params"]["fps"],
                audio_settings=task["params"]["audio_settings"],
                subtitle_settings=task["params"]["subtitle_settings"],
            )
            with _lock:
                task["status"] = "done"
                task["progress"] = 100
                task["message"] = "渲染完成"
                task["report"] = report
                task["updated_at"] = _now()
            storage.save_render(task["storyboard_id"], report["output_path"], "done", report)
        except Exception as exc:
            with _lock:
                task["status"] = "failed"
                task["error"] = str(exc)
                task["message"] = f"渲染失败：{exc}"
                task["updated_at"] = _now()
            storage.save_render(task["storyboard_id"], "", "failed", {"error": str(exc)})


def get_task(task_id: str) -> dict[str, Any] | None:
    with _lock:
        task = _tasks.get(task_id)
        if not task:
            return None
        return {
            "task_id": task["task_id"],
            "storyboard_id": task["storyboard_id"],
            "output_name": task["output_name"],
            "status": task["status"],
            "progress": task["progress"],
            "message": task["message"],
            "report": task["report"],
            "error": task["error"],
            "created_at": task["created_at"],
            "updated_at": task["updated_at"],
        }


def list_tasks() -> list[dict[str, Any]]:
    with _lock:
        items = sorted(_tasks.values(), key=lambda t: t["created_at"], reverse=True)
        return [
            {
                "task_id": t["task_id"],
                "storyboard_id": t["storyboard_id"],
                "output_name": t["output_name"],
                "status": t["status"],
                "progress": t["progress"],
                "message": t["message"],
                "error": t["error"],
                "created_at": t["created_at"],
                "updated_at": t["updated_at"],
            }
            for t in items
        ]


def cancel_task(task_id: str) -> None:
    with _lock:
        task = _tasks.get(task_id)
        if task and task["status"] in ("queued", "running"):
            task["status"] = "cancelled"
            task["message"] = "已取消"
            task["updated_at"] = _now()


def cleanup_old_tasks(max_count: int = 50) -> None:
    with _lock:
        if len(_tasks) <= max_count:
            return
        items = sorted(_tasks.items(), key=lambda x: x[1]["created_at"])
        while len(_tasks) > max_count:
            tid, task = items.pop(0)
            if task["status"] in ("done", "failed", "cancelled"):
                _tasks.pop(tid, None)
