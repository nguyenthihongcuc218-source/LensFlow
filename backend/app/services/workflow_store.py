"""自动化工作流的任务持久化（独立 SQLite，WAL 模式，重启不丢任务）。"""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DB_PATH = PROJECT_ROOT / "data" / "workflow.db"

# 状态机：queued → running → (needs_review →) done / failed / cancelled / interrupted
ACTIVE_STATUSES = ("queued", "running")
FINAL_STATUSES = ("done", "failed", "cancelled")

_write_lock = threading.Lock()


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(DB_PATH, timeout=30)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        with conn:  # 自动 commit / rollback
            yield conn


def init_db() -> None:
    with connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS workflow_jobs (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'api',
                status TEXT NOT NULL,
                stage TEXT NOT NULL DEFAULT '',
                progress INTEGER NOT NULL DEFAULT 0,
                message TEXT NOT NULL DEFAULT '',
                config_json TEXT NOT NULL,
                result_json TEXT NOT NULL DEFAULT '{}',
                error TEXT NOT NULL DEFAULT '',
                cancel_requested INTEGER NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_workflow_jobs_status ON workflow_jobs(status);
            CREATE TABLE IF NOT EXISTS workflow_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL,
                level TEXT NOT NULL,
                stage TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_workflow_logs_job ON workflow_logs(job_id);
            """
        )


def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if not row:
        return None
    item = dict(row)
    item["config"] = json.loads(item.pop("config_json") or "{}")
    item["result"] = json.loads(item.pop("result_json") or "{}")
    item["cancel_requested"] = bool(item["cancel_requested"])
    return item


def create_job(name: str, config: dict[str, Any], source: str = "api") -> str:
    job_id = uuid.uuid4().hex[:12]
    stamp = now_iso()
    with _write_lock, connect() as conn:
        conn.execute(
            """
            INSERT INTO workflow_jobs (id, name, source, status, stage, message, config_json, created_at, updated_at)
            VALUES (?, ?, ?, 'queued', 'queued', '排队中', ?, ?, ?)
            """,
            (job_id, name, source, json.dumps(config, ensure_ascii=False), stamp, stamp),
        )
    add_log(job_id, "info", "queued", f"任务已创建（来源：{source}）")
    return job_id


def update_job(job_id: str, **fields: Any) -> None:
    if not fields:
        return
    if "result" in fields:
        fields["result_json"] = json.dumps(fields.pop("result"), ensure_ascii=False)
    if "config" in fields:
        fields["config_json"] = json.dumps(fields.pop("config"), ensure_ascii=False)
    fields["updated_at"] = now_iso()
    columns = ", ".join(f"{key} = ?" for key in fields)
    with _write_lock, connect() as conn:
        conn.execute(f"UPDATE workflow_jobs SET {columns} WHERE id = ?", (*fields.values(), job_id))


def get_job(job_id: str, with_logs: bool = False) -> dict[str, Any] | None:
    with connect() as conn:
        job = _row(conn.execute("SELECT * FROM workflow_jobs WHERE id = ?", (job_id,)).fetchone())
        if job and with_logs:
            job["logs"] = [
                dict(r)
                for r in conn.execute(
                    "SELECT level, stage, message, created_at FROM workflow_logs WHERE job_id = ? ORDER BY id",
                    (job_id,),
                ).fetchall()
            ]
    return job


def list_jobs(limit: int = 50, status: str | None = None) -> list[dict[str, Any]]:
    sql = "SELECT * FROM workflow_jobs"
    args: list[Any] = []
    if status:
        sql += " WHERE status = ?"
        args.append(status)
    sql += " ORDER BY created_at DESC LIMIT ?"
    args.append(limit)
    with connect() as conn:
        return [_row(r) for r in conn.execute(sql, args).fetchall()]  # type: ignore[misc]


def claim_next_job() -> dict[str, Any] | None:
    """原子地取出最早的一个 queued 任务并标记为 running。"""
    with _write_lock, connect() as conn:
        row = conn.execute(
            "SELECT id FROM workflow_jobs WHERE status = 'queued' ORDER BY created_at LIMIT 1"
        ).fetchone()
        if not row:
            return None
        stamp = now_iso()
        conn.execute(
            """
            UPDATE workflow_jobs
            SET status = 'running', attempts = attempts + 1, started_at = COALESCE(started_at, ?), updated_at = ?
            WHERE id = ?
            """,
            (stamp, stamp, row["id"]),
        )
        return _row(conn.execute("SELECT * FROM workflow_jobs WHERE id = ?", (row["id"],)).fetchone())


def is_cancel_requested(job_id: str) -> bool:
    with connect() as conn:
        row = conn.execute("SELECT cancel_requested FROM workflow_jobs WHERE id = ?", (job_id,)).fetchone()
    return bool(row and row["cancel_requested"])


def mark_interrupted_on_startup() -> int:
    """服务重启时，之前 running 的任务不可能还在跑，标记为 interrupted，可一键重试。"""
    with _write_lock, connect() as conn:
        cursor = conn.execute(
            "UPDATE workflow_jobs SET status = 'interrupted', message = '服务重启导致中断，可重试', updated_at = ? "
            "WHERE status = 'running'",
            (now_iso(),),
        )
        return cursor.rowcount


def add_log(job_id: str, level: str, stage: str, message: str) -> None:
    with _write_lock, connect() as conn:
        conn.execute(
            "INSERT INTO workflow_logs (job_id, level, stage, message, created_at) VALUES (?, ?, ?, ?, ?)",
            (job_id, level, stage, message[:4000], now_iso()),
        )


def claim_job(job_id: str) -> bool:
    """把指定的 queued 任务标记为 running；被别的进程抢先领走则返回 False。"""
    stamp = now_iso()
    with _write_lock, connect() as conn:
        cursor = conn.execute(
            "UPDATE workflow_jobs SET status = 'running', attempts = attempts + 1, "
            "started_at = COALESCE(started_at, ?), updated_at = ? WHERE id = ? AND status = 'queued'",
            (stamp, stamp, job_id),
        )
        return cursor.rowcount == 1
