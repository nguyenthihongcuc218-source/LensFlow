from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[3]
DATA_DIR = PROJECT_ROOT / "data"
ACTION_DB_PATH = DATA_DIR / "action_index.db"
ACTION_FRAMES_DIR = PROJECT_ROOT / "work" / "action_frames"
CONTINUITY_REPORTS_DIR = PROJECT_ROOT / "work" / "continuity_reports"

ANALYSIS_VERSION = 1


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    ACTION_FRAMES_DIR.mkdir(parents=True, exist_ok=True)
    CONTINUITY_REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(ACTION_DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS action_index_entries (
                material_id INTEGER PRIMARY KEY,
                file_signature TEXT NOT NULL,
                analysis_version INTEGER NOT NULL DEFAULT 1,
                data_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS action_index_failures (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                material_id INTEGER,
                path TEXT NOT NULL,
                reason TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_action_signature
                ON action_index_entries(file_signature);
            CREATE INDEX IF NOT EXISTS idx_action_failures_material
                ON action_index_failures(material_id);
            """
        )


def get_action_index(material_id: int) -> dict[str, Any] | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM action_index_entries WHERE material_id = ?",
            (int(material_id),),
        ).fetchone()
    if not row:
        return None
    data = json.loads(row["data_json"])
    data["material_id"] = int(row["material_id"])
    data["file_signature"] = row["file_signature"]
    data["analysis_version"] = int(row["analysis_version"])
    return data


def upsert_action_index(material_id: int, file_signature: str, data: dict[str, Any]) -> None:
    stamp = now_iso()
    payload = {**data, "material_id": int(material_id), "file_signature": file_signature}
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO action_index_entries
                (material_id, file_signature, analysis_version, data_json, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(material_id) DO UPDATE SET
                file_signature = excluded.file_signature,
                analysis_version = excluded.analysis_version,
                data_json = excluded.data_json,
                updated_at = excluded.updated_at
            """,
            (
                int(material_id),
                file_signature,
                ANALYSIS_VERSION,
                json.dumps(payload, ensure_ascii=False),
                stamp,
                stamp,
            ),
        )


def delete_action_index(material_id: int) -> None:
    with connect() as conn:
        conn.execute(
            "DELETE FROM action_index_entries WHERE material_id = ?",
            (int(material_id),),
        )


def record_failure(material_id: int | None, path: str, reason: str) -> None:
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO action_index_failures (material_id, path, reason, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (material_id, path, reason[:500], now_iso()),
        )


def list_failures(limit: int = 100) -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT id, material_id, path, reason, created_at
            FROM action_index_failures
            ORDER BY id DESC
            LIMIT ?
            """,
            (max(1, int(limit)),),
        ).fetchall()
    return [dict(row) for row in rows]


def clear_failures() -> int:
    with connect() as conn:
        cur = conn.execute("DELETE FROM action_index_failures")
        return int(cur.rowcount or 0)


def count_indexed() -> int:
    with connect() as conn:
        row = conn.execute("SELECT COUNT(*) AS c FROM action_index_entries").fetchone()
    return int(row["c"] if row else 0)


def list_stale_material_ids(valid_ids: set[int]) -> list[int]:
    with connect() as conn:
        rows = conn.execute("SELECT material_id FROM action_index_entries").fetchall()
    return [int(row["material_id"]) for row in rows if int(row["material_id"]) not in valid_ids]


def purge_stale_entries(valid_ids: set[int]) -> int:
    stale = list_stale_material_ids(valid_ids)
    if not stale:
        return 0
    with connect() as conn:
        conn.executemany(
            "DELETE FROM action_index_entries WHERE material_id = ?",
            [(mid,) for mid in stale],
        )
    return len(stale)