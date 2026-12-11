from __future__ import annotations

import json
import re
import threading
import uuid
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, UploadFile, File as FastAPIFile, Form
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .services import action_index, action_storage, batch_match, continuity, matcher, materials, renderer, settings, storage, storyboard, script_modules
from .services import script as script_service
from .services import jianying, vision, tasks, transcribe, fs, segment, bgm
from .services import embeddings as emb_service
from .services import learning
from .services import documentation
from .services import workflow, watcher
from .routers import workflow as workflow_router


# 后台学习任务线程句柄，避免被 GC 回收
_LEARN_THREADS: dict[str, threading.Thread] = {}


PROJECT_ROOT = Path(__file__).resolve().parents[2]
WEB_ROOT = PROJECT_ROOT / "apps" / "web"
OUTPUT_ROOT = PROJECT_ROOT / "outputs"
UPLOAD_ROOT = PROJECT_ROOT / "work" / "uploads"

storage.init_db()
action_storage.init_db()
OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)
UPLOAD_ROOT.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="智能视频自动剪辑系统", version="0.1.0")
app.mount("/static", StaticFiles(directory=WEB_ROOT), name="static")
app.mount("/outputs", StaticFiles(directory=OUTPUT_ROOT), name="outputs")
app.include_router(workflow_router.router)


@app.on_event("startup")
def _start_workflow_services() -> None:
    """启动自动化工作流后台 worker；配置里开启时自动监听 inbox。"""
    import logging

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    workflow.start_worker()
    watch_cfg = (workflow.load_defaults().get("watch") or {})
    if watch_cfg.get("enabled"):
        watcher.start(str(watch_cfg.get("inbox") or ""), float(watch_cfg.get("interval") or 10))


@app.get("/workflow")
def workflow_page() -> FileResponse:
    return FileResponse(WEB_ROOT / "workflow.html")


class ScanRequest(BaseModel):
    root: str = Field(..., min_length=1)
    share_root: str = ""


class StoryboardRequest(BaseModel):
    title: str = "测试视频"
    duration_seconds: int = Field(40, ge=1, le=120)
    script_text: str = ""
    structure_template: str = "带货种草"
    platform: str = "抖音"
    use_model: bool = False
    script_segments: list[dict[str, Any]] = Field(default_factory=list)
    material_root: str = ""


class MatchRequest(BaseModel):
    storyboard_id: int
    material_root: str = ""


class BatchMatchScriptItem(BaseModel):
    title: str = ""
    script_text: str = Field(..., min_length=1)
    duration_seconds: int | None = Field(None, ge=10, le=120)


class BatchMatchRequest(BaseModel):
    mode: str = Field(..., pattern="^(variants|scripts)$")
    variant_count: int = Field(3, ge=2, le=10)
    scripts: list[BatchMatchScriptItem] = Field(default_factory=list)
    title: str = "测试视频"
    script_text: str = ""
    duration_seconds: int = Field(40, ge=10, le=120)
    structure_template: str = "带货种草"
    platform: str = "抖音"
    use_model: bool = True
    material_root: str = ""


class SegmentRematchRequest(BaseModel):
    storyboard_id: int
    segment_id: int
    folder: str = ""


class SegmentTrimRequest(BaseModel):
    storyboard_id: int
    segment_id: int
    material_id: int
    clip_start: float = Field(0, ge=0)
    clip_end: float | None = Field(None, gt=0)


class SegmentMergeRequest(BaseModel):
    storyboard_id: int
    segment_id: int | None = None
    segment_index: int | None = Field(None, ge=0)


class SegmentSplitRequest(BaseModel):
    storyboard_id: int
    segment_id: int | None = None
    segment_index: int | None = Field(None, ge=0)
    split_index: int | None = Field(None, ge=1)


class MatchFeedbackRequest(BaseModel):
    storyboard_id: int | None = None
    segment_id: int | None = None
    script_line: str = Field(..., min_length=1)
    accepted_material_id: int
    rejected_material_ids: list[int] = Field(default_factory=list)
    reason: str = ""


class EditStoryboardRequest(BaseModel):
    storyboard_id: int
    instruction: str = Field(..., min_length=1)


class AudioSettings(BaseModel):
    voice_enabled: bool = True
    voice_name: str = "普通话女声"
    voice_volume: int = Field(90, ge=0, le=100)
    voice_speed: int = Field(100, ge=50, le=200)
    source_volume: int = Field(0, ge=0, le=100)
    music_volume: int = Field(0, ge=0, le=100)
    bgm_path: str = ""


class SubtitleSettings(BaseModel):
    enabled: bool = True
    font: str = "微软雅黑"
    position: str = "底部居中"
    size: int = Field(58, ge=20, le=120)
    color: str = "#ffffff"
    outline_color: str = "#000000"
    outline_width: int = Field(5, ge=0, le=20)
    pos_x: float | None = Field(None, ge=0, le=1)
    pos_y: float | None = Field(None, ge=0, le=1)


class RenderRequest(BaseModel):
    storyboard_id: int
    output_name: str = "测试视频.mp4"
    output_dir: str = ""
    srt_only: bool = False
    srt_files: list["SrtFileItem"] = Field(default_factory=list)
    width: int = Field(1080, ge=360, le=3840)
    height: int = Field(1920, ge=640, le=4096)
    fps: int = Field(30, ge=15, le=60)
    audio_settings: AudioSettings = Field(default_factory=AudioSettings)
    subtitle_settings: SubtitleSettings = Field(default_factory=SubtitleSettings)


class BatchRenderRequest(BaseModel):
    storyboard_ids: list[int] = Field(..., min_length=1, max_length=20)
    output_dir: str = Field(..., min_length=1)
    output_prefix: str = "成片"
    srt_only: bool = False
    srt_files: list["SrtFileItem"] = Field(default_factory=list)
    width: int = Field(1080, ge=360, le=3840)
    height: int = Field(1920, ge=640, le=4096)
    fps: int = Field(30, ge=15, le=60)
    audio_settings: AudioSettings = Field(default_factory=AudioSettings)
    subtitle_settings: SubtitleSettings = Field(default_factory=SubtitleSettings)


class ExportSrtRequest(BaseModel):
    storyboard_id: int
    output_name: str = "成片.srt"
    output_dir: str = Field(..., min_length=1)


class BatchExportSrtRequest(BaseModel):
    storyboard_ids: list[int] = Field(..., min_length=1, max_length=20)
    output_dir: str = Field(..., min_length=1)
    output_prefix: str = "成片"


class SrtFileItem(BaseModel):
    output_name: str = Field(..., min_length=1)
    content: str = ""


class SaveSrtFilesRequest(BaseModel):
    output_dir: str = Field(..., min_length=1)
    files: list[SrtFileItem] = Field(..., min_length=1, max_length=20)


class ScriptRequest(BaseModel):
    product_name: str = "产品"
    structure_template: str = "带货种草"
    platform: str = "抖音"
    duration_seconds: int = Field(40, ge=10, le=120)
    source_text: str = ""


class VisionTagRequest(BaseModel):
    material_ids: list[int] = Field(default_factory=list)
    root: str = ""
    frame_interval: int = Field(3, ge=1, le=10)
    max_frames: int = Field(6, ge=1, le=20)
    force: bool = False  # 忽略缓存，强制重新打标
    concurrency: int = Field(4, ge=1, le=8)  # 并行打标线程数


class ActionIndexStartRequest(BaseModel):
    material_ids: list[int] = Field(default_factory=list)
    root: str = ""
    incremental: bool = True
    force: bool = False


class ExportPreflightRequest(BaseModel):
    fps: int = Field(30, ge=15, le=60)


class ChatCreateRequest(BaseModel):
    instruction: str = Field(..., min_length=1)
    reference_video: str = ""
    share_root: str = ""


class TranscribeRequest(BaseModel):
    video_path: str = Field(..., min_length=1)


class SegmentRequest(BaseModel):
    video_path: str = Field(..., min_length=1)
    min_segment: float = Field(1.0, ge=0.2, le=10)
    scene_threshold: float = Field(0.3, ge=0.1, le=1.0)


class ClipRange(BaseModel):
    start: float
    end: float


class AddClipsRequest(BaseModel):
    video_path: str = Field(..., min_length=1)
    clips: list[ClipRange] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)


class BgmAutoRequest(BaseModel):
    bgm_root: str = Field(..., min_length=1)
    structure_template: str = "带货种草"
    duration_seconds: int = Field(40, ge=1, le=120)
    exclude: str = ""


class JianyingExportRequest(BaseModel):
    storyboard_id: int
    width: int = 1080
    height: int = 1920
    fps: int = 30


@app.get("/")
def landing() -> FileResponse:
    return FileResponse(WEB_ROOT / "landing.html")


@app.get("/app")
def app_workspace() -> FileResponse:
    return FileResponse(WEB_ROOT / "index.html")


@app.get("/landing")
def landing_alias() -> FileResponse:
    return FileResponse(WEB_ROOT / "landing.html")


@app.get("/api/fs/list")
def fs_list(path: str | None = None, only_dirs: bool = False, kind: str = "video") -> dict[str, Any]:
    try:
        return fs.list_directory(path, only_dirs=only_dirs, kind=kind)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/api/frame")
