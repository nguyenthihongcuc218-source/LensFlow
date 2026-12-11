"""监听文件夹：把台词文件丢进 inbox，自动排队出片。

支持的投递格式：
- 台词.txt          一个文件 = 一条台词，文件名作为标题，其余用 workflow_defaults.json 的默认配置
- 任务.json         完整的 WorkflowConfig（可只写想覆盖的字段）
- 某个子文件夹/      文件夹里多个 .txt（多条台词一次出片）+ 可选 job.json（覆盖配置）

处理流程：inbox → processing（已提交）→ done / failed（任务结束后归档，并写入 *.result.json）
"""
from __future__ import annotations

import json
import logging
import shutil
import threading
import time
from pathlib import Path
from typing import Any

from . import workflow
from . import workflow_store as store

logger = logging.getLogger("workflow.watcher")

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_INBOX = PROJECT_ROOT / "inbox"

_state: dict[str, Any] = {"running": False, "inbox": "", "submitted": 0, "last_scan": None, "last_error": ""}
_stop = threading.Event()
_thread: threading.Thread | None = None
_lock = threading.Lock()


def _dirs(inbox: Path) -> dict[str, Path]:
    dirs = {name: inbox / f"_{name}" for name in ("processing", "done", "failed")}
    inbox.mkdir(parents=True, exist_ok=True)
    for d in dirs.values():
        d.mkdir(parents=True, exist_ok=True)
    return dirs


def _read_text(path: Path) -> str:
    for enc in ("utf-8-sig", "gbk"):
        try:
            return path.read_text(encoding=enc).strip()
        except UnicodeDecodeError:
            continue
    return path.read_text(encoding="utf-8", errors="ignore").strip()


def _is_stable(path: Path, seconds: float = 3.0) -> bool:
    """文件/文件夹最近几秒没有被修改，才认为拷贝完成。"""
    newest = path.stat().st_mtime
    if path.is_dir():
        for child in path.rglob("*"):
            newest = max(newest, child.stat().st_mtime)
    return time.time() - newest >= seconds


def build_job_from_item(item: Path) -> dict[str, Any]:
    if item.is_file() and item.suffix.lower() == ".txt":
        return {"name": item.stem, "scripts": [{"title": item.stem, "script_text": _read_text(item)}]}
    if item.is_file() and item.suffix.lower() == ".json":
        data = json.loads(_read_text(item))
        data.setdefault("name", item.stem)
        return data
    if item.is_dir():
        job_file = item / "job.json"
        data: dict[str, Any] = json.loads(_read_text(job_file)) if job_file.exists() else {}
        data.setdefault("name", item.name)
        if not data.get("scripts"):
            data["scripts"] = [
                {"title": txt.stem, "script_text": _read_text(txt)}
                for txt in sorted(item.glob("*.txt"))
                if _read_text(txt)
            ]
        return data
    raise ValueError(f"不支持的投递文件：{item.name}")


def scan_once(inbox: Path) -> list[str]:
    dirs = _dirs(inbox)
    submitted: list[str] = []
    for item in sorted(inbox.iterdir()):
        if item.name.startswith(("_", ".", "~")):
            continue
        if item.is_file() and item.suffix.lower() not in (".txt", ".json"):
            continue
        if not _is_stable(item):
            continue
        target = dirs["processing"] / item.name
        try:
            raw = build_job_from_item(item)
            job_id = workflow.submit(raw, source=f"watch:{item.name}")
            shutil.move(str(item), str(target))
            (dirs["processing"] / f"{item.name}.job").write_text(job_id, encoding="utf-8")
            submitted.append(job_id)
            logger.info("inbox 提交任务 %s ← %s", job_id, item.name)
        except Exception as exc:  # noqa: BLE001
            logger.exception("inbox 投递失败：%s", item)
            failed_target = dirs["failed"] / item.name
            shutil.move(str(item), str(failed_target))
            (dirs["failed"] / f"{item.name}.error.txt").write_text(str(exc), encoding="utf-8")
    _archive_finished(dirs)
    return submitted


def _archive_finished(dirs: dict[str, Path]) -> None:
    """processing 里已结束的任务，按结果移到 done / failed。"""
    for marker in dirs["processing"].glob("*.job"):
        job_id = marker.read_text(encoding="utf-8").strip()
        job = store.get_job(job_id)
        if not job or job["status"] not in (*store.FINAL_STATUSES,):
            continue
        dest = dirs["done"] if job["status"] == "done" else dirs["failed"]
        source_name = marker.name[: -len(".job")]
        source = dirs["processing"] / source_name
        if source.exists():
            shutil.move(str(source), str(dest / source_name))
        (dest / f"{source_name}.result.json").write_text(
            json.dumps(
                {"job_id": job_id, "status": job["status"], "message": job["message"], "result": job["result"]},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        marker.unlink(missing_ok=True)


def _loop(inbox: Path, interval: float) -> None:
    while not _stop.is_set():
        try:
            ids = scan_once(inbox)
            _state["submitted"] += len(ids)
            _state["last_scan"] = store.now_iso()
            _state["last_error"] = ""
        except Exception as exc:  # noqa: BLE001
            logger.exception("inbox 扫描失败")
            _state["last_error"] = str(exc)
        _stop.wait(interval)
    _state["running"] = False


def start(inbox: str = "", interval: float = 10.0) -> dict[str, Any]:
    global _thread
    with _lock:
        if _thread and _thread.is_alive():
            return status()
        path = Path(inbox).expanduser() if inbox else DEFAULT_INBOX
        _dirs(path)
        _stop.clear()
        _state.update(running=True, inbox=str(path), interval=interval)
        _thread = threading.Thread(target=_loop, args=(path, interval), name="workflow-watcher", daemon=True)
        _thread.start()
        logger.info("开始监听 %s", path)
        return status()


def stop() -> dict[str, Any]:
    _stop.set()
    _state["running"] = False
    return status()


def status() -> dict[str, Any]:
    return dict(_state)
