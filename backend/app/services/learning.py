from __future__ import annotations

import re
import subprocess
import time
from pathlib import Path
from typing import Any

from . import llm, storage, transcribe, vision


PROJECT_ROOT = Path(__file__).resolve().parents[3]
LEARN_FRAMES_DIR = PROJECT_ROOT / "work" / "learn_frames"


# --------------------------------------------------------------------------- #
# 台词语段画面打标（AI 语义匹配）
# --------------------------------------------------------------------------- #

def _grab_segment_frames(
    video: Path, start: float, end: float, out_dir: Path, prefix: str, max_frames: int = 2
) -> list[Path]:
    """在台词时间区间 [start, end] 内均匀抽最多 max_frames 帧。

    不再只抽中点帧（容易抽到转场黑帧或与台词语义不符的画面），
    而是抽区间内多帧，让视觉 AI 结合台词文本判断画面标签。
    """
    vision._assert_local_output(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    duration = max(0.1, end - start)
    # 至少 2 帧才有意义，但区间太短就少抽
    n = min(max_frames, max(1, int(duration / 1.0) + 1))
    n = min(n, max_frames)

    frames: list[Path] = []
    for i in range(n):
        # 在区间内均匀取点，避开首尾边界（转场多发于边界）
        if n == 1:
            t = start + duration * 0.5
        else:
            t = start + duration * (i + 0.5) / n
        frame_path = out_dir / f"{prefix}_{i:02d}.jpg"
        # downscale=384：比 480 小 36% 体积，视觉 API 处理更快，识别质量几乎无损
        grabbed = vision.grab_frame(video, t, frame_path, downscale=384)
        if grabbed:
            frames.append(grabbed)
    return frames


def _build_segment_montage(frames: list[Path], output_path: Path) -> Path | None:
    """把任意路径列表的帧拼成一张宫格图（不依赖固定命名约定）。"""
    if not frames:
        return None
    if len(frames) == 1:
        return frames[0]
    import math
    n = len(frames)
    cols = math.ceil(math.sqrt(n))
    rows = math.ceil(n / cols)
    # 用 -i 逐个输入 + hstack/vstack 的方式拼图，避免命名约定限制
    inputs = []
    for f in frames:
        inputs.extend(["-i", str(f)])
    filter_parts = []
    for i in range(n):
        filter_parts.append(f"[{i}:v]")
    # 用 xstack 滤镜按行列排布
    layout = ""
    for idx in range(n):
        r = idx // cols
        c = idx % cols
        layout += f"{c*512}_{r*512}" + ("|" if idx < n - 1 else "")
    filter_complex = "".join(filter_parts) + f"xstack=inputs={n}:layout={layout}[v]"
    cmd = [
        "ffmpeg", "-v", "error", "-y",
        *inputs,
        "-filter_complex", filter_complex,
        "-map", "[v]",
        "-q:v", "3",
        str(output_path),
    ]
    subprocess.run(cmd, capture_output=True)
    return output_path if output_path.exists() else None


def _tag_segment(
    video: Path,
    start: float,
    end: float,
    script_line: str,
    vision_settings: dict[str, Any],
    seg_idx: int,
) -> tuple[list[str], str]:
    """用视觉 AI 给一个台词片段打画面标签 + 生成画面描述句。

    返回 (tags, desc)：
    - tags: 画面标签数组（用于标签命中加分）
    - desc: 画面自然语言描述句（用于 embedding 语义匹配）

    核心改进：不是机械抽中点帧，而是
    1. 在台词时间区间内抽多帧
    2. 拼成宫格图
    3. prompt 同时给出【台词文本】+【画面】，让 AI 结合台词语义判断画面标签 + 描述
    """
    if not llm.is_configured(vision_settings):
        return [], ""

    t_start = time.time()
    prefix = f"{video.stem}_{seg_idx:03d}"
    # max_frames=2：3 帧拼图耗时 + API 处理时间长，2 帧足够语义判断
    frames = _grab_segment_frames(video, start, end, LEARN_FRAMES_DIR, prefix, max_frames=2)
    if not frames:
        return [], ""

    # 拼宫格图：多帧合成一张，视觉调用只传 1 张图（按 1 张计费）
    montage_path = LEARN_FRAMES_DIR / f"{prefix}_montage.jpg"
    image = _build_segment_montage(frames, montage_path) if len(frames) > 1 else frames[0]
    if not image or not image.exists():
        return [], ""

    t_grab = time.time() - t_start

    # prompt 结合台词文本 + 画面，让 AI 做语义匹配
    prompt = (
        f"这是视频片段的画面（可能是多帧拼成的宫格图，按时间从左到右、从上到下排列）。\n"
        f"该片段的台词是：「{script_line}」\n\n"
        "请结合台词内容和画面，分析这个片段。\n"
        "要求：\n"
        "1. tags: 画面标签数组，描述画面实际展示的内容（如：产品展示、人物开场、特写镜头、"
        "使用过程、效果对比、场景过渡、口播讲解等），最多 6 个\n"
        "2. desc: 一句话描述画面内容（如\"主播手持白色洁牙器对准牙齿特写展示水流\"），"
        "要包含主体、动作、场景关键信息，便于后续语义检索\n"
        "3. 结合台词语义判断：如台词提到产品但画面是人物说话，标签应为「口播讲解」而非「产品展示」\n"
        '输出 JSON 格式：{"tags": ["标签1", "标签2"], "desc": "画面描述句"}。只输出 JSON，不要解释。'
    )

    try:
        b64 = vision.encode_frame_base64(image)
        content_parts: list[dict[str, Any]] = [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
        ]
        # 本地视觉模型首次加载权重可能超过 30 秒；常驻后会恢复到正常速度。
        t_api_start = time.time()
        try:
            result_content = llm.chat(
                vision_settings,
                [{"role": "user", "content": content_parts}],
                temperature=0.3,
                max_tokens=256,
                timeout=120,
            )
            tags = vision.parse_vision_tags(result_content)
            desc = vision.parse_vision_desc(result_content)
            print(f"[vision] seg#{seg_idx} 抽帧={t_grab:.1f}s API={time.time()-t_api_start:.1f}s tags={len(tags)} desc={len(desc)}字", flush=True)
            return tags, desc
        except Exception as e:
            print(f"[vision] seg#{seg_idx} 失败 抽帧={t_grab:.1f}s API超时={time.time()-t_api_start:.1f}s err={type(e).__name__}", flush=True)
            return [], ""
    except Exception:
        return [], ""


# --------------------------------------------------------------------------- #
# 学习单个成片 / 批量学习
# --------------------------------------------------------------------------- #

def learn_from_video(
    video_path: str,
    asr_settings: dict[str, Any],
    vision_settings: dict[str, Any],
    *,
    skip_if_learned: bool = True,
    task_id: str | None = None,
) -> dict[str, Any]:
    """学习单个成片：ASR 转写 → 每句台词时间段抽一帧打标 → 存入映射库。

    skip_if_learned=True 时，若该 video_path 已有映射记录，直接返回 skipped=True，不重复处理。
    task_id 不为空时，会实时更新任务表的 message 字段，便于前端看进度。
    """
    video = Path(video_path)
    if not video.exists():
        raise FileNotFoundError(f"视频不存在：{video_path}")

    if skip_if_learned and storage.is_video_learned(str(video)):
        return {
            "video_path": str(video),
            "skipped": True,
            "segment_count": 0,
            "saved_count": 0,
            "lines": [],
        }

    # 1. ASR 转写（复用 transcribe 模块）
    if task_id:
        storage.update_learn_task(task_id, message=f"正在转写音频：{video.name}")
    asr_result = transcribe.transcribe_video(video_path, asr_settings)
    segments = asr_result.get("segments", []) or []

    vision_ok = llm.is_configured(vision_settings)

    # 2. 准备待处理片段（过滤空文本）
    pending: list[tuple[int, dict[str, Any]]] = []
    for idx, seg in enumerate(segments):
        text = (seg.get("text") or "").strip()
        if not text:
            continue
        pending.append((idx, seg))

    # 3. 并行打标：视觉 API 是 IO 密集型，多线程可显著缩短整条视频的总耗时
    #    - 抽帧/拼图用 ffmpeg subprocess（CPU 密集），并发不宜过高，max_workers=4 平衡
    #    - SQLite 写入并发会锁竞争，存库保持串行
    #    - 每个线程用独立 prefix（含 seg_idx），文件不会冲突
    #    - _tag_segment 现在返回 (tags, desc)
    seg_results: dict[int, tuple[list[str], str]] = {}
    if vision_ok and pending:
        from concurrent.futures import ThreadPoolExecutor, as_completed

        def _worker(idx_seg: tuple[int, dict[str, Any]]) -> tuple[int, list[str], str]:
            i, s = idx_seg
            s_start = float(s.get("start") or 0.0)
            s_end = float(s.get("end") or s_start)
            s_text = (s.get("text") or "").strip()
            try:
                tags, desc = _tag_segment(video, s_start, s_end, s_text, vision_settings, i)
                return i, tags, desc
            except Exception:
                return i, [], ""

        if task_id:
            storage.update_learn_task(
                task_id,
                message=f"转写完成 {len(pending)} 段，开始并行打标（2 线程·本地模型）"
            )

        # 本地 Ollama 视觉模型：显存限制，并行 2 个（5GB×2 = 10GB < 12GB）
        max_workers = min(2, len(pending))
        completed_count = 0
        total_segs = len(pending)
        with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="vision") as executor:
            futures = [executor.submit(_worker, item) for item in pending]
            for future in as_completed(futures):
                i, tags, desc = future.result()
                seg_results[i] = (tags, desc)
                completed_count += 1
                if task_id and completed_count % 2 == 0:
                    storage.update_learn_task(
                        task_id,
                        message=f"打标进度 {completed_count}/{total_segs} 段"
                    )
    elif pending and task_id:
        storage.update_learn_task(
            task_id,
            message=f"转写完成 {len(pending)} 段（视觉模型未配置，跳过打标）"
        )

    # 4. 串行存库（按原 segment 顺序，保证映射库连续性）
    #    有 desc 的条目生成 embedding 存库，供后续语义匹配
    saved_ids: list[int] = []
    lines: list[dict[str, Any]] = []
    for idx, seg in pending:
        text = (seg.get("text") or "").strip()
        start = float(seg.get("start") or 0.0)
        end = float(seg.get("end") or start)
        tags, desc = seg_results.get(idx, ([], ""))

        # 有描述句时生成 embedding（复用现有 embedding 通道）
        desc_embedding: list[float] = []
        if desc:
            try:
                from .embeddings import get_text_embedding
                # 同时编码台词和真实画面描述。后续新台词检索时，既能
                # 找到相似说法，也能把参考成片中的实际画面传给匹配 AI。
                desc_embedding = get_text_embedding(
                    f"台词：{text}。同期画面：{desc}"
                )
            except Exception:
                pass  # embedding 服务不可用时不阻塞学习流程

        try:
            mapping_id = storage.save_mapping(
                video_path=str(video),
                script_line=text,
                visual_tags=tags,
                start=start,
                end=end,
                visual_desc=desc,
                desc_embedding=desc_embedding or None,
            )
            saved_ids.append(mapping_id)
            lines.append({
                "id": mapping_id,
                "script_line": text,
                "start": start,
                "end": end,
                "visual_tags": tags,
                "visual_desc": desc,
            })
        except Exception:
            # 单条存库失败不影响后续条目
            continue

    if task_id:
        tagged_count = sum(1 for v in seg_results.values() if v[0])
        desc_count = sum(1 for v in seg_results.values() if v[1])
        storage.update_learn_task(
            task_id,
            message=f"本视频完成：转写 {len(pending)} 段，打标 {tagged_count}，描述 {desc_count}/{len(pending)} 段"
        )

    # 5. 成片画面切子clip入库：每段台词对应的画面是优质素材配对，
    #    切成子clip入库后，后续匹配可直接命中，不用从零找
    clips_added = 0
    for idx, seg in pending:
        tags, _desc = seg_results.get(idx, ([], ""))
        if not tags:
            continue  # 没标签的片段不入库，避免污染素材池
        start = float(seg.get("start") or 0.0)
        end = float(seg.get("end") or start)
        if end - start < 0.5:
            continue  # 太短的片段没价值
        try:
            from .materials import material_from_clip
            clip_material = material_from_clip(
                str(video), start, end, tags
            )
            clip_material["id"] = storage.upsert_material(clip_material)
            clips_added += 1
        except Exception:
            # 切clip失败不影响学习结果（可能是 ffprobe 失败或文件不可达）
            continue

    if clips_added and task_id:
        storage.update_learn_task(
            task_id,
            message=f"本视频完成：转写 {len(pending)} 段，切clip入库 {clips_added} 段"
        )

    return {
        "video_path": str(video),
        "skipped": False,
        "engine": asr_result.get("engine"),
        "language": asr_result.get("language"),
        "segment_count": len(segments),
        "saved_count": len(saved_ids),
        "clips_added": clips_added,
        "lines": lines,
    }


