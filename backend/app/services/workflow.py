"""自动化工作流引擎：素材扫描 → 台词 → 分镜 + 匹配 → 质检 → BGM → 渲染 → 报告。

设计原则：
- 完全复用现有服务（materials / batch_match / continuity / bgm / renderer），不改动原有剪辑逻辑；
- 每个阶段都写日志、更新进度，任务存在 SQLite（workflow_store），服务重启不丢；
- 质检不过可按策略「停下等人工确认」，确认后从渲染阶段继续，不重复跑 LLM；
- LLM / 网络类阶段自动重试（指数退避）。
"""
from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable, Literal

from pydantic import BaseModel, Field

from . import batch_match, bgm, continuity, materials, renderer, script_modules, settings, storage, transcribe
from . import workflow_store as store

logger = logging.getLogger("workflow")

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULTS_PATH = PROJECT_ROOT / "configs" / "workflow_defaults.json"
WORKFLOW_OUTPUT_ROOT = PROJECT_ROOT / "outputs" / "workflow"


# --------------------------------------------------------------------------- 配置


class WorkflowScript(BaseModel):
    title: str = ""
    script_text: str = ""
    duration_seconds: int | None = Field(None, ge=10, le=120)


class WorkflowConfig(BaseModel):
    """一次自动化任务的完整配置。未填的字段用 configs/workflow_defaults.json 补齐。"""

    name: str = "自动化任务"
    material_root: str = Field(..., min_length=1)
    share_root: str = ""
    scan: Literal["auto", "always", "never"] = "auto"

    # 台词来源：scripts 或 reference_video（ASR 转写成台词）二选一
    scripts: list[WorkflowScript] = Field(default_factory=list)
    reference_video: str = ""

    variants_per_script: int = Field(1, ge=1, le=10)
    duration_seconds: int = Field(40, ge=10, le=120)
    structure_template: str = "带货种草"
    platform: str = "抖音"
    use_model: bool = True

    # 质检策略：block=有错误直接失败；review=停下等人工确认；warn=只记录继续；skip=不质检
    preflight: Literal["block", "review", "warn", "skip"] = "review"
    min_match_ratio: float = Field(0.8, ge=0, le=1)

    bgm_root: str = ""
    render: bool = True
    srt: bool = True
    output_dir: str = ""
    output_prefix: str = "成片"
    width: int = Field(1080, ge=360, le=3840)
    height: int = Field(1920, ge=640, le=4096)
    fps: int = Field(30, ge=15, le=60)
    audio_settings: dict[str, Any] = Field(default_factory=dict)
    subtitle_settings: dict[str, Any] = Field(default_factory=dict)

    max_retries: int = Field(2, ge=0, le=5)


def load_defaults() -> dict[str, Any]:
    if DEFAULTS_PATH.exists():
        try:
            return json.loads(DEFAULTS_PATH.read_text(encoding="utf-8"))
        except Exception:
            logger.exception("读取 workflow_defaults.json 失败，使用内置默认值")
    return {}


def build_config(raw: dict[str, Any]) -> WorkflowConfig:
    """默认值 + 用户输入合并（audio/subtitle 做浅合并）。"""
    defaults = load_defaults()
    merged = {**defaults, **{k: v for k, v in raw.items() if v not in (None, "")}}
    for key in ("audio_settings", "subtitle_settings"):
        merged[key] = {**(defaults.get(key) or {}), **(raw.get(key) or {})}
    merged.pop("watch", None)
    return WorkflowConfig(**merged)


# --------------------------------------------------------------------------- 执行


class JobCancelled(Exception):
    pass


class JobNeedsReview(Exception):
    pass


STAGES = [
    ("scan", 10),
    ("script", 20),
    ("match", 55),
    ("preflight", 65),
    ("render", 95),
    ("report", 100),
]


