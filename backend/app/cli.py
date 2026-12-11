"""命令行入口：不开浏览器也能一键出片 / 监听文件夹 / 查看任务。

在 backend 目录下运行：

    # 一条台词出 3 个版本
    python -m app.cli run --root "D:\\素材\\A产品" --script 台词.txt --variants 3

    # 一个文件夹里的多条台词各出一条，质检有问题也继续出片
    python -m app.cli run --root "D:\\素材\\A产品" --scripts-dir D:\\台词\\本周 --preflight warn

    # 用完整的 JSON 配置
    python -m app.cli run --config job.json

    # 监听 inbox 文件夹（Ctrl+C 退出）
    python -m app.cli watch --inbox D:\\AI_Video_Auto_Editor\\inbox

    # 查看 / 重试 / 确认任务
    python -m app.cli jobs
    python -m app.cli show <job_id>
    python -m app.cli retry <job_id>
    python -m app.cli approve <job_id>
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path
from typing import Any

from .services import storage, watcher, workflow
from .services import workflow_store as store


def _read(path: Path) -> str:
    for enc in ("utf-8-sig", "gbk"):
        try:
            return path.read_text(encoding=enc).strip()
        except UnicodeDecodeError:
            continue
    return path.read_text(encoding="utf-8", errors="ignore").strip()


def _build_raw(args: argparse.Namespace) -> dict[str, Any]:
    raw: dict[str, Any] = json.loads(_read(Path(args.config))) if args.config else {}
    scripts = list(raw.get("scripts") or [])
    for file in args.script or []:
        path = Path(file)
        scripts.append({"title": path.stem, "script_text": _read(path)})
    if args.scripts_dir:
        for path in sorted(Path(args.scripts_dir).glob("*.txt")):
            scripts.append({"title": path.stem, "script_text": _read(path)})
    if args.text:
        scripts.append({"title": args.name or "命令行台词", "script_text": args.text})
    if scripts:
        raw["scripts"] = scripts
    overrides = {
        "name": args.name,
        "material_root": args.root,
        "reference_video": args.reference_video,
        "variants_per_script": args.variants,
        "duration_seconds": args.duration,
        "structure_template": args.template,
        "preflight": args.preflight,
        "bgm_root": args.bgm_root,
        "output_dir": args.out,
        "scan": args.scan,
    }
    raw.update({k: v for k, v in overrides.items() if v not in (None, "")})
    if args.no_render:
        raw["render"] = False
    return raw


def _print_job(job: dict[str, Any] | None, logs: bool = True) -> None:
    if not job:
        print("任务不存在")
        return
    print(f"\n任务 {job['id']}  [{job['status']}]  {job['message']}")
    if logs:
        for log in job.get("logs", []):
            print(f"  {log['created_at']} {log['level']:7s} {log['stage']:9s} {log['message']}")
    for sb in (job.get("result") or {}).get("storyboards", []):
        line = f"  分镜 #{sb['storyboard_id']} 匹配 {sb.get('matched')}/{sb.get('segments')}"
        if sb.get("output_path"):
            line += f" → {sb['output_path']}"
        if sb.get("render_error"):
            line += f" ✗ {sb['render_error']}"
        print(line)
    if job["status"] == "needs_review":
        print(f"\n质检有问题。调整分镜后运行：python -m app.cli approve {job['id']}")


def cmd_run(args: argparse.Namespace) -> int:
    raw = _build_raw(args)
    job_id = workflow.submit(raw, source="cli", wake=False)
    print(f"已创建任务 {job_id}，开始执行…")
    job = workflow.run_job_sync(job_id)
    _print_job(job)
    return 0 if job and job["status"] == "done" else 1


def cmd_watch(args: argparse.Namespace) -> int:
    workflow.start_worker()
    st = watcher.start(args.inbox or "", args.interval)
    print(f"监听中：{st['inbox']}（把 .txt / .json / 文件夹丢进去即可，Ctrl+C 退出）")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        watcher.stop()
    return 0


def cmd_jobs(args: argparse.Namespace) -> int:
    for job in store.list_jobs(limit=args.limit):
        print(f"{job['id']}  {job['status']:12s} {job['progress']:3d}%  {job['created_at']}  {job['name']}  {job['message']}")
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    _print_job(store.get_job(args.job_id, with_logs=True))
    return 0


def _resume(job_id: str) -> int:
    job = workflow.run_job_sync(job_id)
    _print_job(job)
    return 0 if job and job["status"] == "done" else 1


def cmd_retry(args: argparse.Namespace) -> int:
    if not workflow.retry(args.job_id):
        print("只有失败、中断或已取消的任务可以重试")
        return 1
    return _resume(args.job_id)


def cmd_approve(args: argparse.Namespace) -> int:
    if not workflow.approve(args.job_id):
        print("只有等待确认（needs_review）的任务可以确认")
        return 1
    return _resume(args.job_id)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    storage.init_db()
    store.init_db()

    parser = argparse.ArgumentParser(prog="python -m app.cli", description="AI 视频自动剪辑 · 自动化工作流")
    sub = parser.add_subparsers(dest="cmd", required=True)

    run = sub.add_parser("run", help="一键出片")
    run.add_argument("--config", help="JSON 配置文件（命令行参数会覆盖它）")
    run.add_argument("--root", help="素材目录")
    run.add_argument("--script", action="append", help="台词 .txt，可重复传多个")
    run.add_argument("--scripts-dir", help="台词文件夹，里面每个 .txt 一条")
    run.add_argument("--text", help="直接传一段台词")
    run.add_argument("--reference-video", help="参考成片，自动转写成台词")
    run.add_argument("--variants", type=int, help="每条台词出几个版本")
    run.add_argument("--duration", type=int, help="目标时长（秒）")
    run.add_argument("--template", help="结构模板，如 带货种草")
    run.add_argument("--preflight", choices=["block", "review", "warn", "skip"], help="质检策略")
    run.add_argument("--bgm-root", help="BGM 库目录，自动选歌")
    run.add_argument("--out", help="输出目录（本机绝对路径）")
    run.add_argument("--scan", choices=["auto", "always", "never"], help="素材扫描策略")
    run.add_argument("--name", help="任务名")
    run.add_argument("--no-render", action="store_true", help="只匹配分镜，不渲染")
    run.set_defaults(func=cmd_run)

    watch = sub.add_parser("watch", help="监听 inbox 文件夹")
    watch.add_argument("--inbox", help="默认是项目根目录下的 inbox")
    watch.add_argument("--interval", type=float, default=10.0)
    watch.set_defaults(func=cmd_watch)

    jobs = sub.add_parser("jobs", help="最近的任务")
    jobs.add_argument("--limit", type=int, default=20)
    jobs.set_defaults(func=cmd_jobs)

    for name, func, help_text in (
        ("show", cmd_show, "任务详情和日志"),
        ("retry", cmd_retry, "重试失败 / 中断的任务"),
        ("approve", cmd_approve, "确认质检，继续渲染"),
    ):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("job_id")
        p.set_defaults(func=func)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