def get_frame(path: str, t: float = 1.0) -> FileResponse:
    video = Path(path)
    if not video.exists():
        raise HTTPException(status_code=404, detail=f"视频不存在：{path}")
    out = PROJECT_ROOT / "work" / "preview" / "frame.jpg"
    frame = vision.grab_frame(video, t, out)
    if not frame:
        raise HTTPException(status_code=500, detail="抽帧失败")
    return FileResponse(str(frame), media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.get("/api/video")
def get_video(path: str) -> FileResponse:
    """流式播放视频文件，支持 HTTP Range 请求（<video> 标签需要）。"""
    video = Path(path)
    if not video.exists():
        raise HTTPException(status_code=404, detail=f"视频不存在：{path}")
    return FileResponse(str(video), media_type="video/mp4")


@app.get("/api/health")
def health() -> dict[str, Any]:
    port_file = PROJECT_ROOT / "work" / "server.port"
    port = int(port_file.read_text(encoding="ascii").strip()) if port_file.exists() else None
    return {
        "ok": True,
        "version": "0.2.0-action-continuity",
        "port": port,
        "project_root": str(PROJECT_ROOT),
        "database": str(storage.DB_PATH),
        "outputs": str(OUTPUT_ROOT),
        "features": {
            "action_index": True,
            "continuity_check": True,
            "export_preflight": True,
        },
    }


@app.get("/api/settings/model")
def get_model_settings() -> dict[str, Any]:
    return settings.load_model_settings(mask_key=True)


@app.post("/api/settings/model")
def save_model_settings(payload: dict[str, Any]) -> dict[str, Any]:
    return settings.save_model_settings(payload)


@app.post("/api/materials/scan")
def scan_materials(payload: ScanRequest) -> dict[str, Any]:
    try:
        resolved_root = script_modules.resolve_material_root(payload.root)
        resolved_share = script_modules.resolve_material_root(payload.share_root)
        result = materials.scan(resolved_root, share_root=resolved_share)
        result["materials"] = storage.list_materials(limit=100, root=resolved_root)
        result.update(storage.material_stats(root=resolved_root))
        result["tags"] = storage.all_tags()
        return result
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except TimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/api/materials/scan/status")
def scan_status() -> dict[str, Any]:
    """前端轮询扫描进度"""
    return materials.get_scan_status()


@app.get("/api/materials")
def list_materials(
    limit: int = 200,
    tag: str | None = None,
    folder: str | None = None,
    root: str | None = None,
) -> dict[str, Any]:
    resolved_root = script_modules.resolve_material_root(root)
    mats = storage.list_materials(limit=limit, tag=tag, root=resolved_root or None)
    stats = storage.material_stats(tag=tag, root=resolved_root or None)
    if folder:
        # folder 是 work/uploads/materials 下的一级子目录名
        # path 形如 .../work/uploads/materials/{folder}/xxx.mp4
        mats = [m for m in mats if f"\\materials\\{folder}\\" in (m.get("path") or "") or f"/materials/{folder}/" in (m.get("path") or "")]
    return {
        "materials": mats,
        "total_count": stats["total_count"],
        "folder_count": stats["folder_count"],
        "total_duration": stats["total_duration"],
        "page_count": len(mats),
        "limit": limit,
        "tags": storage.all_tags(),
        "folders": _list_material_folders(),
    }


def _list_material_folders() -> list[dict[str, Any]]:
    """扫描 work/uploads/materials 下的一级子目录，返回 [{name, video_count, dir}]。"""
    root = UPLOAD_ROOT / "materials"
    if not root.exists():
        return []
    out: list[dict[str, Any]] = []
    for child in sorted(root.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
        if not child.is_dir():
            continue
        count = sum(1 for _ in child.rglob("*") if _.is_file() and _.suffix.lower() in VIDEO_EXTS_FOR_UPLOAD)
        if count == 0:
            continue
        out.append({"name": child.name, "dir": str(child), "video_count": count})
    return out


@app.get("/api/materials/tags")
def tags() -> dict[str, Any]:
    return {"tags": storage.all_tags()}


@app.get("/api/materials/{material_id}/video")
def preview_material_video(material_id: int) -> FileResponse:
    """按素材ID预览源视频；只读取文件，不对共享盘做任何修改。"""
    material = storage.get_material(material_id)
    if not material:
        raise HTTPException(status_code=404, detail="素材不存在")
    source = Path(str(material.get("source_path") or material.get("path") or ""))
    if not source.exists() or not source.is_file():
        raise HTTPException(status_code=404, detail="素材文件不存在")
    return FileResponse(str(source), headers={"Cache-Control": "private, max-age=300"})


@app.delete("/api/materials/{material_id}")
def delete_material(material_id: int) -> dict[str, Any]:
    """删除单个素材记录（不删源文件，仅从素材库移除）。"""
    m = storage.get_material(material_id)
    if not m:
        raise HTTPException(status_code=404, detail="素材不存在")
    storage.delete_material(material_id)
    return {"deleted": True, "material_id": material_id}


@app.post("/api/materials/batch-delete")
def batch_delete_materials(payload: dict[str, Any]) -> dict[str, Any]:
    """批量删除素材。payload: {material_ids: [1,2,3]}"""
    ids = payload.get("material_ids") or []
    if not isinstance(ids, list) or not ids:
        raise HTTPException(status_code=400, detail="material_ids 不能为空")
    deleted = 0
    for mid in ids:
        try:
            storage.delete_material(int(mid))
            deleted += 1
        except Exception:
            continue
    return {"deleted": deleted, "total": len(ids)}


@app.post("/api/materials/clear-all")
def clear_all_materials() -> dict[str, Any]:
    """清空素材库所有记录（不删源文件）。"""
    removed = storage.clear_all_materials()
    return {"deleted": removed}


@app.post("/api/storyboards/generate")
def generate_storyboard(payload: StoryboardRequest) -> dict[str, Any]:
    available_tags = storage.all_tags()
    model_settings = settings.get_text_settings()
    if payload.script_segments:
        # 优先用 whisper 提取的真实时间线生成分镜，每句台词一段
        data = storyboard.storyboard_from_timeline(
            payload.script_segments,
            payload.title,
            payload.structure_template,
            payload.platform,
        )
        if payload.material_root.strip():
            data["material_root"] = script_modules.resolve_material_root(payload.material_root)
        data["_script_text"] = payload.script_text
    else:
        data = storyboard.generate_storyboard_data(
            title=payload.title,
            duration_seconds=payload.duration_seconds,
            script_text=payload.script_text,
            structure_template=payload.structure_template,
            platform=payload.platform,
            use_model=payload.use_model,
            material_root=payload.material_root,
            script_segments=None,
            model_settings=model_settings,
        )
    storyboard_id = storage.save_storyboard(
        payload.title,
        payload.duration_seconds,
        payload.script_text,
        data,
    )
    return {"storyboard_id": storyboard_id, "storyboard": data}


@app.get("/api/storyboards/latest")
def get_latest_storyboard() -> dict[str, Any]:
    data = storage.get_latest_storyboard()
    if not data:
        raise HTTPException(status_code=404, detail="还没有分镜")
    return data


@app.get("/api/storyboards/{storyboard_id}")
def get_storyboard(storyboard_id: int) -> dict[str, Any]:
    data = storage.get_storyboard(storyboard_id)
    if not data:
        raise HTTPException(status_code=404, detail="分镜不存在")
    return data


@app.get("/api/storyboards/{storyboard_id}/batch-review")
def get_storyboard_batch_review(storyboard_id: int) -> dict[str, Any]:
    saved = storage.get_storyboard(storyboard_id)
    if not saved:
        raise HTTPException(status_code=404, detail="分镜不存在")
    group = (saved.get("data") or {}).get("batch_group") or {}
    if group.get("mode") != "scripts" or not group.get("id"):
        return {"active": False, "results": []}
    rows = storage.list_storyboards_by_batch(str(group["id"]))
    results = []
    for row in rows:
        data = row.get("data") or {}
        segments = data.get("segments") or []
        batch_group = data.get("batch_group") or {}
        results.append({
            "storyboard_id": int(row["id"]),
            "title": str(row.get("title") or data.get("title") or f"文案 {batch_group.get('index', '')}"),
            "segments": len(segments),
            "matched": sum(1 for segment in segments if segment.get("selected_material_id")),
            "batch_label": f"文案 {batch_group.get('index', '')}",
            "batch_group": batch_group,
        })
    return {"active": bool(results), "batch_group": group, "results": results}


@app.get("/api/storyboards/{storyboard_id}/folders")
def get_storyboard_material_folders(storyboard_id: int) -> dict[str, Any]:
    saved = storage.get_storyboard(storyboard_id)
    if not saved:
        raise HTTPException(status_code=404, detail="分镜不存在")
    root = script_modules.resolve_material_root(
        str(saved["data"].get("material_root") or "").strip()
    )
    if not root:
        raise HTTPException(status_code=400, detail="当前分镜没有素材库范围")
    # 手动选择文件夹不受 M1-M6 自动路由白名单限制。否则新素材库中
    # 尚未配置模块的目录会从下拉框消失，用户也无法人工纠正匹配结果。
    materials_in_root = storage.list_materials(limit=20000, root=root)
    prepared_by_id = {
        int(item["id"]): item
        for item in script_modules.prepare_materials(materials_in_root)
        if item.get("id") is not None
    }
    grouped: dict[str, dict[str, Any]] = {}
    for material in materials_in_root:
        folder = str(material.get("folder") or "").strip()
        if not folder:
            continue
        prepared = prepared_by_id.get(int(material.get("id") or 0), material)
        item = grouped.setdefault(folder, {
            "folder": folder,
            "video_count": 0,
            "max_duration": 0.0,
            "module_id": str(prepared.get("script_module_id") or ""),
        })
        item["video_count"] += 1
        item["max_duration"] = max(item["max_duration"], float(material.get("duration") or 0))
    return {"root": root, "folders": sorted(grouped.values(), key=lambda item: item["folder"])}


@app.post("/api/batch/match")
def batch_match_storyboards(payload: BatchMatchRequest) -> dict[str, Any]:
    """批量匹配：同文案多版本随机组合，或多条文案并行生成匹配。"""
    active_root = script_modules.resolve_material_root(payload.material_root.strip())
    if not active_root:
        raise HTTPException(status_code=400, detail="请先选择素材文件夹")
    material_list = storage.list_materials(limit=20000, root=active_root)
    if not material_list:
        raise HTTPException(status_code=400, detail="请先扫描素材库")

    try:
        if payload.mode == "variants":
            script_text = payload.script_text.strip()
            if not script_text:
                raise HTTPException(status_code=400, detail="请先输入口播文案")
            results = batch_match.run_variants_batch(
                title=payload.title.strip() or "测试视频",
                duration_seconds=payload.duration_seconds,
                script_text=script_text,
                structure_template=payload.structure_template,
                platform=payload.platform,
                use_model=payload.use_model,
                material_root=active_root,
                variant_count=payload.variant_count,
                materials=material_list,
            )
        else:
            scripts = [
                {"title": item.title, "script_text": item.script_text, "duration_seconds": item.duration_seconds}
                for item in payload.scripts
                if item.script_text.strip()
            ]
            if not scripts:
                raise HTTPException(status_code=400, detail="请至少提供一条文案")
            if len(scripts) > 20:
                raise HTTPException(status_code=400, detail="单次最多处理 20 条文案")
            results = batch_match.run_scripts_batch(
                scripts=scripts,
                structure_template=payload.structure_template,
                platform=payload.platform,
                use_model=payload.use_model,
                material_root=active_root,
                default_duration=payload.duration_seconds,
                default_title=payload.title.strip() or "批量视频",
                materials=material_list,
            )
    except HTTPException:
        raise
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    return {
        "mode": payload.mode,
        "count": len(results),
        "results": results,
        "material_scope": active_root,
        "material_count": len(material_list),
    }


@app.post("/api/storyboards/match")
def match_storyboard(payload: MatchRequest) -> dict[str, Any]:
    saved = storage.get_storyboard(payload.storyboard_id)
    if not saved:
        raise HTTPException(status_code=404, detail="分镜不存在")
    active_root = payload.material_root.strip() or str(saved["data"].get("material_root") or "").strip()
    active_root = script_modules.resolve_material_root(active_root)
    material_list = storage.list_materials(limit=20000, root=active_root or None)
    if not material_list:
        raise HTTPException(status_code=400, detail="请先扫描素材库")
    try:
        data = matcher.match_storyboard(saved["data"], material_list)
    except matcher.FolderRoutingError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    storage.update_storyboard(payload.storyboard_id, data)
    return {
        "storyboard_id": payload.storyboard_id,
        "storyboard": data,
        "material_scope": active_root or "全部素材库",
        "material_count": len(material_list),
    }


@app.post("/api/storyboards/rematch-segment")
def rematch_storyboard_segment(payload: SegmentRematchRequest) -> dict[str, Any]:
    saved = storage.get_storyboard(payload.storyboard_id)
    if not saved:
        raise HTTPException(status_code=404, detail="分镜不存在")
    data = saved["data"]
    root = script_modules.resolve_material_root(str(data.get("material_root") or "").strip())
    material_list = storage.list_materials(limit=20000, root=root or None)
    if not material_list:
        raise HTTPException(status_code=400, detail="当前素材库没有可用视频")
    before = next(
        (item for item in data.get("segments", []) if int(item.get("id") or 0) == payload.segment_id),
        None,
    )
    if not before:
        raise HTTPException(status_code=404, detail="指定镜头不存在")
    previous_id = int(before.get("selected_material_id") or 0)
    try:
        segment = matcher.rematch_single_segment(
            data,
            material_list,
            payload.segment_id,
            settings.get_text_settings(),
            folder=payload.folder,
        )
    except matcher.FolderRoutingError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"单镜头重新匹配失败：{exc}") from exc
    storage.update_storyboard(payload.storyboard_id, data)
    if payload.folder and segment.get("selected_material_id"):
        storage.save_match_feedback(
            storyboard_id=payload.storyboard_id,
            segment_id=payload.segment_id,
            script_line=str(segment.get("line") or ""),
            accepted_material_id=int(segment["selected_material_id"]),
            rejected_material_ids=[previous_id] if previous_id else [],
            reason=f"人工指定素材文件夹：{payload.folder}",
        )
    return {
        "storyboard_id": payload.storyboard_id,
        "segment": segment,
        "learned": bool(payload.folder),
    }


@app.post("/api/segment-actions/merge")
@app.post("/api/storyboards/merge-segment")
def merge_storyboard_segment(payload: SegmentMergeRequest) -> dict[str, Any]:
    saved = storage.get_storyboard(payload.storyboard_id)
    if not saved:
        raise HTTPException(status_code=404, detail="分镜不存在")
    data = dict(saved["data"])
    try:
        storyboard.merge_segment_with_next(
            data,
            segment_id=payload.segment_id,
            segment_index=payload.segment_index,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    storage.update_storyboard(payload.storyboard_id, data)
    return {
        "storyboard_id": payload.storyboard_id,
        "storyboard": data,
        "merged_segment_index": payload.segment_index,
    }


@app.post("/api/segment-actions/split")
@app.post("/api/storyboards/split-segment")
def split_storyboard_segment(payload: SegmentSplitRequest) -> dict[str, Any]:
    saved = storage.get_storyboard(payload.storyboard_id)
    if not saved:
        raise HTTPException(status_code=404, detail="分镜不存在")
    data = dict(saved["data"])
    try:
        storyboard.split_segment(
            data,
            segment_id=payload.segment_id,
            segment_index=payload.segment_index,
            split_index=payload.split_index,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    storage.update_storyboard(payload.storyboard_id, data)
    return {
        "storyboard_id": payload.storyboard_id,
        "storyboard": data,
        "split_segment_index": payload.segment_index,
    }


@app.post("/api/storyboards/segment-trim")
def update_segment_trim(payload: SegmentTrimRequest) -> dict[str, Any]:
    saved = storage.get_storyboard(payload.storyboard_id)
    if not saved:
        raise HTTPException(status_code=404, detail="分镜不存在")
    data = saved["data"]
    segment = next(
        (item for item in data.get("segments", []) if int(item.get("id") or 0) == payload.segment_id),
        None,
    )
    if not segment:
        raise HTTPException(status_code=404, detail="指定镜头不存在")
    if int(segment.get("selected_material_id") or 0) != payload.material_id:
        raise HTTPException(status_code=409, detail="镜头素材已经变化，请刷新后重新设置时间段")
    material = storage.get_material(payload.material_id)
    if not material:
        raise HTTPException(status_code=404, detail="素材不存在")
    material_duration = float(material.get("duration") or 0)
    clip_end = material_duration if payload.clip_end is None else float(payload.clip_end)
    if payload.clip_start >= material_duration - 0.05:
        raise HTTPException(status_code=422, detail="开始时间必须小于素材总时长")
    if clip_end > material_duration + 0.05:
        raise HTTPException(status_code=422, detail=f"结束时间不能超过素材总时长 {material_duration:.2f} 秒")
    if clip_end <= payload.clip_start:
        raise HTTPException(status_code=422, detail="结束时间必须大于开始时间")
    minimum = float(segment.get("required_material_duration") or segment.get("duration") or 0.1)
    if clip_end - payload.clip_start + 0.02 < minimum:
        raise HTTPException(
            status_code=422,
            detail=f"所选片段至少需要 {minimum:.2f} 秒，当前只有 {clip_end - payload.clip_start:.2f} 秒",
        )
    segment["clip_start"] = round(float(payload.clip_start), 3)
    segment["clip_end"] = round(clip_end, 3)
    segment["user_trimmed"] = True
    action_check = continuity.check_segment_action(segment, material)
    segment["action_status"] = action_check["status"]
    segment["action_confidence"] = action_check["confidence"]
    segment["action_name"] = action_check.get("action_name") or ""
    segment["action_cut_reason"] = action_check.get("cut_reason") or ""
    segment["action_issues"] = action_check.get("issues") or []
    storage.update_storyboard(payload.storyboard_id, data)
    return {
        "storyboard_id": payload.storyboard_id,
        "segment_id": payload.segment_id,
        "clip_start": segment["clip_start"],
        "clip_end": segment["clip_end"],
        "source_duration": material_duration,
        "read_only_source": True,
        "action_check": action_check,
    }


@app.post("/api/matching/feedback")
def save_matching_feedback(payload: MatchFeedbackRequest) -> dict[str, Any]:
    feedback_id = storage.save_match_feedback(
        storyboard_id=payload.storyboard_id,
        segment_id=payload.segment_id,
        script_line=payload.script_line,
        accepted_material_id=payload.accepted_material_id,
        rejected_material_ids=payload.rejected_material_ids,
        reason=payload.reason,
    )
    return {"feedback_id": feedback_id, "saved": True, "stats": storage.match_feedback_stats()}


@app.post("/api/storyboards/edit")
def edit_storyboard(payload: EditStoryboardRequest) -> dict[str, Any]:
    saved = storage.get_storyboard(payload.storyboard_id)
    if not saved:
        raise HTTPException(status_code=404, detail="分镜不存在")
    result = storyboard.edit_storyboard(
        current=saved["data"],
        instruction=payload.instruction,
        available_tags=storage.all_tags(),
        model_settings=settings.get_text_settings(),
    )
    edited = result["storyboard"]
    active_root = script_modules.resolve_material_root(
        str(saved["data"].get("material_root") or "").strip()
    )
    material_list = storage.list_materials(limit=20000, root=active_root or None)
    if result["changed"] and material_list:
        edited = matcher.match_storyboard(edited, material_list)
    storage.update_storyboard(payload.storyboard_id, edited)
    if result["changed"]:
        documentation.try_record_session(
            user_intent=payload.instruction,
            new_requirements=["通过对话修改既有分镜"],
            decisions=["修改后仅在当前项目素材范围内重新匹配"],
            changes=[f"更新分镜 {payload.storyboard_id} 并重新匹配画面"],
        )
    return {
        "storyboard_id": payload.storyboard_id,
        "storyboard": edited,
        "changed": result["changed"],
        "note": result["note"],
    }


@app.post("/api/storyboards/{storyboard_id}")
def update_storyboard(storyboard_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    saved = storage.get_storyboard(storyboard_id)
    if not saved:
        raise HTTPException(status_code=404, detail="分镜不存在")
    data = payload.get("storyboard") or payload
    storage.update_storyboard(storyboard_id, data)
    return {"storyboard_id": storyboard_id, "storyboard": data}


@app.post("/api/render")
def render(payload: RenderRequest) -> dict[str, Any]:
    srt_only = payload.srt_only or str(payload.output_name or "").lower().endswith(".srt")
    if srt_only:
        if not str(payload.output_dir or "").strip():
            raise HTTPException(status_code=400, detail="请先选择输出文件夹")
        if payload.srt_files:
            result = _save_srt_files(SaveSrtFilesRequest(
                output_dir=payload.output_dir,
                files=payload.srt_files,
            ))
            item = result["results"][0]
            return {
                "render_id": None,
                "report": {
                    "output_path": item["output_path"],
                    "output_name": item["output_name"],
                    "cue_count": item["cue_count"],
                    "srt_only": True,
                },
                **result,
            }
        return export_srt(ExportSrtRequest(
            storyboard_id=payload.storyboard_id,
            output_name=payload.output_name,
            output_dir=payload.output_dir,
        ))
    saved = storage.get_storyboard(payload.storyboard_id)
    if not saved:
        raise HTTPException(status_code=404, detail="分镜不存在")
    try:
        report = renderer.render_storyboard(
            {**saved["data"], "_script_text": str(saved.get("script_text") or "")},
            payload.output_name,
            output_dir=payload.output_dir,
            width=payload.width,
            height=payload.height,
            fps=payload.fps,
            audio_settings=payload.audio_settings.model_dump(),
            subtitle_settings=payload.subtitle_settings.model_dump(),
        )
        render_id = storage.save_render(payload.storyboard_id, report["output_path"], "done", report)
        return {"render_id": render_id, "report": report}
    except Exception as exc:
        report = {"error": str(exc)}
        storage.save_render(payload.storyboard_id, "", "failed", report)
        raise HTTPException(status_code=500, detail=str(exc)) from exc


def _export_srt_batch(payload: BatchExportSrtRequest) -> dict[str, Any]:
    storyboard_ids = list(dict.fromkeys(int(value) for value in payload.storyboard_ids if int(value) > 0))
    if not storyboard_ids:
        raise HTTPException(status_code=400, detail="没有可导出的分镜")
    try:
        output_dir = renderer.resolve_output_dir(payload.output_dir)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    prefix = renderer.safe_name(re.sub(r"\.srt$", "", payload.output_prefix.strip(), flags=re.I) or "成片")
    results: list[dict[str, Any]] = []
    reserved_names: set[str] = set()
    for index, storyboard_id in enumerate(storyboard_ids, 1):
        saved = storage.get_storyboard(storyboard_id)
        if not saved:
            raise HTTPException(status_code=404, detail=f"分镜不存在：{storyboard_id}")
        base_name = f"{index:03d}_{prefix}"
        output_name = f"{base_name}.srt"
        suffix = 2
        while output_name.casefold() in reserved_names or (output_dir / output_name).exists():
            output_name = f"{base_name}_{suffix}.srt"
            suffix += 1
        reserved_names.add(output_name.casefold())
        cue_count = renderer.write_srt(output_dir / output_name, saved["data"])
        if cue_count <= 0:
            raise HTTPException(status_code=400, detail=f"分镜 {storyboard_id} 没有可导出的字幕内容")
        results.append({
            "storyboard_id": storyboard_id,
            "output_name": output_name,
            "output_path": str(output_dir / output_name),
            "cue_count": cue_count,
            "order": index,
        })
    return {"count": len(results), "output_dir": str(output_dir), "results": results}


@app.post("/api/render/batch")
def render_batch(payload: BatchRenderRequest) -> dict[str, Any]:
    """按审核队列顺序批量渲染，文件名使用三位数字自动排序。"""
    if payload.srt_only:
        if payload.srt_files:
            return _save_srt_files(SaveSrtFilesRequest(
                output_dir=payload.output_dir,
                files=payload.srt_files,
            ))
        return _export_srt_batch(BatchExportSrtRequest(
            storyboard_ids=payload.storyboard_ids,
            output_dir=payload.output_dir,
            output_prefix=payload.output_prefix,
        ))
    storyboard_ids = list(dict.fromkeys(int(value) for value in payload.storyboard_ids if int(value) > 0))
    if not storyboard_ids:
        raise HTTPException(status_code=400, detail="没有可导出的分镜")
    try:
        output_dir = renderer.resolve_output_dir(payload.output_dir)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    prefix = renderer.safe_name(re.sub(r"\.mp4$", "", payload.output_prefix.strip(), flags=re.I) or "成片")
    saved_rows: list[tuple[int, dict[str, Any]]] = []
    for storyboard_id in storyboard_ids:
        saved = storage.get_storyboard(storyboard_id)
        if not saved:
            raise HTTPException(status_code=404, detail=f"分镜不存在：{storyboard_id}")
        saved_rows.append((storyboard_id, saved))

    queued: list[dict[str, Any]] = []
    reserved_names: set[str] = set()
    for index, (storyboard_id, saved) in enumerate(saved_rows, 1):
        base_name = f"{index:03d}_{prefix}"
        output_name = f"{base_name}.mp4"
        suffix = 2
        while output_name.casefold() in reserved_names or (output_dir / output_name).exists():
            output_name = f"{base_name}_{suffix}.mp4"
            suffix += 1
        reserved_names.add(output_name.casefold())
        task_id = tasks.create_task(
            storyboard_id=storyboard_id,
            output_name=output_name,
            output_dir=str(output_dir),
            width=payload.width,
            height=payload.height,
            fps=payload.fps,
            audio_settings=payload.audio_settings.model_dump(),
            subtitle_settings=payload.subtitle_settings.model_dump(),
            storyboard_data={**saved["data"], "_script_text": str(saved.get("script_text") or "")},
        )
        queued.append({
            "task_id": task_id,
            "storyboard_id": storyboard_id,
            "output_name": output_name,
            "order": index,
        })
    return {"count": len(queued), "output_dir": str(output_dir), "tasks": queued}


def _save_srt_files(payload: SaveSrtFilesRequest) -> dict[str, Any]:
    try:
        output_dir = renderer.resolve_output_dir(payload.output_dir)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    results: list[dict[str, Any]] = []
    reserved_names: set[str] = set()
    for index, item in enumerate(payload.files, 1):
        content = str(item.content or "")
        if not content.strip():
            raise HTTPException(status_code=400, detail=f"第 {index} 个字幕文件内容为空")
        output_name = renderer.resolve_srt_name(item.output_name, fallback=f"字幕{index}")
        suffix = 2
        base_name = output_name[:-4] if output_name.lower().endswith(".srt") else output_name
        while output_name.casefold() in reserved_names or (output_dir / output_name).exists():
            output_name = f"{base_name}_{suffix}.srt"
            suffix += 1
        reserved_names.add(output_name.casefold())
        output_path = output_dir / output_name
        output_path.write_text(content if content.endswith("\n") else f"{content}\n", encoding="utf-8-sig")
        cue_count = sum(1 for block in content.strip().split("\n\n") if block.strip())
        results.append({
            "output_name": output_name,
            "output_path": str(output_path),
            "cue_count": cue_count,
            "order": index,
        })
    return {"count": len(results), "output_dir": str(output_dir), "results": results}


@app.post("/api/output/srt-files")
@app.post("/api/render/srt-files")
def save_srt_files(payload: SaveSrtFilesRequest) -> dict[str, Any]:
    """将 SRT 文本写入导出页指定的本机输出文件夹。"""
    return _save_srt_files(payload)


@app.post("/api/export/srt")
@app.post("/api/render/srt")
def export_srt(payload: ExportSrtRequest) -> dict[str, Any]:
    saved = storage.get_storyboard(payload.storyboard_id)
    if not saved:
        raise HTTPException(status_code=404, detail="分镜不存在")
    try:
        output_dir = renderer.resolve_output_dir(payload.output_dir)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    output_name = renderer.resolve_srt_name(payload.output_name, fallback=saved.get("title") or "成片")
    output_path = output_dir / output_name
    cue_count = renderer.write_srt(output_path, saved["data"])
    if cue_count <= 0:
        raise HTTPException(status_code=400, detail="当前分镜没有可导出的字幕内容")
    return {
        "storyboard_id": payload.storyboard_id,
        "output_name": output_name,
        "output_path": str(output_path),
        "cue_count": cue_count,
    }


@app.post("/api/export/srt/batch")
@app.post("/api/render/srt/batch")
def export_srt_batch(payload: BatchExportSrtRequest) -> dict[str, Any]:
    return _export_srt_batch(payload)


@app.post("/api/script/generate")
def generate_script(payload: ScriptRequest) -> dict[str, Any]:
    model_settings = settings.get_text_settings()
    try:
        result = script_service.generate_script(
            product_name=payload.product_name,
            structure_template=payload.structure_template,
            platform=payload.platform,
            duration_seconds=payload.duration_seconds,
            model_settings=model_settings,
            source_text=payload.source_text,
        )
        return result
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/script/from-video")
def transcribe_from_video(payload: TranscribeRequest) -> dict[str, Any]:
    asr_settings = settings.get_asr_settings()
    try:
        return transcribe.transcribe_video(payload.video_path, asr_settings)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/chat/create")
def chat_create(payload: ChatCreateRequest) -> dict[str, Any]:
    """对话创作：一句话自动完成 生成台词 → 生成分镜 → 匹配画面。

    用户输入自然语言指令（如"用素材做一个40秒的洁牙器带货视频"），
    LLM 解析出产品名/时长/结构/平台，再串联已有管线一次性返回结果。
    """
    from .services import llm as llm_service

    instruction = (payload.instruction or "").strip()
    if not instruction:
        raise HTTPException(status_code=400, detail="请输入创作指令")

    model_settings = settings.get_text_settings()
    material_list = storage.list_materials(limit=20000)

    steps: list[dict[str, Any]] = []

    # Step 0: 如果提供了 share_root，先扫描共享盘素材
    share_root = script_modules.resolve_material_root((payload.share_root or "").strip())
    if share_root:
        try:
            from .services import materials as mat_svc
            scan_result = mat_svc.scan(share_root)
            normalized_root = str(scan_result.get("root") or share_root)
            scoped_materials = storage.list_materials(limit=20000, root=normalized_root)
            if scoped_materials:
                material_list = scoped_materials
                share_root = normalized_root
                steps.append({"step": "scan_share", "status": "done",
                               "data": {"found": scan_result.get("found", len(scoped_materials)),
                                        "scanned": scan_result.get("scanned", 0),
                                        "available": len(scoped_materials)}})
        except Exception as exc:
            steps.append({"step": "scan_share", "status": "error", "data": {"error": str(exc)[:200]}})
    if not material_list:
        raise HTTPException(status_code=400, detail="请先扫描素材库")

    # Step 1: LLM 解析用户意图 → 提取参数 + 生成台词
    reference_video = (payload.reference_video or "").strip()

    if reference_video:
        # ===== 从成片复刻：Phase 1 ASR → storyboard_from_timeline → match =====
        asr_settings = settings.get_asr_settings()
        try:
            asr_result = transcribe.transcribe_video(reference_video, asr_settings)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"ASR 转写失败: {exc}") from exc

        asr_segments = asr_result.get("segments", [])
        script_text = asr_result.get("text", "")
        if not asr_segments:
            raise HTTPException(status_code=400, detail="ASR 未提取到台词")

        # 从指令中提取产品名等参数（简单解析，不调 LLM）
        product_name = "成片复刻"
        duration_seconds = max(10, min(120, int(asr_segments[-1].get("end", 40))))
        structure_template = "带货种草"
        platform = "抖音"

        steps.append({"step": "asr", "status": "done", "data": {
            "segments": len(asr_segments),
            "duration": duration_seconds,
            "script": script_text[:200],
        }})

        # Phase 2: 用 ASR 真实时间线生成分镜
        sb_data = storyboard.storyboard_from_timeline(
            asr_segments,
            title=product_name,
            structure_template=structure_template,
            platform=platform,
        )
        if share_root:
            sb_data["material_root"] = share_root
        sb_data["_script_text"] = script_text
        storyboard_id = storage.save_storyboard(
            product_name, duration_seconds, script_text, sb_data,
        )
        steps.append({"step": "storyboard", "status": "done",
                       "data": {"storyboard_id": storyboard_id, "segments": len(sb_data.get("segments", []))}})

    else:
        # ===== LLM 创作模式 =====
        # Step 1: LLM 一次性生成台词 + 按句断好的分镜台词数组
        folder_list = sorted(set(m.get('folder', '') for m in material_list))
        parse_prompt = f"""用户想制作一个短视频，请根据指令提取参数并生成口播台词，同时按语义断句。

用户指令：{instruction}

可用素材的文件夹列表（用于理解可用画面类型）：
{chr(10).join(folder_list)[:500]}

请输出 JSON，格式：
{{"product_name": "产品名", "duration_seconds": 40, "structure_template": "带货种草", "platform": "抖音", "script": "口播台词全文", "lines": ["第一句台词", "第二句台词", ...]}}

规则：
1. structure_template 只能选：带货种草、测评讲解、直播引流
2. 台词口语化，适合口播，总字数控制在 duration_seconds×4 字以内
3. lines 数组按“一个完整画面意图”断句，每句建议 8-22 字，句数建议 8-12 句
4. “一看/二看/三看/重点是/关键是”等引导词不能单独成句，必须与后面的具体卖点放在同一句
5. “不是贴牌货/不是便宜货”等结论要与对应证据放在同一句或上一句，不能悬空
6. 禁止出现“坑。”“了。”“的。”等 1-3 字碎尾；短尾必须并入前句
7. 同一句包含两个不同画面意图时才拆开，拆后每句仍须有明确主体和动作
8. script 必须与 lines 内容、顺序完全一致
9. 只输出 JSON"""

        product_name = "产品"
        duration_seconds = 40
        structure_template = "带货种草"
        platform = "抖音"
        script_text = ""
        script_lines: list[str] = []

        if llm_service.is_configured(model_settings):
            try:
                content = llm_service.chat(
                    model_settings,
                    [
                        {"role": "system", "content": "你是短视频策划助手，只输出可解析的 JSON。注意区分产品类型：清牙器/家用清牙器是超声波洁牙设备，通过振动去除牙结石/牙菌斑/茶渍，不是冲牙器/水牙线（冲牙器用水压冲牙缝）。写台词时务必匹配产品实际功能。"},
                        {"role": "user", "content": parse_prompt},
                    ],
                    temperature=0.4,
                    max_tokens=2000,
                    timeout=90,
                )
                import json as _json
                fenced = re.search(r"```(?:json)?\s*(.*?)\s*```", content, flags=re.S)
                text = fenced.group(1) if fenced else content
                start = text.find("{")
                end = text.rfind("}")
                if start >= 0 and end > start:
                    parsed = _json.loads(text[start:end + 1])
                    product_name = str(parsed.get("product_name") or product_name)
                    duration_seconds = int(parsed.get("duration_seconds") or duration_seconds)
                    duration_seconds = max(10, min(120, duration_seconds))
                    structure_template = str(parsed.get("structure_template") or structure_template)
                    platform = str(parsed.get("platform") or platform)
                    script_text = str(parsed.get("script") or "")
                    raw_lines = parsed.get("lines") or []
                    if isinstance(raw_lines, list):
                        script_lines = [str(l).strip() for l in raw_lines if str(l).strip()]
            except Exception:
                pass

        if not script_text:
            result = script_service.generate_script(
                product_name=product_name,
                structure_template=structure_template,
                platform=platform,
                duration_seconds=duration_seconds,
                model_settings=model_settings,
            )
            script_text = result.get("script", "")

        steps.append({"step": "script", "status": "done", "data": {
            "product_name": product_name,
            "duration_seconds": duration_seconds,
            "structure_template": structure_template,
            "platform": platform,
            "script": script_text,
        }})

        # Step 2: 生成分镜
        if script_lines and len(script_lines) >= 4:
            # LLM 返回了按句断好的台词，直接按句数均匀分配时间
            sb_data = storyboard.storyboard_from_lines(
                lines=script_lines,
                title=product_name,
                duration=duration_seconds,
                structure_template=structure_template,
                platform=platform,
            )
        else:
            sb_data = storyboard.rule_based_storyboard(
                title=product_name,
                duration=duration_seconds,
                script_text=script_text,
                structure_template=structure_template,
                platform=platform,
            )
        if share_root:
            sb_data["material_root"] = share_root
        sb_data["_script_text"] = script_text
        storyboard_id = storage.save_storyboard(
            product_name, duration_seconds, script_text, sb_data,
        )
        steps.append({"step": "storyboard", "status": "done",
                       "data": {"storyboard_id": storyboard_id, "segments": len(sb_data.get("segments", []))}})

    # Step 3: 匹配画面
    try:
        sb_data = matcher.match_storyboard(sb_data, material_list)
    except matcher.FolderRoutingError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    storage.update_storyboard(storyboard_id, sb_data)
    matched_count = sum(1 for s in sb_data.get("segments", []) if s.get("selected_material_id"))
    total_count = len(sb_data.get("segments", []))
    steps.append({"step": "match", "status": "done",
                   "data": {"matched": matched_count, "total": total_count}})

    documentation.try_record_session(
        user_intent=instruction,
        new_requirements=["生成台词、分镜并完成台词-画面匹配"],
        decisions=["素材匹配限制在本次选择的素材目录" if share_root else "使用当前素材库完成匹配"],
        changes=[f"生成分镜 {storyboard_id}，匹配 {matched_count}/{total_count} 段"],
        context={"产品": product_name, "时长": duration_seconds, "素材目录": share_root or "全部素材库"},
    )

    return {
        "steps": steps,
        "storyboard_id": storyboard_id,
        "storyboard": sb_data,
        "script": script_text,
        "product_name": product_name,
        "duration_seconds": duration_seconds,
        "structure_template": structure_template,
        "platform": platform,
    }


@app.post("/api/materials/segment")
def segment_take(payload: SegmentRequest) -> dict[str, Any]:
    try:
        return segment.segment_take(
            payload.video_path,
            min_segment=payload.min_segment,
            scene_threshold=payload.scene_threshold,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/materials/add-clips")
def add_clips(payload: AddClipsRequest) -> dict[str, Any]:
    if not payload.clips:
        raise HTTPException(status_code=400, detail="没有要加入的片段")
    added: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for clip in payload.clips:
        try:
            material = materials.material_from_clip(
                payload.video_path, clip.start, clip.end, payload.tags
            )
            material["id"] = storage.upsert_material(material)
            added.append(material)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            errors.append({"clip": clip.model_dump(), "error": str(exc)})
    return {
        "added": len(added),
        "materials": added,
        "errors": errors,
        "materials_list": storage.list_materials(limit=200),
        "tags": storage.all_tags(),
    }


@app.post("/api/bgm/auto")
def bgm_auto(payload: BgmAutoRequest) -> dict[str, Any]:
    try:
        return bgm.auto_select_bgm(
            payload.bgm_root,
            structure_template=payload.structure_template,
            duration_seconds=payload.duration_seconds,
            exclude=payload.exclude or None,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/materials/action-index/start")
def start_action_index(payload: ActionIndexStartRequest) -> dict[str, Any]:
    """启动后台动作索引任务（零 Token 本地 FFmpeg 分析）。"""
    try:
        resolved_root = script_modules.resolve_material_root(payload.root.strip()) if payload.root.strip() else ""
        return action_index.start_batch_index(
            material_ids=payload.material_ids or None,
            root=resolved_root or None,
            incremental=payload.incremental,
            force=payload.force,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/api/materials/action-index/status")
def action_index_status(task_id: str | None = None) -> dict[str, Any]:
    """查询动作索引任务进度；可传 task_id 读取 learn_tasks 记录。"""
    status = action_index.get_task_status()
    if task_id:
        task = storage.get_learn_task(task_id)
        if task:
            status = {**status, **task}
    status["indexed"] = action_storage.count_indexed()
    return status


@app.get("/api/materials/action-index/failures")
def action_index_failures(limit: int = 50) -> dict[str, Any]:
    return {"items": action_storage.list_failures(limit=limit)}


@app.post("/api/materials/action-index/{task_id}/cancel")
def cancel_action_index(task_id: str) -> dict[str, Any]:
    action_index.cancel_active_task(task_id)
    return {"cancelled": True, "task_id": task_id}


@app.get("/api/materials/{material_id}/action-index")
def get_material_action_index(material_id: int) -> dict[str, Any]:
    data = action_storage.get_action_index(material_id)
    if not data:
        raise HTTPException(status_code=404, detail="该素材尚未建立动作索引")
    return data


@app.post("/api/materials/{material_id}/action-index/reanalyze")
def reanalyze_material_action_index(material_id: int) -> dict[str, Any]:
    try:
        return action_index.reanalyze_material(material_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/storyboards/{storyboard_id}/continuity-check")
def storyboard_continuity_check(storyboard_id: int) -> dict[str, Any]:
    saved = storage.get_storyboard(storyboard_id)
    if not saved:
        raise HTTPException(status_code=404, detail="分镜不存在")
    data = dict(saved["data"])
    data["id"] = storyboard_id
    return continuity.continuity_check_storyboard(data)


@app.post("/api/storyboards/{storyboard_id}/export-preflight")
def storyboard_export_preflight(
    storyboard_id: int,
    payload: ExportPreflightRequest = ExportPreflightRequest(),
) -> dict[str, Any]:
    saved = storage.get_storyboard(storyboard_id)
    if not saved:
        raise HTTPException(status_code=404, detail="分镜不存在")
    data = dict(saved["data"])
    data["id"] = storyboard_id
    return continuity.export_preflight(data, fps=payload.fps)


@app.post("/api/materials/vision-tag")
def vision_tag_materials(payload: VisionTagRequest) -> dict[str, Any]:
    """启动异步视觉打标签任务。返回 task_id，前端轮询 /api/materials/vision-tag/{task_id} 查进度。"""
    model_settings = settings.get_vision_settings()
    api_key = model_settings.get("api_key")
    base_url = str(model_settings.get("base_url") or "").rstrip("/")
    model = model_settings.get("model")
    if not api_key or not base_url or not model:
        raise HTTPException(status_code=400, detail="请先配置视觉模型 API（需支持图像输入）")
    if payload.material_ids:
        target_materials = []
        for mid in payload.material_ids:
            m = storage.get_material(int(mid))
            if m:
                target_materials.append(m)
    else:
        target_materials = storage.list_materials(limit=5000, root=payload.root.strip() or None)
    if not target_materials:
        raise HTTPException(status_code=400, detail="没有可打标签的素材")

    task_id = f"vision-{uuid.uuid4().hex[:24]}"
    storage.create_learn_task(task_id, len(target_materials))  # 复用 learn_tasks 表
    threading.Thread(
        target=_run_vision_tag_task,
        args=(task_id, target_materials, model_settings, payload.frame_interval, payload.max_frames, payload.force, payload.concurrency),
        daemon=True,
    ).start()
    return {"task_id": task_id, "total": len(target_materials)}


def _run_vision_tag_task(
    task_id: str,
    materials_list: list[dict[str, Any]],
    model_settings: dict[str, Any],
    frame_interval: int,
    max_frames: int,
    force: bool,
    concurrency: int = 4,
) -> None:
    """后台线程：并行抽帧 + 视觉打标 + 实时更新进度。

    concurrency 个线程同时处理不同素材：
    - ffmpeg 抽帧是 I/O 密集型（读共享盘），并行大幅加速
    - VLM 推理由 Ollama 内部排队，多请求在 flight 提高吞吐
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    total = len(materials_list)
    done = 0
    failed = 0
    skipped = 0
    last_error: str | None = None
    lock = threading.Lock()

    storage.update_learn_task(task_id, current_video="开始视觉打标签", message=None)

    def _tag_one(m: dict[str, Any]) -> dict[str, Any]:
        """处理单个素材，返回结果 dict。"""
        mid = m.get("id")
        try:
            result = vision.tag_single_material(
                material=m,
                model_settings=model_settings,
                frame_interval=frame_interval,
                max_frames=max_frames,
                force=force,
            )
            return {"mid": mid, "result": result, "error": None}
        except Exception as exc:
            return {"mid": mid, "result": None, "error": str(exc)[:200]}

    worker_count = min(concurrency, len(materials_list)) if materials_list else 1
    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        futures = {executor.submit(_tag_one, m): m for m in materials_list}

        for future in as_completed(futures):
            if storage.is_learn_task_cancelled(task_id):
                # 取消：不再提交新任务，等待已提交的完成
                executor.shutdown(wait=False, cancel_futures=True)
                storage.update_learn_task(
                    task_id, status="cancelled", finished_at=storage.now_iso(),
                    message=f"用户取消，已处理 {done + failed + skipped}/{total}",
                )
                return

            m = futures[future]
            fname = m.get("filename", "")
            data = future.result()

            with lock:
                if data["error"]:
                    failed += 1
                    last_error = data["error"]
                else:
                    result = data["result"]
                    if result.get("cached"):
                        skipped += 1
                    elif result.get("error"):
                        failed += 1
                        last_error = str(result["error"])[:200]
                    else:
                        # 保存 VLM 标签 + 画面描述
                        mid = data["mid"]
                        cur = storage.get_material(int(mid))
                        if cur:
                            if result.get("new_tags"):
                                merged = list(dict.fromkeys(cur.get("tags", []) + result["new_tags"]))
                                cur["tags"] = merged
                            if result.get("desc"):
                                cur["vision_desc"] = result["desc"]
                            if result.get("vision_data"):
                                cur["vision_data"] = result["vision_data"]
                            storage.upsert_material(cur)
                            if result.get("desc") or result.get("vision_data"):
                                storage.update_vision_analysis(
                                    int(mid), result.get("desc") or "", result.get("vision_data") or {},
                                )
                        done += 1

                storage.update_learn_task(
                    task_id, done=done, failed=failed, skipped=skipped,
                    current_video=fname,
                    message=f"打标 {done + skipped + failed}/{total}：{fname}（并发{worker_count}）",
                )

    storage.update_learn_task(
        task_id, status="done", finished_at=storage.now_iso(),
        current_video=None,
        message=f"完成：打标 {done}，跳过 {skipped}，失败 {failed}",
    )

    # 打标完成后：删除本地副本，把 path 切换到共享盘路径（source_path）
    _cleanup_local_copies(task_id, materials_list)


def _cleanup_local_copies(task_id: str, materials_list: list[dict[str, Any]]) -> None:
    """打标完成后，删除本地视频副本，把 path 切换到共享盘原始路径。

    条件：素材必须有 source_path（共享盘路径），且共享盘上文件存在。
    删除本地文件后，更新 material.path = source_path，渲染时直接读共享盘。
    【铁规则】只删除本地 work/uploads 下的文件，严禁删除共享盘文件。
    """
    cleaned = 0
    failed_clean = 0
    for m in materials_list:
        mid = m.get("id")
        if not mid:
            continue
        cur = storage.get_material(int(mid))
        if not cur:
            continue
        src = cur.get("source_path") or ""
        local_path = cur.get("path") or ""
        # 必须有 source_path 且和本地路径不同，且本地文件存在
        if not src or src == local_path:
            continue
        # 【铁规则】只删除本地 work/uploads 目录下的文件，严禁删除共享盘路径
        if not local_path.startswith(str(UPLOAD_ROOT)):
            continue
        try:
            # 检查共享盘文件是否存在
            if not Path(src).exists():
                failed_clean += 1
                continue
            # 删除本地副本
            local_file = Path(local_path)
            if local_file.exists():
                local_file.unlink()
            # 更新 path 为共享盘路径
            storage.update_material_path(int(mid), src)
            cleaned += 1
        except Exception:
            failed_clean += 1
            continue

    if cleaned or failed_clean:
        storage.update_learn_task(
            task_id,
            message=f"打标完成并清理本地副本：删除 {cleaned} 个，失败 {failed_clean} 个",
        )


@app.get("/api/materials/vision-tag/{task_id}")
def get_vision_tag_status(task_id: str) -> dict[str, Any]:
    """查询视觉打标签任务进度。"""
    task = storage.get_learn_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    return task


@app.post("/api/materials/vision-tag/{task_id}/cancel")
def cancel_vision_tag(task_id: str) -> dict[str, Any]:
    """取消视觉打标签任务。"""
    storage.update_learn_task(task_id, cancel_flag=1)
    return {"cancelled": True, "task_id": task_id}


# --------------------------------------------------------------------------- #
# 素材向量索引（embedding）：台词 → 素材语义匹配的基础
# --------------------------------------------------------------------------- #

class BuildEmbeddingRequest(BaseModel):
    material_ids: list[int] = Field(default_factory=list)  # 空=全部素材
    root: str = ""
    force: bool = False  # 强制重建已存在的索引


@app.get("/api/materials/embeddings/status")
def embeddings_status() -> dict[str, Any]:
    """查询向量索引状态：已索引数 / 总素材数。"""
    total = len(storage.list_materials(limit=10000))
    indexed = storage.count_material_embeddings()
    emb_settings = settings.get_embedding_settings()
    configured = emb_service.is_configured(emb_settings)
    return {
        "total_materials": total,
        "indexed": indexed,
        "configured": configured,
        "model": emb_settings.get("model", ""),
        "base_url": emb_settings.get("base_url", ""),
    }


@app.post("/api/materials/embeddings/build")
def build_embeddings(payload: BuildEmbeddingRequest) -> dict[str, Any]:
    """异步构建素材向量索引。返回 task_id，前端轮询 /api/materials/vision-tag/{task_id} 查进度。"""
    emb_settings = settings.get_embedding_settings()
    if not emb_service.is_configured(emb_settings):
        raise HTTPException(
            status_code=400,
            detail="Embedding 模型未配置。请在「模型接口」页配置 embedding 通道，"
                   "或执行 `ollama pull bge-m3` 拉取本地中文向量模型。",
        )

    if payload.material_ids:
        target = []
        for mid in payload.material_ids:
            m = storage.get_material(int(mid))
            if m:
                target.append(m)
    else:
        target = storage.list_materials(limit=10000, root=payload.root.strip() or None)
    if not target:
        raise HTTPException(status_code=400, detail="没有可建索引的素材")

    task_id = f"emb-{uuid.uuid4().hex[:24]}"
    storage.create_learn_task(task_id, len(target))
    threading.Thread(
        target=_run_build_embeddings_task,
        args=(task_id, target, payload.force),
        daemon=True,
    ).start()
    return {"task_id": task_id, "total": len(target)}


def _run_build_embeddings_task(
    task_id: str, materials_list: list[dict[str, Any]], force: bool
) -> None:
    """后台线程：逐个素材生成描述文本 → embedding → 存库。"""
    total = len(materials_list)
    done = 0
    failed = 0
    skipped = 0
    last_error: str | None = None

    storage.update_learn_task(task_id, current_video="开始构建向量索引", message=None)

    for m in materials_list:
        if storage.is_learn_task_cancelled(task_id):
            storage.update_learn_task(
                task_id, status="cancelled", finished_at=storage.now_iso(),
                message=f"用户取消，已处理 {done + failed + skipped}/{total}",
            )
            return

        mid = m.get("id")
        fname = m.get("filename", "")
        storage.update_learn_task(
            task_id, current_video=fname,
            message=f"索引 {done + skipped + failed + 1}/{total}：{fname}",
        )

        # 已有索引且非强制重建 → 跳过
        if not force:
            existing = storage.get_material_embedding(int(mid))
            if existing:
                skipped += 1
                storage.update_learn_task(task_id, done=done, failed=failed, skipped=skipped)
                continue

        try:
            desc_text = emb_service.material_to_text(m)
            embedding = emb_service.get_text_embedding(desc_text)
            storage.upsert_material_embedding(int(mid), embedding, desc_text)
            done += 1
        except Exception as exc:
            failed += 1
            last_error = str(exc)[:200]

        storage.update_learn_task(task_id, done=done, failed=failed, skipped=skipped, message=last_error)

    storage.update_learn_task(
        task_id, status="done", finished_at=storage.now_iso(),
        current_video=None,
        message=f"完成：索引 {done}，跳过 {skipped}，失败 {failed}",
    )


@app.post("/api/materials/embeddings/cancel/{task_id}")
def cancel_build_embeddings(task_id: str) -> dict[str, Any]:
    """取消向量索引构建任务。"""
    storage.update_learn_task(task_id, cancel_flag=1)
    return {"cancelled": True, "task_id": task_id}


@app.post("/api/jianying/export")
def export_jianying_draft(payload: JianyingExportRequest) -> dict[str, Any]:
    saved = storage.get_storyboard(payload.storyboard_id)
    if not saved:
        raise HTTPException(status_code=404, detail="分镜不存在")
    try:
        result = jianying.export_draft(
            storyboard=saved["data"],
            width=payload.width,
            height=payload.height,
            fps=payload.fps,
        )
        return result
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/render/async")
def start_async_render(payload: RenderRequest) -> dict[str, Any]:
    saved = storage.get_storyboard(payload.storyboard_id)
    if not saved:
        raise HTTPException(status_code=404, detail="分镜不存在")
    task_id = tasks.create_task(
        storyboard_id=payload.storyboard_id,
        output_name=payload.output_name,
        output_dir=payload.output_dir,
        width=payload.width,
        height=payload.height,
        fps=payload.fps,
        audio_settings=payload.audio_settings.model_dump(),
        subtitle_settings=payload.subtitle_settings.model_dump(),
        storyboard_data={**saved["data"], "_script_text": str(saved.get("script_text") or "")},
    )
    return {"task_id": task_id, "status": "queued"}


@app.get("/api/tasks")
def list_tasks() -> dict[str, Any]:
    return {"tasks": tasks.list_tasks()}


@app.get("/api/tasks/{task_id}")
def get_task(task_id: str) -> dict[str, Any]:
    task = tasks.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    return task


@app.delete("/api/tasks/{task_id}")
def cancel_task(task_id: str) -> dict[str, Any]:
    tasks.cancel_task(task_id)
    return {"task_id": task_id, "status": "cancelled"}


# --------------------------------------------------------------------------- #
# 成片学习（话术 → 画面 映射库）
# --------------------------------------------------------------------------- #

class LearnRequest(BaseModel):
    video_paths: list[str]


class LearnBatchRequest(BaseModel):
    video_paths: list[str]


@app.post("/api/learn/single")
def learn_single(payload: LearnRequest) -> dict[str, Any]:
    if not payload.video_paths:
        raise HTTPException(status_code=400, detail="video_paths 不能为空")
    video_path = payload.video_paths[0]
    asr_settings = settings.get_asr_settings()
    vision_settings = settings.get_vision_settings()
    try:
        return learning.learn_from_video(video_path, asr_settings, vision_settings)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/learn/batch")
def learn_batch(payload: LearnBatchRequest) -> dict[str, Any]:
    """异步启动批量学习任务，立即返回 task_id，前端轮询进度。

    若检测到当前已有 running 任务，则拒绝重复启动，返回当前任务的 task_id。
    """
    if not payload.video_paths:
        raise HTTPException(status_code=400, detail="video_paths 不能为空")

    # 检查是否已有正在运行的任务（已取消但未清理的 running 状态视为可覆盖）
    recent = storage.list_recent_learn_tasks(limit=5)
    for row in recent:
        if row.get("status") == "running" and not row.get("cancel_flag"):
            return {
                "task_id": row["task_id"],
                "status": "running",
                "message": "已有学习任务在运行中，已返回该任务 ID",
                "total": row.get("total", 0),
                "done": row.get("done", 0),
                "skipped": row.get("skipped", 0),
                "failed": row.get("failed", 0),
            }

    task_id = f"learn_{uuid.uuid4().hex[:12]}"
    asr_settings = settings.get_asr_settings()
    vision_settings = settings.get_vision_settings()

    # 预创建任务记录（防止前端立即轮询时查不到）
    storage.create_learn_task(task_id, len(payload.video_paths))

    def _runner() -> None:
        try:
            learning.run_learn_task(
                task_id, payload.video_paths, asr_settings, vision_settings
            )
        finally:
            _LEARN_THREADS.pop(task_id, None)

    t = threading.Thread(target=_runner, name=f"learn-{task_id}", daemon=True)
    _LEARN_THREADS[task_id] = t
    t.start()

    return {
        "task_id": task_id,
        "status": "running",
        "total": len(payload.video_paths),
        "done": 0,
        "skipped": 0,
        "failed": 0,
        "message": "学习任务已启动",
    }


@app.get("/api/learn/task/{task_id}")
def get_learn_task(task_id: str) -> dict[str, Any]:
    task = storage.get_learn_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail=f"任务不存在：{task_id}")
    return task


@app.post("/api/learn/task/{task_id}/cancel")
def cancel_learn_task(task_id: str) -> dict[str, Any]:
    task = storage.get_learn_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail=f"任务不存在：{task_id}")
    if task.get("status") != "running":
        raise HTTPException(status_code=400, detail=f"任务已结束，无法取消（当前状态：{task.get('status')}）")
    # 立即把状态改为 cancelled（不等后台线程退出），让前端能立即启动新任务
    # 后台线程检测到 cancel_flag 后会自然退出，不重复更新状态
    storage.update_learn_task(
        task_id,
        status="cancelled",
        finished_at=storage.now_iso(),
        message="用户取消任务",
    )
    storage.set_learn_task_cancel(task_id)
    return {"task_id": task_id, "message": "已取消，可立即启动新任务"}


@app.get("/api/learn/tasks/recent")
def list_recent_learn_tasks(limit: int = 20) -> dict[str, Any]:
    return {"items": storage.list_recent_learn_tasks(limit=limit)}


@app.get("/api/learn/library")
def get_library(
    limit: int = 100,
    offset: int = 0,
    keyword: str | None = None,
    tag: str | None = None,
) -> dict[str, Any]:
    items = learning.get_mapping_library(limit=limit, offset=offset, keyword=keyword, tag=tag)
    return {"total": len(items), "items": items}


@app.get("/api/learn/stats")
def get_learn_stats() -> dict[str, Any]:
    return learning.get_learning_stats()


@app.delete("/api/learn/library")
def clear_learn_library() -> dict[str, Any]:
    return learning.clear_library()


@app.post("/api/learn/match")
def match_line(payload: dict[str, Any]) -> dict[str, Any]:
    line = str(payload.get("line") or "").strip()
    if not line:
        raise HTTPException(status_code=400, detail="line 不能为空")
    limit = int(payload.get("limit") or 5)
    return learning.match_line_to_visuals(line, limit=limit)


# --------------------------------------------------------------------------- #
# 文件夹上传（系统原生选择框选完后上传到后端临时目录）
# --------------------------------------------------------------------------- #

VIDEO_EXTS_FOR_UPLOAD = {
    ".mp4", ".mov", ".mkv", ".avi", ".flv", ".webm",
    ".m4v", ".ts", ".wmv", ".mpg", ".mpeg", ".3gp",
}


@app.post("/api/upload/folder")
async def upload_folder(
    files: list[UploadFile] = FastAPIFile(...),
    bucket: str = "materials",
    subdir: str = Form(""),
    relative_paths: str = Form(""),
) -> dict[str, Any]:
    """接收前端上传的视频文件，保存到 work/uploads/{bucket}/{subdir} 下。

    - bucket: materials（素材库）/ learned（成片学习），决定保存子目录
    - subdir: 可选子目录名（素材库按文件夹归类展示用）。会做安全过滤，仅保留字母数字中文-_.
    - relative_paths: 可选的 JSON 数组字符串，与 files 一一对应，保留 webkitRelativePath 的相对结构
    - 只保存视频文件，跳过其他类型
    - 返回保存后的绝对目录路径，前端用它调用 /api/materials/scan 或 /api/learn/batch
    """
    if bucket not in ("materials", "learned"):
        bucket = "materials"

    # 解析 relative_paths（JSON 数组，与 files 等长）
    rel_paths: list[str] = []
    if relative_paths:
        try:
            rel_paths = json.loads(relative_paths)
            if not isinstance(rel_paths, list):
                rel_paths = []
        except Exception:
            rel_paths = []

    # 安全过滤 subdir：只保留字母、数字、中文、- _ .
    safe_subdir = ""
    if subdir:
        cleaned = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9_.\-]+", "_", subdir).strip("._")
        if cleaned:
            safe_subdir = cleaned[:80]

    target_root = UPLOAD_ROOT / bucket
    target_dir = target_root / safe_subdir if safe_subdir else target_root
    target_dir.mkdir(parents=True, exist_ok=True)

    saved_files: list[str] = []
    skipped = 0
    total_size = 0

    for idx, upload in enumerate(files):
        filename = upload.filename or ""
        if not filename:
            skipped += 1
            continue
        ext = Path(filename).suffix.lower()
        if ext not in VIDEO_EXTS_FOR_UPLOAD:
            skipped += 1
            continue

        # 优先用 relative_paths 保留子目录结构，否则只用 basename
        rel = rel_paths[idx] if idx < len(rel_paths) else ""
        if rel:
            # 安全过滤：禁止 .. 和绝对路径
            rel_clean = rel.replace("\\", "/").lstrip("/")
            parts = [p for p in rel_clean.split("/") if p and p != "." and ".." not in p]
            if parts:
                # 第一个 part 通常是顶层文件夹名（webkitRelativePath 自带）
                # 如果已经传了 subdir，跳过顶层文件夹名，保留内部子结构
                if safe_subdir and len(parts) > 1 and parts[0] == safe_subdir:
                    parts = parts[1:]
                if parts:
                    final_dir = target_dir
                    for p in parts[:-1]:
                        final_dir = final_dir / p
                    final_dir.mkdir(parents=True, exist_ok=True)
                    target_path = final_dir / parts[-1]
                else:
                    target_path = target_dir / Path(filename).name
            else:
                target_path = target_dir / Path(filename).name
        else:
            target_path = target_dir / Path(filename).name

        # 重名加序号
        if target_path.exists():
            stem = target_path.stem
            counter = 1
            while target_path.exists():
                target_path = target_dir / f"{stem}_{counter}{ext}"
                counter += 1

        try:
            content = await upload.read()
            target_path.write_bytes(content)
            saved_files.append(str(target_path))
            total_size += len(content)
        except Exception:
            skipped += 1
            continue
        finally:
            await upload.close()

    return {
        "bucket": bucket,
        "subdir": safe_subdir,
        "saved_count": len(saved_files),
        "skipped_count": skipped,
        "total_bytes": total_size,
        "target_dir": str(target_dir),
        "files": saved_files,
    }


# --------------------------------------------------------------------------- #
# 模型接口测试
# --------------------------------------------------------------------------- #

class ModelTestRequest(BaseModel):
    channel: str = "text"  # text / vision / tts / asr
    base_url: str = ""
    api_key: str = ""
    model: str = ""


@app.post("/api/model/test")
def test_model_connection(payload: ModelTestRequest) -> dict[str, Any]:
    """测试模型接口连通性。发送一个最小请求，返回成功/失败 + 耗时 + 错误信息。

    对 text/vision 通道走 /chat/completions；tts 走 /models 列表；asr 走 /models 列表。
    若只填了 base_url + api_key 没填 model，则尝试 GET /models 列表接口验证鉴权。
    """
    import time
    import requests as req

    channel = (payload.channel or "text").lower()
    base_url = (payload.base_url or "").rstrip("/")
    api_key = payload.api_key or ""
    model = payload.model or ""

    if not base_url:
        return {"ok": False, "elapsed_ms": 0, "message": "接口地址不能为空"}

    # 如果密钥是掩码占位符，从已保存配置里取真实密钥
    if api_key == "********":
        saved = settings.load_model_settings(mask_key=False)
        ch = saved.get(channel, {})
        api_key = ch.get("api_key", "")
        if not model:
            model = ch.get("model", "")

    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}

    start = time.time()
    try:
        if channel in ("text", "vision") and model:
            # 发一个最小 chat 请求
            body = {
                "model": model,
                "messages": [{"role": "user", "content": "ping"}],
                "max_tokens": 8,
                "temperature": 0,
            }
            resolved_base_url = base_url
            r = req.post(
                f"{resolved_base_url}/chat/completions",
                headers={**headers, "Content-Type": "application/json"},
                json=body,
                timeout=20,
            )
            # 很多兼容网关要求 /v1。若根地址返回网页而非 JSON，自动补 /v1 再测。
            content_type = str(r.headers.get("content-type") or "").lower()
            if (
                r.status_code == 200
                and "json" not in content_type
                and not base_url.lower().endswith("/v1")
            ):
                resolved_base_url = f"{base_url}/v1"
                r = req.post(
                    f"{resolved_base_url}/chat/completions",
                    headers={**headers, "Content-Type": "application/json"},
                    json=body,
                    timeout=20,
                )
            elapsed = int((time.time() - start) * 1000)
            if r.status_code == 200:
                try:
                    data = r.json()
                except ValueError:
                    return {
                        "ok": False,
                        "elapsed_ms": elapsed,
                        "message": "接口返回了非 JSON 内容，请检查兼容接口地址是否包含 /v1",
                        "status_code": 200,
                        "requested_model": model,
                        "resolved_base_url": resolved_base_url,
                    }
                content = ""
                try:
                    content = data["choices"][0]["message"]["content"]
                except Exception:
                    pass
                usage = data.get("usage") if isinstance(data, dict) else None
                return {
                    "ok": True,
                    "elapsed_ms": elapsed,
                    "message": f"连接成功，模型回复：{content[:50]}",
                    "status_code": 200,
                    "requested_model": model,
                    "response_model": str(data.get("model") or model),
                    "usage": usage if isinstance(usage, dict) else None,
                    "resolved_base_url": resolved_base_url,
                }
            else:
                error_text = r.text[:200]
                try:
                    error_data = r.json()
                    if isinstance(error_data, dict):
                        error = error_data.get("error")
                        if isinstance(error, dict):
                            error_text = str(error.get("message") or error_text)
                        elif error:
                            error_text = str(error)
                except ValueError:
                    pass
                return {
                    "ok": False,
                    "elapsed_ms": elapsed,
                    "message": f"HTTP {r.status_code}：{error_text}",
                    "status_code": r.status_code,
                    "requested_model": model,
                    "resolved_base_url": resolved_base_url,
                }
        else:
            # 走 /models 列表验证鉴权
            r = req.get(f"{base_url}/models", headers=headers, timeout=20)
            elapsed = int((time.time() - start) * 1000)
            if r.status_code == 200:
                try:
                    data = r.json()
                    model_ids = []
                    if isinstance(data, dict) and "data" in data:
                        model_ids = [m.get("id", "") for m in data["data"][:10]]
                    elif isinstance(data, list):
                        model_ids = [m.get("id", "") for m in data[:10]]
                    return {
                        "ok": True,
                        "elapsed_ms": elapsed,
                        "message": f"连接成功，可用模型示例：{', '.join(filter(None, model_ids[:5]))}",
                        "status_code": 200,
                    }
                except Exception:
                    return {
                        "ok": True,
                        "elapsed_ms": elapsed,
                        "message": "连接成功（响应非标准 JSON）",
                        "status_code": 200,
                    }
            else:
                return {
                    "ok": False,
                    "elapsed_ms": elapsed,
                    "message": f"HTTP {r.status_code}：{r.text[:200]}",
                    "status_code": r.status_code,
                }
    except req.exceptions.Timeout:
        return {"ok": False, "elapsed_ms": int((time.time() - start) * 1000), "message": "请求超时（20s）"}
    except req.exceptions.ConnectionError as exc:
        return {"ok": False, "elapsed_ms": int((time.time() - start) * 1000), "message": f"连接失败：{exc}"}
    except Exception as exc:
        return {"ok": False, "elapsed_ms": int((time.time() - start) * 1000), "message": f"异常：{exc}"}