def learn_batch(
    video_paths: list[str],
    asr_settings: dict[str, Any],
    vision_settings: dict[str, Any],
) -> dict[str, Any]:
    """批量学习（同步、阻塞）。单个视频失败不影响其他视频。已学过的视频会被跳过。"""
    results: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    skipped = 0
    total_lines = 0

    for path in video_paths:
        try:
            result = learn_from_video(path, asr_settings, vision_settings)
            if result.get("skipped"):
                skipped += 1
            else:
                results.append(result)
                total_lines += int(result.get("saved_count", 0))
        except FileNotFoundError as exc:
            errors.append({"video_path": path, "error": str(exc)})
        except Exception as exc:
            errors.append({"video_path": path, "error": str(exc)})

    return {
        "total": len(video_paths),
        "successes": len(results),
        "failures": len(errors),
        "skipped": skipped,
        "total_lines": total_lines,
        "results": results,
        "errors": errors,
    }


# --------------------------------------------------------------------------- #
# 异步学习任务（后台线程 + 进度持久化，支持 4000+ 条成片）
# --------------------------------------------------------------------------- #

def run_learn_task(
    task_id: str,
    video_paths: list[str],
    asr_settings: dict[str, Any],
    vision_settings: dict[str, Any],
) -> None:
    """后台线程跑的学习任务。逐个视频处理，每完成一个就更新进度表。

    - 已学过的视频会被跳过（skipped 计数 +1）
    - 任何单个视频失败不影响其他视频
    - 通过 storage.is_learn_task_cancelled 主动检查取消标志
    - 任务结束时把 status 改为 done / cancelled / failed
    """
    total = len(video_paths)
    storage.create_learn_task(task_id, total)

    done = 0
    failed = 0
    skipped = 0
    last_error: str | None = None

    try:
        for path in video_paths:
            # 检查取消标志
            if storage.is_learn_task_cancelled(task_id):
                storage.update_learn_task(
                    task_id,
                    status="cancelled",
                    finished_at=storage.now_iso(),
                    message=f"用户取消，已处理 {done + failed + skipped}/{total}",
                )
                return

            storage.update_learn_task(
                task_id,
                current_video=path,
                message=f"开始处理第 {done + skipped + failed + 1}/{total} 个视频"
            )
            try:
                result = learn_from_video(
                    path, asr_settings, vision_settings, task_id=task_id
                )
                if result.get("skipped"):
                    skipped += 1
                else:
                    done += 1
            except FileNotFoundError as exc:
                failed += 1
                last_error = str(exc)
            except Exception as exc:
                failed += 1
                last_error = str(exc)

            storage.update_learn_task(
                task_id,
                done=done,
                failed=failed,
                skipped=skipped,
                message=last_error,
            )

        storage.update_learn_task(
            task_id,
            status="done",
            finished_at=storage.now_iso(),
            current_video=None,
            message=f"完成：成功 {done}，跳过 {skipped}，失败 {failed}",
        )
    except Exception as exc:
        # 不应触发，但保险起见标记任务为 failed
        storage.update_learn_task(
            task_id,
            status="failed",
            finished_at=storage.now_iso(),
            message=f"任务异常中断：{exc}",
        )