class JobRunner:
    def __init__(self, job: dict[str, Any]):
        self.job = job
        self.job_id: str = job["id"]
        self.config = WorkflowConfig(**job["config"])
        self.result: dict[str, Any] = dict(job.get("result") or {})
        self.current_stage = "queued"

    # ---- 工具方法
    def log(self, stage: str, message: str, level: str = "info") -> None:
        getattr(logger, "warning" if level == "warning" else "error" if level == "error" else "info")(
            "[%s][%s] %s", self.job_id, stage, message
        )
        store.add_log(self.job_id, level, stage, message)

    def set_stage(self, stage: str, message: str, progress: int | None = None) -> None:
        self.check_cancel()
        self.current_stage = stage
        fields: dict[str, Any] = {"stage": stage, "message": message, "result": self.result}
        if progress is not None:
            fields["progress"] = progress
        store.update_job(self.job_id, **fields)
        self.log(stage, message)

    def check_cancel(self) -> None:
        if store.is_cancel_requested(self.job_id):
            raise JobCancelled()

    def with_retry(self, stage: str, fn: Callable[[], Any]) -> Any:
        attempts = self.config.max_retries + 1
        for attempt in range(1, attempts + 1):
            self.check_cancel()
            try:
                return fn()
            except (JobCancelled, JobNeedsReview, FileNotFoundError, PermissionError, ValueError):
                raise  # 取消、路径不存在、参数错误等重试也没用，直接失败
            except Exception as exc:  # noqa: BLE001 — 重试后仍失败会继续抛出
                if attempt >= attempts:
                    raise
                wait = min(60, 2 ** attempt * 3)
                self.log(stage, f"第 {attempt} 次失败：{exc}，{wait}s 后重试", "warning")
                time.sleep(wait)
        return None

    # ---- 主流程
    def run(self) -> None:
        resume_from_render = bool(self.result.get("approved")) and bool(self.result.get("storyboards"))
        try:
            if not resume_from_render:
                self.stage_scan()
                scripts = self.stage_script()
                self.stage_match(scripts)
                self.stage_preflight()
            else:
                self.set_stage("render", "人工已确认 / 重试，跳过匹配，从渲染阶段继续", 65)
            self.stage_render()
            self.stage_report()
            store.update_job(
                self.job_id, status="done", stage="done", progress=100,
                message=self._summary(), result=self.result, finished_at=store.now_iso(),
            )
            self.log("done", self._summary())
        except JobCancelled:
            store.update_job(self.job_id, status="cancelled", message="已取消", result=self.result,
                             finished_at=store.now_iso())
            self.log("cancelled", "任务已取消", "warning")
        except JobNeedsReview as exc:
            store.update_job(self.job_id, status="needs_review", message=str(exc), result=self.result)
            self.log("preflight", f"等待人工确认：{exc}", "warning")
        except Exception as exc:  # noqa: BLE001
            logger.exception("workflow job %s failed", self.job_id)
            store.update_job(self.job_id, status="failed", error=str(exc), message=f"失败：{exc}",
                             result=self.result, finished_at=store.now_iso())
            self.log(self.current_stage, f"失败：{exc}", "error")

    # ---- 阶段 1：素材扫描
    def stage_scan(self) -> None:
        root = script_modules.resolve_material_root(self.config.material_root)
        self.result["material_root"] = root
        existing = storage.list_materials(limit=1, root=root)
        need_scan = self.config.scan == "always" or (self.config.scan == "auto" and not existing)
        if need_scan:
            self.set_stage("scan", f"扫描素材库：{root}", 2)
            share = script_modules.resolve_material_root(self.config.share_root)
            scan_result = self.with_retry("scan", lambda: materials.scan(root, share_root=share))
            self.log("scan", f"扫描完成：{json.dumps({k: v for k, v in (scan_result or {}).items() if isinstance(v, (int, float, str))}, ensure_ascii=False)}")
        else:
            self.set_stage("scan", "素材库已有索引，跳过扫描", 10)
        count = len(storage.list_materials(limit=20000, root=root))
        if count == 0:
            raise RuntimeError(f"素材目录里没有可用素材：{root}")
        self.result["material_count"] = count

    # ---- 阶段 2：台词
    def stage_script(self) -> list[dict[str, Any]]:
        scripts = [s.model_dump() for s in self.config.scripts if s.script_text.strip()]
        if not scripts and self.config.reference_video:
            self.set_stage("script", f"转写参考视频：{self.config.reference_video}", 12)
            asr = self.with_retry(
                "script",
                lambda: transcribe.transcribe_video(self.config.reference_video, settings.get_asr_settings()),
            )
            text = str((asr or {}).get("text") or "").strip()
            if not text:
                raise RuntimeError("参考视频没有转写出台词")
            scripts = [{"title": Path(self.config.reference_video).stem, "script_text": text,
                        "duration_seconds": None}]
        if not scripts:
            raise RuntimeError("没有台词：请提供 scripts 或 reference_video")
        self.set_stage("script", f"共 {len(scripts)} 条台词，每条 {self.config.variants_per_script} 个版本", 20)
        return scripts

    # ---- 阶段 3：分镜 + 匹配
    def stage_match(self, scripts: list[dict[str, Any]]) -> None:
        root = self.result["material_root"]
        material_list = storage.list_materials(limit=20000, root=root)
        storyboards: list[dict[str, Any]] = []
        total = len(scripts)
        for index, item in enumerate(scripts, start=1):
            title = item.get("title") or f"{self.config.name} {index}"
            duration = int(item.get("duration_seconds") or self.config.duration_seconds)
            progress = 20 + int(35 * (index - 1) / max(total, 1))
            self.set_stage("match", f"[{index}/{total}] 生成分镜并匹配：{title}", progress)
            common = dict(
                structure_template=self.config.structure_template,
                platform=self.config.platform,
                use_model=self.config.use_model,
                material_root=root,
                materials=material_list,
            )
            if self.config.variants_per_script > 1:
                results = self.with_retry("match", lambda: batch_match.run_variants_batch(
                    title=title, duration_seconds=duration, script_text=item["script_text"],
                    variant_count=self.config.variants_per_script, **common,
                ))
            else:
                results = self.with_retry("match", lambda: batch_match.run_scripts_batch(
                    scripts=[{"title": title, "script_text": item["script_text"], "duration_seconds": duration}],
                    default_duration=duration, default_title=title, **common,
                ))
            for res in results or []:
                ratio = (res.get("matched", 0) / res["segments"]) if res.get("segments") else 0
                res["match_ratio"] = round(ratio, 3)
                storyboards.append(res)
                self.log("match", f"分镜 #{res['storyboard_id']} {res.get('title')}：匹配 {res.get('matched')}/{res.get('segments')}")
            self.result["storyboards"] = storyboards
        self.set_stage("match", f"共生成 {len(storyboards)} 个分镜", 55)

    # ---- 阶段 4：质检
    def stage_preflight(self) -> None:
        policy = self.config.preflight
        if policy == "skip":
            self.set_stage("preflight", "按配置跳过质检", 65)
            return
        self.set_stage("preflight", "导出前质检", 58)
        problems: list[str] = []
        for sb in self.result.get("storyboards", []):
            saved = storage.get_storyboard(sb["storyboard_id"])
            if not saved:
                continue
            data = dict(saved["data"])
            data["id"] = sb["storyboard_id"]
            report = continuity.export_preflight(data, fps=self.config.fps)
            sb["preflight"] = {
                "ok": report.get("ok"),
                "error_count": report.get("error_count"),
                "warning_count": report.get("warning_count"),
                "errors": [e.get("message") for e in report.get("errors", [])][:10],
            }
            if not report.get("ok"):
                problems.append(f"分镜 #{sb['storyboard_id']} 有 {report.get('error_count')} 个错误")
            if sb.get("match_ratio", 1) < self.config.min_match_ratio:
                problems.append(
                    f"分镜 #{sb['storyboard_id']} 匹配率 {sb['match_ratio']:.0%} 低于 {self.config.min_match_ratio:.0%}"
                )
        self.result["preflight_problems"] = problems
        if not problems:
            self.set_stage("preflight", "质检通过", 65)
            return
        summary = "；".join(problems[:5])
        if policy == "block":
            raise RuntimeError(f"质检未通过：{summary}")
        if policy == "review":
            raise JobNeedsReview(f"质检发现问题，请在界面里调整分镜后点确认：{summary}")
        self.log("preflight", f"质检有问题但按配置继续：{summary}", "warning")

    # ---- 阶段 5：渲染
    def stage_render(self) -> None:
        output_dir = self._output_dir()
        self.result["output_dir"] = str(output_dir)
        storyboards = self.result.get("storyboards", [])
        if not self.config.render and not self.config.srt:
            self.set_stage("render", "按配置不导出成片", 95)
            return
        total = len(storyboards)
        last_bgm = ""
        for index, sb in enumerate(storyboards, start=1):
            if sb.get("output_path") and Path(sb["output_path"]).exists():
                sb.pop("render_error", None)
                continue  # 断点续跑：已渲染且文件还在的跳过
            sb.pop("output_path", None)
            sb.pop("render_error", None)  # 上一次的记录清掉，按这次结果算
            progress = 65 + int(30 * (index - 1) / max(total, 1))
            name = renderer.safe_name(f"{index:03d}_{self.config.output_prefix}_{sb.get('title') or sb['storyboard_id']}")
            saved = storage.get_storyboard(sb["storyboard_id"])
            if not saved:
                sb["render_error"] = "分镜不存在"
                continue
            if self.config.srt:
                srt_path = output_dir / f"{name}.srt"
                renderer.write_srt(srt_path, saved["data"])
                sb["srt_path"] = str(srt_path)
            if not self.config.render:
                continue
            audio = dict(self.config.audio_settings)
            if self.config.bgm_root and not audio.get("bgm_path"):
                try:
                    pick = bgm.auto_select_bgm(
                        self.config.bgm_root,
                        structure_template=self.config.structure_template,
                        duration_seconds=self.config.duration_seconds,
                        exclude=last_bgm or None,
                    )
                    audio["bgm_path"] = pick.get("bgm_path", "")
                    last_bgm = audio["bgm_path"]
                    sb["bgm_path"] = last_bgm
                except Exception as exc:  # noqa: BLE001 — BGM 失败不影响出片
                    self.log("render", f"BGM 选择失败，无背景音乐继续：{exc}", "warning")
            self.set_stage("render", f"[{index}/{total}] 渲染 {name}.mp4", progress)
            try:
                report = renderer.render_storyboard(
                    {**saved["data"], "_script_text": str(saved.get("script_text") or "")},
                    f"{name}.mp4",
                    output_dir=str(output_dir),
                    width=self.config.width,
                    height=self.config.height,
                    fps=self.config.fps,
                    audio_settings=audio,
                    subtitle_settings=self.config.subtitle_settings,
                )
                storage.save_render(sb["storyboard_id"], report["output_path"], "done", report)
                sb["output_path"] = report["output_path"]
                self.log("render", f"完成：{report['output_path']}")
            except Exception as exc:  # noqa: BLE001 — 单条失败不拖垮整批
                storage.save_render(sb["storyboard_id"], "", "failed", {"error": str(exc)})
                sb["render_error"] = str(exc)
                self.log("render", f"分镜 #{sb['storyboard_id']} 渲染失败：{exc}", "error")
            store.update_job(self.job_id, result=self.result)
        failed = [sb for sb in storyboards if sb.get("render_error")]
        if self.config.render and failed and len(failed) == len(storyboards):
            raise RuntimeError("全部成片渲染失败，详见日志")

    # ---- 阶段 6：报告
    def stage_report(self) -> None:
        output_dir = Path(self.result.get("output_dir") or self._output_dir())
        report_path = output_dir / "workflow_report.json"
        payload = {
            "job_id": self.job_id,
            "name": self.config.name,
            "finished_at": store.now_iso(),
            "config": self.config.model_dump(),
            "result": self.result,
        }
        report_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        self.result["report_path"] = str(report_path)
        self.set_stage("report", f"报告已写入 {report_path}", 100)

    def _output_dir(self) -> Path:
        if self.config.output_dir:
            out = renderer.resolve_output_dir(self.config.output_dir)
        else:
            out = WORKFLOW_OUTPUT_ROOT / f"{time.strftime('%Y%m%d')}_{self.job_id}"
        out.mkdir(parents=True, exist_ok=True)
        return out

    def _summary(self) -> str:
        sbs = self.result.get("storyboards", [])
        ok = sum(1 for sb in sbs if sb.get("output_path"))
        failed = sum(1 for sb in sbs if sb.get("render_error"))
        text = f"完成：{len(sbs)} 个分镜，成片 {ok} 条"
        if failed:
            text += f"，失败 {failed} 条"
        return text


