"""批量分镜生成与素材匹配。"""
from __future__ import annotations

import copy
import random
import uuid
from typing import Any

from . import matcher, storage, storyboard as storyboard_service


def build_storyboard_data(
    *,
    title: str,
    duration_seconds: int,
    script_text: str,
    structure_template: str,
    platform: str,
    use_model: bool,
    material_root: str,
    script_segments: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """与 /api/storyboards/generate 相同的分镜生成逻辑。"""
    return storyboard_service.generate_storyboard_data(
        title=title,
        duration_seconds=duration_seconds,
        script_text=script_text,
        structure_template=structure_template,
        platform=platform,
        use_model=use_model,
        material_root=material_root,
        script_segments=script_segments,
    )


def _save_matched_storyboard(
    title: str,
    duration_seconds: int,
    script_text: str,
    data: dict[str, Any],
    *,
    batch_label: str = "",
    batch_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    save_title = f"{title} · {batch_label}".strip(" ·") if batch_label else title
    if batch_info:
        data["batch_group"] = dict(batch_info)
    storyboard_id = storage.save_storyboard(
        save_title,
        duration_seconds,
        script_text,
        data,
    )
    segments = data.get("segments", [])
    matched = sum(1 for seg in segments if seg.get("selected_material_id"))
    result = {
        "storyboard_id": storyboard_id,
        "title": save_title,
        "segments": len(segments),
        "matched": matched,
        "batch_label": batch_label,
    }
    if batch_info:
        result["batch_group"] = dict(batch_info)
    return result


def run_variants_batch(
    *,
    title: str,
    duration_seconds: int,
    script_text: str,
    structure_template: str,
    platform: str,
    use_model: bool,
    material_root: str,
    variant_count: int,
    materials: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """同一文案生成多个随机素材组合版本。"""
    run_seed = random.SystemRandom().randrange(1, 2**63)
    base_data = build_storyboard_data(
        title=title,
        duration_seconds=duration_seconds,
        script_text=script_text,
        structure_template=structure_template,
        platform=platform,
        use_model=use_model,
        material_root=material_root,
    )
    try:
        matched_base = matcher.match_storyboard(
            copy.deepcopy(base_data),
            materials,
        )
    except matcher.FolderRoutingError as exc:
        raise RuntimeError(str(exc)) from exc

    results = [_save_matched_storyboard(
        title, duration_seconds, script_text, matched_base, batch_label="版本 1",
    )]

    for index in range(2, variant_count + 1):
        variant_data = copy.deepcopy(matched_base)
        try:
            rematched = matcher.rematch_materials_only(
                variant_data,
                materials,
                variant_seed=run_seed + index * 9973 + 17,
            )
        except matcher.FolderRoutingError as exc:
            raise RuntimeError(f"版本 {index} 匹配失败：{exc}") from exc
        results.append(_save_matched_storyboard(
            title,
            duration_seconds,
            script_text,
            rematched,
            batch_label=f"版本 {index}",
        ))
    return results


def run_scripts_batch(
    *,
    scripts: list[dict[str, Any]],
    structure_template: str,
    platform: str,
    use_model: bool,
    material_root: str,
    default_duration: int,
    default_title: str,
    materials: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """多个文案依次生成分镜并匹配。"""
    results: list[dict[str, Any]] = []
    run_seed = random.SystemRandom().randrange(1, 2**63)
    valid_scripts = [item for item in scripts if str(item.get("script_text") or "").strip()]
    batch_id = uuid.uuid4().hex[:12]
    for index, item in enumerate(valid_scripts, start=1):
        script_text = str(item.get("script_text") or "").strip()
        if not script_text:
            continue
        title = str(item.get("title") or "").strip() or f"{default_title} {index}"
        duration_seconds = int(item.get("duration_seconds") or default_duration)
        duration_seconds = max(10, min(120, duration_seconds))
        data = build_storyboard_data(
            title=title,
            duration_seconds=duration_seconds,
            script_text=script_text,
            structure_template=structure_template,
            platform=platform,
            use_model=use_model,
            material_root=material_root,
        )
        try:
            matched = matcher.match_storyboard(
                data,
                materials,
                variant_seed=run_seed + index * 131 + 7,
            )
        except matcher.FolderRoutingError as exc:
            raise RuntimeError(f"文案 {index} 匹配失败：{exc}") from exc
        results.append(_save_matched_storyboard(
            title,
            duration_seconds,
            script_text,
            matched,
            batch_label=f"文案 {index}",
            batch_info={
                "id": batch_id,
                "mode": "scripts",
                "index": index,
                "total": len(valid_scripts),
            },
        ))
    return results