def get_task_status(task_id: str) -> dict[str, Any] | None:
    """读取学习任务状态。"""
    return storage.get_learn_task(task_id)


# --------------------------------------------------------------------------- #
# 映射库查询 / 统计 / 清空
# --------------------------------------------------------------------------- #

def get_mapping_library(
    limit: int = 100,
    offset: int = 0,
    keyword: str | None = None,
    tag: str | None = None,
) -> list[dict[str, Any]]:
    """查询映射库。返回 [{id, video_path, script_line, visual_tags, start, end, created_at}, ...]。"""
    return storage.list_mappings(limit=limit, offset=offset, keyword=keyword, tag=tag)


def get_learning_stats() -> dict[str, Any]:
    """返回 {total_videos, total_lines, total_tags, tag_distribution}。"""
    tag_dist = storage.all_mapping_tags()
    rows = storage.all_mapping_rows()
    video_paths = {row.get("video_path") for row in rows if row.get("video_path")}
    total_tags = sum(tag_dist.values())

    return {
        "total_videos": len(video_paths),
        "total_lines": len(rows),
        "total_tags": total_tags,
        "tag_distribution": dict(
            sorted(tag_dist.items(), key=lambda x: (-x[1], x[0]))
        ),
    }


def clear_library() -> dict[str, Any]:
    """清空映射库。"""
    deleted = storage.clear_mappings()
    return {"deleted": deleted}


