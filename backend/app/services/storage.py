from __future__ import annotations

import json
import hashlib
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[3]
DATA_DIR = PROJECT_ROOT / "data"
DB_PATH = DATA_DIR / "app.db"


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS materials (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                root TEXT NOT NULL,
                path TEXT NOT NULL UNIQUE,
                filename TEXT NOT NULL,
                folder TEXT NOT NULL,
                extension TEXT NOT NULL,
                duration REAL NOT NULL DEFAULT 0,
                width INTEGER NOT NULL DEFAULT 0,
                height INTEGER NOT NULL DEFAULT 0,
                fps REAL NOT NULL DEFAULT 0,
                has_audio INTEGER NOT NULL DEFAULT 0,
                tags_json TEXT NOT NULL DEFAULT '[]',
                thumbnail_path TEXT,
                vision_desc TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS storyboards (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                duration_seconds INTEGER NOT NULL,
                script_text TEXT NOT NULL,
                data_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS renders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                storyboard_id INTEGER,
                output_path TEXT NOT NULL,
                status TEXT NOT NULL,
                report_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS visual_mapping (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                video_path TEXT NOT NULL,
                script_line TEXT NOT NULL,
                visual_tags_json TEXT NOT NULL DEFAULT '[]',
                start_sec REAL,
                end_sec REAL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS learn_tasks (
                task_id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                total INTEGER NOT NULL DEFAULT 0,
                done INTEGER NOT NULL DEFAULT 0,
                failed INTEGER NOT NULL DEFAULT 0,
                skipped INTEGER NOT NULL DEFAULT 0,
                current_video TEXT,
                message TEXT,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                cancel_flag INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS material_embeddings (
                material_id INTEGER PRIMARY KEY,
                embedding_json TEXT NOT NULL,
                desc_text TEXT NOT NULL,
                dim INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS match_feedback (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                storyboard_id INTEGER,
                segment_id INTEGER,
                script_line TEXT NOT NULL,
                accepted_material_id INTEGER NOT NULL,
                rejected_material_ids_json TEXT NOT NULL DEFAULT '[]',
                reason TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS matching_cache (
                namespace TEXT NOT NULL,
                cache_key TEXT NOT NULL,
                value_json TEXT NOT NULL,
                hits INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                last_used_at TEXT NOT NULL,
                PRIMARY KEY (namespace, cache_key)
            );
            """
        )
        _ensure_material_columns(conn)
        _ensure_learn_task_indexes(conn)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_feedback_line ON match_feedback(script_line)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_feedback_asset ON match_feedback(accepted_material_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_matching_cache_used ON matching_cache(namespace, last_used_at)"
        )


def _ensure_learn_task_indexes(conn: sqlite3.Connection) -> None:
    """给老库补充索引，加速按 video_path 查重和任务查询。"""
    indexes = {row["name"] for row in conn.execute("PRAGMA index_list(visual_mapping)").fetchall()}
    if "idx_vm_video_path" not in indexes:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_vm_video_path ON visual_mapping(video_path)")
    # 老库补充画面描述 + embedding 字段（用于语义匹配，替代纯标签碰撞）
    vm_cols = {row["name"] for row in conn.execute("PRAGMA table_info(visual_mapping)").fetchall()}
    if "visual_desc" not in vm_cols:
        conn.execute("ALTER TABLE visual_mapping ADD COLUMN visual_desc TEXT")
    if "desc_embedding_json" not in vm_cols:
        conn.execute("ALTER TABLE visual_mapping ADD COLUMN desc_embedding_json TEXT")


def _ensure_material_columns(conn: sqlite3.Connection) -> None:
    """给老库补充子 clip、结构化视觉分析和人工确认字段。"""
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(materials)").fetchall()}
    if "source_path" not in cols:
        conn.execute("ALTER TABLE materials ADD COLUMN source_path TEXT")
    if "clip_start" not in cols:
        conn.execute("ALTER TABLE materials ADD COLUMN clip_start REAL")
    if "clip_end" not in cols:
        conn.execute("ALTER TABLE materials ADD COLUMN clip_end REAL")
    if "file_signature" not in cols:
        conn.execute("ALTER TABLE materials ADD COLUMN file_signature TEXT")
    if "vision_data_json" not in cols:
        conn.execute("ALTER TABLE materials ADD COLUMN vision_data_json TEXT NOT NULL DEFAULT '{}'")
    if "human_tags_json" not in cols:
        conn.execute("ALTER TABLE materials ADD COLUMN human_tags_json TEXT NOT NULL DEFAULT '[]'")
    if "human_verified" not in cols:
        conn.execute("ALTER TABLE materials ADD COLUMN human_verified INTEGER NOT NULL DEFAULT 0")
    if "quality_score" not in cols:
        conn.execute("ALTER TABLE materials ADD COLUMN quality_score REAL NOT NULL DEFAULT 0")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_materials_root ON materials(root)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_materials_updated_at ON materials(updated_at)")


def row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    if "tags_json" in data:
        data["tags"] = json.loads(data.pop("tags_json") or "[]")
    if "vision_data_json" in data:
        data["vision_data"] = json.loads(data.pop("vision_data_json") or "{}")
    if "human_tags_json" in data:
        data["human_tags"] = json.loads(data.pop("human_tags_json") or "[]")
    if "data_json" in data:
        data["data"] = json.loads(data.pop("data_json") or "{}")
    if "report_json" in data:
        data["report"] = json.loads(data.pop("report_json") or "{}")
    return data


def matching_cache_key(payload: Any) -> str:
    """为不含密钥的匹配输入生成稳定摘要。"""
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def get_matching_cache(namespace: str, cache_key: str) -> Any | None:
    """读取本地匹配缓存；损坏条目自动忽略。"""
    with connect() as conn:
        row = conn.execute(
            "SELECT value_json FROM matching_cache WHERE namespace = ? AND cache_key = ?",
            (namespace, cache_key),
        ).fetchone()
        if not row:
            return None
        conn.execute(
            """
            UPDATE matching_cache
            SET hits = hits + 1, last_used_at = ?
            WHERE namespace = ? AND cache_key = ?
            """,
            (now_iso(), namespace, cache_key),
        )
    try:
        return json.loads(row["value_json"])
    except (TypeError, ValueError, json.JSONDecodeError):
        return None


def get_matching_cache_many(namespace: str, cache_keys: list[str]) -> dict[str, Any]:
    """一次读取多句缓存，避免逐句反复打开数据库。"""
    keys = list(dict.fromkeys(str(key) for key in cache_keys if str(key)))
    if not keys:
        return {}
    placeholders = ",".join("?" for _ in keys)
    with connect() as conn:
        rows = conn.execute(
            f"""
            SELECT cache_key, value_json FROM matching_cache
            WHERE namespace = ? AND cache_key IN ({placeholders})
            """,
            [namespace, *keys],
        ).fetchall()
        stamp = now_iso()
        conn.executemany(
            """
            UPDATE matching_cache SET hits = hits + 1, last_used_at = ?
            WHERE namespace = ? AND cache_key = ?
            """,
            [(stamp, namespace, row["cache_key"]) for row in rows],
        )
    result: dict[str, Any] = {}
    for row in rows:
        try:
            result[row["cache_key"]] = json.loads(row["value_json"])
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
    return result


def save_matching_cache(namespace: str, cache_key: str, value: Any) -> None:
    """只在结果通过业务校验后写入；每类最多保留最近 2000 项。"""
    stamp = now_iso()
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO matching_cache (
                namespace, cache_key, value_json, hits, created_at, last_used_at
            ) VALUES (?, ?, ?, 0, ?, ?)
            ON CONFLICT(namespace, cache_key) DO UPDATE SET
                value_json = excluded.value_json,
                last_used_at = excluded.last_used_at
            """,
            (namespace, cache_key, json.dumps(value, ensure_ascii=False), stamp, stamp),
        )
        conn.execute(
            """
            DELETE FROM matching_cache
            WHERE namespace = ? AND cache_key NOT IN (
                SELECT cache_key FROM matching_cache
                WHERE namespace = ?
                ORDER BY last_used_at DESC
                LIMIT 2000
            )
            """,
            (namespace, namespace),
        )


def save_matching_cache_many(namespace: str, values: dict[str, Any]) -> None:
    if not values:
        return
    stamp = now_iso()
    rows = [
        (
            namespace,
            str(cache_key),
            json.dumps(value, ensure_ascii=False),
            stamp,
            stamp,
        )
        for cache_key, value in values.items()
    ]
    with connect() as conn:
        conn.executemany(
            """
            INSERT INTO matching_cache (
                namespace, cache_key, value_json, hits, created_at, last_used_at
            ) VALUES (?, ?, ?, 0, ?, ?)
            ON CONFLICT(namespace, cache_key) DO UPDATE SET
                value_json = excluded.value_json,
                last_used_at = excluded.last_used_at
            """,
            rows,
        )
        conn.execute(
            """
            DELETE FROM matching_cache
            WHERE namespace = ? AND cache_key NOT IN (
                SELECT cache_key FROM matching_cache
                WHERE namespace = ?
                ORDER BY last_used_at DESC
                LIMIT 2000
            )
            """,
            (namespace, namespace),
        )


def matching_knowledge_revision() -> dict[str, Any]:
    """人工反馈或参考成片变化时，使逐句文件夹缓存自动失效。"""
    with connect() as conn:
        feedback = conn.execute(
            "SELECT COUNT(*) AS n, MAX(created_at) AS latest FROM match_feedback"
        ).fetchone()
        references = conn.execute(
            "SELECT COUNT(*) AS n, MAX(created_at) AS latest FROM visual_mapping"
        ).fetchone()
    return {
        "feedback_count": int(feedback["n"] or 0),
        "feedback_latest": str(feedback["latest"] or ""),
        "reference_count": int(references["n"] or 0),
        "reference_latest": str(references["latest"] or ""),
    }


def _material_payload(material: dict[str, Any], stamp: str) -> dict[str, Any]:
    payload = {
        **material,
        "tags_json": json.dumps(material.get("tags", []), ensure_ascii=False),
        "vision_data_json": json.dumps(material.get("vision_data", {}), ensure_ascii=False),
        "human_tags_json": json.dumps(material.get("human_tags", []), ensure_ascii=False),
        "created_at": stamp,
        "updated_at": stamp,
    }
    payload.setdefault("source_path", None)
    payload.setdefault("clip_start", None)
    payload.setdefault("clip_end", None)
    payload.setdefault("file_signature", None)
    payload.setdefault("human_verified", 0)
    payload.setdefault("quality_score", 0)
    payload.setdefault("vision_desc", "")
    return payload


def upsert_material(material: dict[str, Any]) -> int:
    payload = _material_payload(material, now_iso())
    with connect() as conn:
        existing = conn.execute(
            "SELECT id, created_at FROM materials WHERE path = ?", (payload["path"],)
        ).fetchone()
        if existing:
            payload["created_at"] = existing["created_at"]
            conn.execute(
                """
                UPDATE materials
                SET root = :root,
                    filename = :filename,
                    folder = :folder,
                    extension = :extension,
                    duration = :duration,
                    width = :width,
                    height = :height,
                    fps = :fps,
                    has_audio = :has_audio,
                    tags_json = :tags_json,
                    thumbnail_path = :thumbnail_path,
                    source_path = :source_path,
                    clip_start = :clip_start,
                    clip_end = :clip_end,
                    file_signature = :file_signature,
                    vision_desc = :vision_desc,
                    vision_data_json = :vision_data_json,
                    human_tags_json = :human_tags_json,
                    human_verified = :human_verified,
                    quality_score = :quality_score,
                    updated_at = :updated_at
                WHERE path = :path
                """,
                payload,
            )
            return int(existing["id"])
        cursor = conn.execute(
            """
            INSERT INTO materials (
                root, path, filename, folder, extension, duration, width, height,
                fps, has_audio, tags_json, thumbnail_path, source_path, clip_start,
                clip_end, file_signature, vision_desc, created_at, updated_at
                , vision_data_json, human_tags_json, human_verified, quality_score
            )
            VALUES (
                :root, :path, :filename, :folder, :extension, :duration, :width,
                :height, :fps, :has_audio, :tags_json, :thumbnail_path, :source_path,
                :clip_start, :clip_end, :file_signature, :vision_desc, :created_at, :updated_at
                , :vision_data_json, :human_tags_json, :human_verified, :quality_score
            )
            """,
            payload,
        )
        return int(cursor.lastrowid)


_UPSERT_MATERIAL_SQL = """
INSERT INTO materials (
    root, path, filename, folder, extension, duration, width, height,
    fps, has_audio, tags_json, thumbnail_path, source_path, clip_start,
    clip_end, file_signature, vision_desc, created_at, updated_at,
    vision_data_json, human_tags_json, human_verified, quality_score
)
VALUES (
    :root, :path, :filename, :folder, :extension, :duration, :width,
    :height, :fps, :has_audio, :tags_json, :thumbnail_path, :source_path,
    :clip_start, :clip_end, :file_signature, :vision_desc, :created_at,
    :updated_at, :vision_data_json, :human_tags_json, :human_verified,
    :quality_score
)
ON CONFLICT(path) DO UPDATE SET
    root = excluded.root,
    filename = excluded.filename,
    folder = excluded.folder,
    extension = excluded.extension,
    duration = excluded.duration,
    width = excluded.width,
    height = excluded.height,
    fps = excluded.fps,
    has_audio = excluded.has_audio,
    tags_json = excluded.tags_json,
    thumbnail_path = excluded.thumbnail_path,
    source_path = excluded.source_path,
    clip_start = excluded.clip_start,
    clip_end = excluded.clip_end,
    file_signature = excluded.file_signature,
    vision_desc = excluded.vision_desc,
    vision_data_json = excluded.vision_data_json,
    human_tags_json = excluded.human_tags_json,
    human_verified = excluded.human_verified,
    quality_score = excluded.quality_score,
    updated_at = excluded.updated_at
"""


def upsert_materials_bulk(materials: list[dict[str, Any]]) -> int:
    """批量写入素材，扫描大量文件时避免每条记录反复打开 SQLite。"""
    if not materials:
        return 0
    stamp = now_iso()
    payloads = [_material_payload(material, stamp) for material in materials]
    with connect() as conn:
        conn.executemany(_UPSERT_MATERIAL_SQL, payloads)
    return len(payloads)


def get_material_signatures(root: str | None = None) -> dict[str, str]:
    """返回 {path: file_signature} 用于扫描时快速判断是否需要重新 ffprobe。"""
    with connect() as conn:
        if root:
            rows = conn.execute(
                "SELECT path, file_signature FROM materials WHERE root = ?",
                (str(Path(root).expanduser()),),
            ).fetchall()
        else:
            rows = conn.execute("SELECT path, file_signature FROM materials").fetchall()
    return {row["path"]: row["file_signature"] or "" for row in rows}


def update_vision_desc(material_id: int, desc: str) -> None:
    """更新素材的视觉描述（VLM 打标结果，仅存本地数据库）。"""
    with connect() as conn:
        conn.execute(
            "UPDATE materials SET vision_desc = ?, updated_at = ? WHERE id = ?",
            (desc, now_iso(), int(material_id)),
        )


def update_vision_analysis(material_id: int, desc: str, vision_data: dict[str, Any]) -> None:
    """原子保存 VLM 的自然语言描述和统一结构化结果。"""
    with connect() as conn:
        conn.execute(
            """
            UPDATE materials
            SET vision_desc = ?, vision_data_json = ?, updated_at = ?
            WHERE id = ?
            """,
            (desc, json.dumps(vision_data or {}, ensure_ascii=False), now_iso(), int(material_id)),
        )


def list_materials(
    limit: int = 200,
    tag: str | None = None,
    root: str | None = None,
) -> list[dict[str, Any]]:
    query = "SELECT * FROM materials"
    params: list[Any] = []
    conditions: list[str] = []
    if tag:
        conditions.append("tags_json LIKE ?")
        params.append(f"%{tag}%")
    if root:
        conditions.append("root = ?")
        params.append(str(Path(root).expanduser()))
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += " ORDER BY updated_at DESC LIMIT ?"
    params.append(limit)
    with connect() as conn:
        rows = conn.execute(query, params).fetchall()
    return [row_to_dict(row) for row in rows]


def delete_stale_materials(root: str, valid_source_paths: set[str]) -> int:
    """清理指定扫描根目录中已经不存在的本地索引；绝不删除源文件。"""
    normalized = {
        str(Path(path).expanduser()).casefold()
        for path in valid_source_paths
        if str(path).strip()
    }
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, path, source_path FROM materials WHERE root = ?",
            (str(Path(root).expanduser()),),
        ).fetchall()
        stale_ids = []
        for row in rows:
            path = str(row["path"] or "")
            source_path = str(row["source_path"] or "")
            if path.casefold() in normalized or source_path.casefold() in normalized:
                continue
            stale_ids.append(int(row["id"]))
        if not stale_ids:
            return 0
        placeholders = ",".join("?" for _ in stale_ids)
        conn.execute(
            f"DELETE FROM material_embeddings WHERE material_id IN ({placeholders})",
            stale_ids,
        )
        cursor = conn.execute(
            f"DELETE FROM materials WHERE id IN ({placeholders})",
            stale_ids,
        )
        return int(cursor.rowcount or 0)


def material_stats(
    tag: str | None = None,
    root: str | None = None,
) -> dict[str, Any]:
    query = """
        SELECT
            COUNT(*) AS total_count,
            COUNT(DISTINCT folder) AS folder_count,
            COALESCE(SUM(duration), 0) AS total_duration
        FROM materials
    """
    params: list[Any] = []
    conditions: list[str] = []
    if tag:
        conditions.append("tags_json LIKE ?")
        params.append(f"%{tag}%")
    if root:
        conditions.append("root = ?")
        params.append(str(Path(root).expanduser()))
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    with connect() as conn:
        row = conn.execute(query, params).fetchone()
    return {
        "total_count": int(row["total_count"] or 0) if row else 0,
        "folder_count": int(row["folder_count"] or 0) if row else 0,
        "total_duration": float(row["total_duration"] or 0) if row else 0.0,
    }


def get_material(material_id: int) -> dict[str, Any] | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM materials WHERE id = ?", (material_id,)).fetchone()
    return row_to_dict(row) if row else None


def delete_material(material_id: int) -> bool:
    """从素材库删除一条记录（不删源文件）。返回是否删除成功。"""
    with connect() as conn:
        cur = conn.execute("DELETE FROM materials WHERE id = ?", (material_id,))
        return int(cur.rowcount or 0) > 0


def update_material_path(material_id: int, new_path: str) -> bool:
    """更新素材记录的 path 字段（用于打标后切换到共享盘路径）。"""
    with connect() as conn:
        cur = conn.execute(
            "UPDATE materials SET path = ?, updated_at = ? WHERE id = ?",
            (new_path, now_iso(), material_id),
        )
        return int(cur.rowcount or 0) > 0


def clear_all_materials() -> int:
    """清空素材库所有记录（不删源文件），返回被删除的条目数。"""
    with connect() as conn:
        cur = conn.execute("DELETE FROM materials")
        return int(cur.rowcount or 0)


def all_tags() -> list[str]:
    tags: set[str] = set()
    with connect() as conn:
        rows = conn.execute("SELECT tags_json FROM materials").fetchall()
    for row in rows:
        tags.update(json.loads(row["tags_json"] or "[]"))
    return sorted(tags)


def save_storyboard(
    title: str, duration_seconds: int, script_text: str, data: dict[str, Any]
) -> int:
    stamp = now_iso()
    with connect() as conn:
        cursor = conn.execute(
            """
            INSERT INTO storyboards (
                title, duration_seconds, script_text, data_json, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                title,
                duration_seconds,
                script_text,
                json.dumps(data, ensure_ascii=False, indent=2),
                stamp,
                stamp,
            ),
        )
        return int(cursor.lastrowid)


def update_storyboard(storyboard_id: int, data: dict[str, Any]) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE storyboards SET data_json = ?, updated_at = ? WHERE id = ?",
            (json.dumps(data, ensure_ascii=False, indent=2), now_iso(), storyboard_id),
        )


def get_storyboard(storyboard_id: int) -> dict[str, Any] | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM storyboards WHERE id = ?", (storyboard_id,)).fetchone()
    return row_to_dict(row) if row else None


def get_latest_storyboard() -> dict[str, Any] | None:
    """返回最近更新的分镜，用于页面刷新后恢复当前项目。"""
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM storyboards ORDER BY updated_at DESC, id DESC LIMIT 1"
        ).fetchone()
    return row_to_dict(row) if row else None


def list_recent_storyboard_material_ids(limit: int = 8) -> list[int]:
    """返回最近分镜使用过的素材，供下一次匹配做软避让。"""
    with connect() as conn:
        rows = conn.execute(
            "SELECT data_json FROM storyboards ORDER BY updated_at DESC, id DESC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
    result: list[int] = []
    seen: set[int] = set()
    for row in rows:
        try:
            data = json.loads(row["data_json"] or "{}")
        except (TypeError, json.JSONDecodeError):
            continue
        for segment in data.get("segments") or []:
            values = [segment.get("selected_material_id"), *(segment.get("visual_material_ids") or [])]
            for value in values:
                material_id = int(value or 0)
                if material_id and material_id not in seen:
                    seen.add(material_id)
                    result.append(material_id)
    return result


def list_storyboards_by_batch(batch_id: str) -> list[dict[str, Any]]:
    """按批次恢复多文案审核队列，数据仍全部保存在本机数据库。"""
    if not str(batch_id or "").strip():
        return []
    with connect() as conn:
        try:
            rows = conn.execute(
                """
                SELECT * FROM storyboards
                WHERE json_extract(data_json, '$.batch_group.id') = ?
                ORDER BY CAST(json_extract(data_json, '$.batch_group.index') AS INTEGER), id
                """,
                (str(batch_id),),
            ).fetchall()
        except sqlite3.OperationalError:
            rows = conn.execute(
                "SELECT * FROM storyboards ORDER BY id DESC LIMIT 500"
            ).fetchall()
    results = [row_to_dict(row) for row in rows]
    return [
        row for row in results
        if str((row.get("data") or {}).get("batch_group", {}).get("id") or "") == str(batch_id)
    ]


def save_render(
    storyboard_id: int | None,
    output_path: str,
    status: str,
    report: dict[str, Any],
) -> int:
    stamp = now_iso()
    with connect() as conn:
        cursor = conn.execute(
            """
            INSERT INTO renders (
                storyboard_id, output_path, status, report_json, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                storyboard_id,
                output_path,
                status,
                json.dumps(report, ensure_ascii=False, indent=2),
                stamp,
                stamp,
            ),
        )
        return int(cursor.lastrowid)


# --------------------------------------------------------------------------- #
# 成片学习映射库（visual_mapping）
# --------------------------------------------------------------------------- #

def save_mapping(
    video_path: str,
    script_line: str,
    visual_tags: list[str],
    start: float | None,
    end: float | None,
    visual_desc: str = "",
    desc_embedding: list[float] | None = None,
) -> int:
    """插入一条「台词 → 画面标签+描述」映射。

    visual_desc: 视觉AI对画面的自然语言描述句（用于语义匹配）
    desc_embedding: 描述句的 embedding 向量（用于 cosine 检索）
    """
    stamp = now_iso()
    with connect() as conn:
        cursor = conn.execute(
            """
            INSERT INTO visual_mapping (
                video_path, script_line, visual_tags_json,
                start_sec, end_sec, created_at,
                visual_desc, desc_embedding_json
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                video_path,
                script_line,
                json.dumps(visual_tags or [], ensure_ascii=False),
                start,
                end,
                stamp,
                visual_desc or "",
                json.dumps(desc_embedding, ensure_ascii=False) if desc_embedding else "",
            ),
        )
        return int(cursor.lastrowid)


def _mapping_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    data["visual_tags"] = json.loads(data.pop("visual_tags_json") or "[]")
    if "start_sec" in data:
        data["start"] = data.pop("start_sec")
    if "end_sec" in data:
        data["end"] = data.pop("end_sec")
    # 解析 embedding（老数据可能没有）
    emb_raw = data.pop("desc_embedding_json", "") or ""
    data["desc_embedding"] = json.loads(emb_raw) if emb_raw else []
    data.setdefault("visual_desc", "")
    return data


def list_mappings(
    limit: int = 100,
    offset: int = 0,
    keyword: str | None = None,
    tag: str | None = None,
) -> list[dict[str, Any]]:
    """查询映射库。keyword 对 script_line 做模糊匹配，tag 对 visual_tags_json 做包含匹配。"""
    query = "SELECT * FROM visual_mapping"
    params: list[Any] = []
    conditions: list[str] = []
    if keyword:
        conditions.append("script_line LIKE ?")
        params.append(f"%{keyword}%")
    if tag:
        # visual_tags_json 是 JSON 数组字符串，用双引号包裹的标签做 LIKE 包含匹配
        conditions.append("visual_tags_json LIKE ?")
        params.append(f'%"{tag.replace(chr(34), chr(92)+chr(34))}"%')
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += " ORDER BY id DESC LIMIT ? OFFSET ?"
    params.extend((int(limit), int(offset)))
    with connect() as conn:
        rows = conn.execute(query, params).fetchall()
    return [_mapping_row_to_dict(row) for row in rows]


def count_mappings() -> int:
    """统计映射库条目总数。"""
    with connect() as conn:
        row = conn.execute("SELECT COUNT(*) AS n FROM visual_mapping").fetchone()
    return int(row["n"]) if row else 0


def clear_mappings() -> int:
    """清空映射库，返回被删除的条目数。"""
    with connect() as conn:
        cur = conn.execute("DELETE FROM visual_mapping")
        return int(cur.rowcount or 0)


def delete_mappings_for_video(video_path: str) -> int:
    """删除指定参考成片的映射，便于人工分析结果幂等重导入。"""
    with connect() as conn:
        cur = conn.execute(
            "DELETE FROM visual_mapping WHERE video_path = ?",
            (str(video_path),),
        )
        return int(cur.rowcount or 0)


def all_mapping_tags() -> dict[str, int]:
    """所有出现过的画面标签及频次：{tag: count}。"""
    counter: dict[str, int] = {}
    with connect() as conn:
        rows = conn.execute("SELECT visual_tags_json FROM visual_mapping").fetchall()
    for row in rows:
        for tag in json.loads(row["visual_tags_json"] or "[]"):
            tag = str(tag).strip()
            if tag:
                counter[tag] = counter.get(tag, 0) + 1
    return counter


def all_mapping_rows() -> list[dict[str, Any]]:
    """读取全部映射，供学习匹配模块做相似度检索使用。"""
    with connect() as conn:
        rows = conn.execute("SELECT * FROM visual_mapping").fetchall()
    return [_mapping_row_to_dict(row) for row in rows]


def is_video_learned(video_path: str) -> bool:
    """该成片视频是否已经在映射库里（已学过则跳过）。"""
    with connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM visual_mapping WHERE video_path = ? LIMIT 1",
            (video_path,),
        ).fetchone()
    return row is not None


def create_learn_task(task_id: str, total: int) -> None:
    """创建一条学习任务，状态为 running。若 task_id 已存在则重置进度（幂等）。"""
    stamp = now_iso()
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO learn_tasks
                (task_id, status, total, done, failed, skipped,
                 current_video, message, started_at, finished_at, cancel_flag)
            VALUES (?, 'running', ?, 0, 0, 0, NULL, NULL, ?, NULL, 0)
            ON CONFLICT(task_id) DO UPDATE SET
                status = 'running',
                total = excluded.total,
                done = 0,
                failed = 0,
                skipped = 0,
                current_video = NULL,
                message = NULL,
                started_at = excluded.started_at,
                finished_at = NULL,
                cancel_flag = 0
            """,
            (task_id, int(total), stamp),
        )


def update_learn_task(
    task_id: str,
    *,
    done: int | None = None,
    failed: int | None = None,
    skipped: int | None = None,
    current_video: str | None = None,
    message: str | None = None,
    status: str | None = None,
    finished_at: str | None = None,
    cancel_flag: int | None = None,
) -> None:
    """增量更新学习任务进度。仅传入的字段会被更新。"""
    sets: list[str] = []
    params: list[Any] = []
    if done is not None:
        sets.append("done = ?")
        params.append(int(done))
    if failed is not None:
        sets.append("failed = ?")
        params.append(int(failed))
    if skipped is not None:
        sets.append("skipped = ?")
        params.append(int(skipped))
    if current_video is not None:
        sets.append("current_video = ?")
        params.append(current_video)
    if message is not None:
        sets.append("message = ?")
        params.append(message)
    if status is not None:
        sets.append("status = ?")
        params.append(status)
    if finished_at is not None:
        sets.append("finished_at = ?")
        params.append(finished_at)
    if cancel_flag is not None:
        sets.append("cancel_flag = ?")
        params.append(int(cancel_flag))
    if not sets:
        return
    params.append(task_id)
    with connect() as conn:
        conn.execute(
            f"UPDATE learn_tasks SET {', '.join(sets)} WHERE task_id = ?",
            params,
        )


def get_learn_task(task_id: str) -> dict[str, Any] | None:
    """读取任务详情。"""
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM learn_tasks WHERE task_id = ?",
            (task_id,),
        ).fetchone()
    return dict(row) if row else None


def set_learn_task_cancel(task_id: str) -> None:
    """标记任务为取消（后台线程会读取 cancel_flag 主动退出）。"""
    with connect() as conn:
        conn.execute(
            "UPDATE learn_tasks SET cancel_flag = 1 WHERE task_id = ?",
            (task_id,),
        )


def is_learn_task_cancelled(task_id: str) -> bool:
    with connect() as conn:
        row = conn.execute(
            "SELECT cancel_flag FROM learn_tasks WHERE task_id = ?",
            (task_id,),
        ).fetchone()
    return bool(row and row["cancel_flag"])


def list_recent_learn_tasks(limit: int = 20) -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM learn_tasks ORDER BY started_at DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
    return [dict(row) for row in rows]


# --------------------------------------------------------------------------- #
# 素材向量索引（material_embeddings）
# --------------------------------------------------------------------------- #

def upsert_material_embedding(material_id: int, embedding: list[float], desc_text: str) -> None:
    """写入/更新一条素材的 embedding 向量。"""
    stamp = now_iso()
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO material_embeddings
                (material_id, embedding_json, desc_text, dim, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(material_id) DO UPDATE SET
                embedding_json = excluded.embedding_json,
                desc_text = excluded.desc_text,
                dim = excluded.dim,
                updated_at = excluded.updated_at
            """,
            (int(material_id), json.dumps(embedding), desc_text, len(embedding), stamp, stamp),
        )


def get_material_embedding(material_id: int) -> dict[str, Any] | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM material_embeddings WHERE material_id = ?",
            (int(material_id),),
        ).fetchone()
    if not row:
        return None
    d = dict(row)
    d["embedding"] = json.loads(d.pop("embedding_json") or "[]")
    return d


def all_material_embeddings() -> list[dict[str, Any]]:
    """读取全部素材向量，供匹配引擎做暴力最近邻检索。"""
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT me.material_id, me.embedding_json, me.desc_text, me.dim,
                   m.filename, m.folder, m.path, m.duration, m.width, m.height,
                   m.fps, m.tags_json
            FROM material_embeddings me
            JOIN materials m ON m.id = me.material_id
            """
        ).fetchall()
    result: list[dict[str, Any]] = []
    for row in rows:
        d = dict(row)
        d["embedding"] = json.loads(d.pop("embedding_json") or "[]")
        d["tags"] = json.loads(d.pop("tags_json") or "[]")
        result.append(d)
    return result


def count_material_embeddings() -> int:
    with connect() as conn:
        row = conn.execute("SELECT COUNT(*) AS n FROM material_embeddings").fetchone()
    return int(row["n"]) if row else 0


def delete_material_embedding(material_id: int) -> None:
    with connect() as conn:
        conn.execute(
            "DELETE FROM material_embeddings WHERE material_id = ?",
            (int(material_id),),
        )


def clear_material_embeddings() -> int:
    with connect() as conn:
        cur = conn.execute("DELETE FROM material_embeddings")
        return int(cur.rowcount or 0)


# --------------------------------------------------------------------------- #
# 台词-画面人工反馈
# --------------------------------------------------------------------------- #


def save_match_feedback(
    *,
    storyboard_id: int | None,
    segment_id: int | None,
    script_line: str,
    accepted_material_id: int,
    rejected_material_ids: list[int] | None = None,
    reason: str = "",
) -> int:
    """记录人工最终选择；共享盘素材始终只读，反馈仅写本地 SQLite。"""
    with connect() as conn:
        cursor = conn.execute(
            """
            INSERT INTO match_feedback (
                storyboard_id, segment_id, script_line, accepted_material_id,
                rejected_material_ids_json, reason, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                storyboard_id,
                segment_id,
                script_line.strip(),
                int(accepted_material_id),
                json.dumps([int(v) for v in (rejected_material_ids or [])], ensure_ascii=False),
                reason.strip(),
                now_iso(),
            ),
        )
        return int(cursor.lastrowid)


def material_feedback_boosts(material_ids: list[int]) -> dict[int, float]:
    """返回候选素材的人工确认加分；采用上限，避免历史热门素材垄断。"""
    ids = sorted({int(v) for v in material_ids if v})
    if not ids:
        return {}
    placeholders = ",".join("?" for _ in ids)
    with connect() as conn:
        rows = conn.execute(
            f"""
            SELECT accepted_material_id, COUNT(*) AS accepted_count
            FROM match_feedback
            WHERE accepted_material_id IN ({placeholders})
            GROUP BY accepted_material_id
            """,
            ids,
        ).fetchall()
    return {
        int(row["accepted_material_id"]): min(10.0, float(row["accepted_count"]) * 2.0)
        for row in rows
    }


def match_feedback_stats() -> dict[str, int]:
    with connect() as conn:
        total = int(conn.execute("SELECT COUNT(*) FROM match_feedback").fetchone()[0])
        assets = int(
            conn.execute("SELECT COUNT(DISTINCT accepted_material_id) FROM match_feedback").fetchone()[0]
        )
    return {"total": total, "accepted_assets": assets}


def list_match_feedback_details(limit: int = 500) -> list[dict[str, Any]]:
    """读取人工选择及对应素材信息，供后续相似台词匹配学习。"""
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT
                f.id, f.script_line, f.accepted_material_id, f.reason, f.created_at,
                m.folder, m.root, m.filename, m.duration
            FROM match_feedback AS f
            JOIN materials AS m ON m.id = f.accepted_material_id
            ORDER BY f.id DESC
            LIMIT ?
            """,
            (max(1, int(limit)),),
        ).fetchall()
    return [dict(row) for row in rows]


def material_folder_counts(root: str) -> list[dict[str, Any]]:
    """返回指定素材库中的真实文件夹及数量；只查询本地索引。"""
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT folder, COUNT(*) AS video_count, MAX(duration) AS max_duration
            FROM materials
            WHERE root = ? AND folder <> ''
            GROUP BY folder
            ORDER BY folder COLLATE NOCASE
            """,
            (str(Path(root).expanduser()),),
        ).fetchall()
    return [
        {
            "folder": str(row["folder"]),
            "video_count": int(row["video_count"] or 0),
            "max_duration": float(row["max_duration"] or 0),
        }
        for row in rows
    ]
