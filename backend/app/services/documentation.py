"""把软件内的重要对话和决策沉淀到本地 Markdown。

该模块不接触共享盘，只更新项目 docs 目录。session-notes 永远追加；
decisions/changelog 采用追加方式，便于追溯。
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[3]
DOCS_ROOT = PROJECT_ROOT / "docs"
SESSION_ROOT = DOCS_ROOT / "session-notes"


def _append(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(text)


def _items(values: list[str]) -> str:
    clean = [str(value).strip() for value in values if str(value).strip()]
    return "\n".join(f"- {value}" for value in clean) if clean else "- 无"


def record_session(
    *,
    user_intent: str,
    new_requirements: list[str] | None = None,
    decisions: list[str] | None = None,
    todos: list[str] | None = None,
    changes: list[str] | None = None,
    context: dict[str, Any] | None = None,
) -> str:
    now = datetime.now()
    stamp = now.strftime("%Y-%m-%d-%H%M%S-%f")
    date_text = now.strftime("%Y-%m-%d %H:%M:%S")
    session_path = SESSION_ROOT / f"{stamp}.md"
    content = f"""# 会话记录 {date_text}

## 用户意图

{user_intent.strip()}

## 新需求

{_items(new_requirements or [])}

## 本次决策

{_items(decisions or [])}

## 已完成改动

{_items(changes or [])}

## 后续任务

{_items(todos or [])}
"""
    if context:
        content += "\n## 上下文\n\n" + _items([f"{key}: {value}" for key, value in context.items()]) + "\n"
    session_path.parent.mkdir(parents=True, exist_ok=True)
    session_path.write_text(content, encoding="utf-8")

    if decisions:
        _append(DOCS_ROOT / "decisions.md", f"\n## {date_text}\n\n{_items(decisions)}\n")
    if changes:
        _append(DOCS_ROOT / "changelog.md", f"\n## {date_text}\n\n{_items(changes)}\n")
    return str(session_path)


def try_record_session(**kwargs: Any) -> str:
    """文档沉淀失败不能阻断剪辑主流程。"""
    try:
        return record_session(**kwargs)
    except OSError:
        return ""