# --------------------------------------------------------------------------- #
# 台词 → 画面标签匹配
# --------------------------------------------------------------------------- #

def _normalize_text(text: str) -> str:
    """归一化：只保留中文/英文/数字，去掉标点空白，转小写。"""
    return re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]+", "", (text or "").lower())


def _char_bigrams(text: str) -> set[str]:
    """字符级 bigram 集合。短于 2 字时退化为单字。"""
    s = _normalize_text(text)
    if len(s) < 2:
        return {s} if s else set()
    return {s[i : i + 2] for i in range(len(s) - 1)}


def _bigram_score(query: str, candidate: str) -> float:
    """bigram Jaccard 相似度（embedding 不可用时的兜底）。"""
    q = _char_bigrams(query)
    c = _char_bigrams(candidate)
    if not q or not c:
        return 0.0
    inter = q & c
    if not inter:
        return 0.0
    union = q | c
    return len(inter) / len(union) if union else 0.0


def match_line_to_visuals(line_text: str, limit: int = 5) -> dict[str, Any]:
    """对一句台词文本，在映射库中找最相似的条目，返回它们 visual_tags 的并集。

    匹配策略（双路，优先语义）：
    1. embedding 语义匹配：台词 embedding ↔ 映射库 desc_embedding 做 cosine（主路径）
    2. bigram 字符匹配兜底：embedding 不可用或映射库无 embedding 时退化
    """
    rows = storage.all_mapping_rows()
    if not rows or not (line_text or "").strip():
        return {"tags": [], "matches": []}

    # 尝试生成台词 embedding（主路径）
    query_emb: list[float] = []
    try:
        from .embeddings import get_text_embedding, cosine_similarity
        query_emb = get_text_embedding(line_text)
    except Exception:
        query_emb = []

    scored: list[tuple[float, dict[str, Any]]] = []
    for row in rows:
        candidate = row.get("script_line", "")
        row_emb = row.get("desc_embedding") or []

        if query_emb and row_emb:
            # 主路径：embedding cosine 相似度
            score = cosine_similarity(query_emb, row_emb)
        else:
            # 兜底：bigram 字符匹配
            score = _bigram_score(line_text, candidate)

        threshold = 0.35 if (query_emb and row_emb) else 0.06
        if score >= threshold:
            scored.append((score, row))

    scored.sort(key=lambda x: x[0], reverse=True)
    top = scored[:limit]

    # 标签按出现频次聚合
    tag_counter: dict[str, int] = {}
    for _score, row in top:
        for tag in row.get("visual_tags", []):
            tag = str(tag).strip()
            if tag:
                tag_counter[tag] = tag_counter.get(tag, 0) + 1

    sorted_tags = [tag for tag, _ in sorted(tag_counter.items(), key=lambda x: (-x[1], x[0]))]

    matches = [
        {
            "id": row.get("id"),
            "video_path": row.get("video_path"),
            "script_line": row.get("script_line"),
            "visual_tags": row.get("visual_tags", []),
            "visual_desc": row.get("visual_desc", ""),
            "start": row.get("start"),
            "end": row.get("end"),
            "score": round(score, 4),
            "match_type": "embedding" if (query_emb and row.get("desc_embedding")) else "bigram",
        }
        for score, row in top
    ]

    return {"tags": sorted_tags, "matches": matches}