# --------------------------------------------------------------------------- 对外接口


def submit(raw_config: dict[str, Any], source: str = "api", wake: bool = True) -> str:
    config = build_config(raw_config)
    job_id = store.create_job(config.name, config.model_dump(), source=source)
    if wake:
        wake_worker()
    return job_id


def run_job_sync(job_id: str) -> dict[str, Any] | None:
    """命令行用：在当前进程里直接跑一个任务。

    如果网页服务的后台 worker 先领走了这个任务，就改为等待它跑完。
    """
    if store.claim_job(job_id):
        job = store.get_job(job_id)
        if job:
            JobRunner(job).run()
    else:
        while True:
            job = store.get_job(job_id)
            if not job or job["status"] not in store.ACTIVE_STATUSES:
                break
            time.sleep(3)
    return store.get_job(job_id, with_logs=True)


def cancel(job_id: str) -> bool:
    job = store.get_job(job_id)
    if not job:
        return False
    if job["status"] in ("queued", "needs_review", "interrupted"):
        store.update_job(job_id, status="cancelled", cancel_requested=1, message="已取消",
                         finished_at=store.now_iso())
    else:
        store.update_job(job_id, cancel_requested=1, message="正在取消…")
    return True


def retry(job_id: str) -> bool:
    """失败/中断的任务重新排队；已渲染的成片会被跳过。"""
    job = store.get_job(job_id)
    if not job or job["status"] not in ("failed", "interrupted", "cancelled"):
        return False
    result = dict(job.get("result") or {})
    # 匹配阶段没完成时清空分镜，重新跑；否则保留，从质检/渲染继续
    if not result.get("storyboards"):
        result = {}
    elif job.get("stage") in ("render", "report"):
        result["approved"] = True
    store.update_job(job_id, status="queued", error="", cancel_requested=0, message="重新排队", result=result,
                     finished_at=None)
    store.add_log(job_id, "info", "queued", "重新排队")
    wake_worker()
    return True


def approve(job_id: str) -> bool:
    """人工确认质检结果，从渲染阶段继续（会读取最新的分镜，界面里的手动调整会生效）。"""
    job = store.get_job(job_id)
    if not job or job["status"] != "needs_review":
        return False
    result = dict(job.get("result") or {})
    result["approved"] = True
    store.update_job(job_id, status="queued", message="已确认，等待渲染", result=result)
    store.add_log(job_id, "info", "preflight", "人工确认通过")
    wake_worker()
    return True


# --------------------------------------------------------------------------- 后台 worker

_worker_thread: threading.Thread | None = None
_worker_event = threading.Event()
_worker_lock = threading.Lock()


def wake_worker() -> None:
    _worker_event.set()


def _worker_loop() -> None:
    logger.info("workflow worker started")
    while True:
        job = store.claim_next_job()
        if job:
            JobRunner(job).run()
            continue
        _worker_event.wait(timeout=5)
        _worker_event.clear()


def start_worker() -> None:
    global _worker_thread
    with _worker_lock:
        if _worker_thread and _worker_thread.is_alive():
            return
        store.init_db()
        n = store.mark_interrupted_on_startup()
        if n:
            logger.warning("%d 个工作流任务因重启被标记为 interrupted", n)
        _worker_thread = threading.Thread(target=_worker_loop, name="workflow-worker", daemon=True)
        _worker_thread.start()
