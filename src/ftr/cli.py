from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from datetime import date
from pathlib import Path

from pydantic import ValidationError

from ftr.backup import create_backup, restore_backup, verify_backup
from ftr.config import RuntimeSettings, load_settings, load_sources, redact_proxy
from ftr.diagnostics import recover_interrupted, safe_message, task_diagnostics, task_report
from ftr.environment import environment_report
from ftr.models import OperationResponse, SemanticDecision, TaskRequest
from ftr.network import resolve_proxy
from ftr.repair import candidate_report, prepare_candidate
from ftr.repository import Repository
from ftr.research import ResearchContext, ResearchDraft, assess_and_render
from ftr.runtime import Collector, data_lock
from ftr.summary import response_summary, task_list_item


def data_dir() -> Path:
    return load_settings().data_dir


class _BuildVersion(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        from ftr.update_check import local_identity

        print(json.dumps(local_identity()))
        parser.exit()


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="ftr", description="财税公开资料采集（本地演示）")
    root.add_argument(
        "--version", action=_BuildVersion, nargs=0, help="离线显示版本、提交、修改标记和安装类型"
    )
    root.add_argument("--config", type=Path, help="运行配置 YAML；全局参数置于子命令之前")
    root.add_argument("--data-dir", type=Path, help="覆盖运行数据目录")
    commands = root.add_subparsers(dest="command", required=True)
    config = commands.add_parser("config").add_subparsers(dest="action", required=True)
    config.add_parser("show", help="显示配置、来源及网络重试／连续失败／进度／工作台启动超时参数")
    config.add_parser("validate")
    doctor = commands.add_parser("doctor")
    doctor.add_argument("--mode", choices=["local-demo", "governed"], default="local-demo")
    serve = commands.add_parser("serve", help="启动只读政策工作台")
    serve.add_argument("--host")
    serve.add_argument("--port", type=int)
    workbench = commands.add_parser("workbench").add_subparsers(dest="action", required=True)
    for action in ("start", "status", "stop", "background-status", "background-stop"):
        command = workbench.add_parser(action)
        if action == "start":
            command.add_argument("--open", action="store_true")
            command.add_argument(
                "--manage", action="store_true", help="本人回环管理：定时计划与逐条复核"
            )
    collect = commands.add_parser("collect")
    collect.add_argument("--request", type=Path)
    collect.add_argument(
        "--preview", action="store_true", help="预览并冻结栏目、日期口径及预算；不创建数据目录"
    )
    catalog = commands.add_parser("sources", help="查看登记来源与实际验证状态")
    catalog.add_argument("--region")
    catalog.add_argument("--authority")
    catalog.add_argument("--category")
    catalog.add_argument("--ids", nargs="+", help="精确选择来源目录 ID，包含待接入项")
    catalog.add_argument("--view", choices=["summary", "full"], default="full")
    catalog.add_argument("--page", type=int, default=1)
    catalog.add_argument("--page-size", type=int, default=20)
    collect.add_argument("--view", choices=["summary", "full"], default="full")
    collect.add_argument("--progress-mode", choices=["periodic", "summary"])
    collect.add_argument(
        "--urls-file", type=Path, help="官方定向清单JSON数组，含source_id/url/title/topic_id/reason"
    )
    collect.add_argument("--sources", nargs="+", choices=list(load_sources().sources))
    collect.add_argument("--date-from", type=date.fromisoformat)
    collect.add_argument("--date-to", type=date.fromisoformat)
    collect.add_argument(
        "--date-basis",
        choices=["source_listing", "issued_date", "published_date"],
        default=None,
    )
    collect.add_argument(
        "--mode", choices=["initial", "incremental", "backfill", "rescan", "targeted"]
    )
    collect.add_argument("--max-pages", type=int)
    collect.add_argument("--max-documents", type=int)
    collect.add_argument("--idempotency-key")
    task = commands.add_parser("task").add_subparsers(dest="action", required=True)
    listing = task.add_parser("list", help="只读列出任务，供 Agent 关联当前任务")
    listing.add_argument("--state")
    listing.add_argument("--page", type=int, default=1)
    listing.add_argument("--page-size", type=int, default=20)
    listing.add_argument("--view", choices=["summary", "full"], default="full")
    for action in ("status", "report", "missing", "resume", "pause", "cancel"):
        item = task.add_parser(action)
        item.add_argument("--task", required=True)
        if action in ("status", "report", "resume"):
            item.add_argument("--view", choices=["summary", "full"], default="full")
        if action == "resume":
            item.add_argument("--progress-mode", choices=["periodic", "summary"])
    decision = commands.add_parser("decision").add_subparsers(dest="action", required=True)
    decision.add_parser("list").add_argument("--task", required=True)
    decision.add_parser("submit").add_argument("--file", required=True, type=Path)
    search = commands.add_parser("search")
    search.add_argument("--query", required=True)
    search.add_argument("--include-limited", action="store_true")
    search.add_argument(
        "--history", action="store_true", help="显式只读历史与最新待审身份状态，不混入研究"
    )
    for name in ("document", "evidence"):
        subcommands = commands.add_parser(name).add_subparsers(dest="action", required=True)
        subcommands.add_parser("show").add_argument("--id", required=True)
    repair = commands.add_parser("repair").add_subparsers(dest="action", required=True)
    item = repair.add_parser("prepare")
    item.add_argument("--failure", required=True)
    item.add_argument("--patch", required=True, type=Path)
    repair.add_parser("test").add_argument("--candidate", required=True)
    repair.add_parser("context").add_argument("--failure", required=True)
    rule = repair.add_parser("propose-rule")
    rule.add_argument("--failure", required=True)
    rule.add_argument("--file", type=Path, required=True)
    rule = repair.add_parser("test-rule")
    rule.add_argument("--candidate", required=True)
    rule.add_argument("--live", action="store_true", help="原任务范围内真实来源验证；需采集授权")
    repair.add_parser("activate-rule").add_argument("--candidate", required=True)
    repair.add_parser("rollback-rule").add_argument(
        "--source", choices=list(load_sources().sources), required=True
    )
    candidate = commands.add_parser("candidate").add_subparsers(dest="action", required=True)
    candidate.add_parser("report").add_argument("--candidate", required=True)
    research = commands.add_parser("research").add_subparsers(dest="action", required=True)
    prepare = research.add_parser("prepare")
    prepare.add_argument("--query", required=True)
    prepare.add_argument("--context", type=Path, help="研究背景JSON，区分所属期、申报日与指定法源")
    research.add_parser("submit").add_argument("--file", required=True, type=Path)
    from ftr.research_register import add_research_parsers

    add_research_parsers(research)
    research.add_parser("note-add", help="为已保存但未完整读取的附件录入单条原文摘录").add_argument(
        "--file", required=True, type=Path
    )
    research.add_parser("note-confirm", help="人工复核并显式确认附件补录摘要").add_argument(
        "--file", required=True, type=Path
    )
    research.add_parser("notes", help="只读回看资料附件补录历史与原件核验状态").add_argument(
        "--record-id", required=True
    )
    research.add_parser("gaps", help="只读核验问题补证清单与附件预检，不采集不写库").add_argument(
        "--file", required=True, type=Path
    )
    export = commands.add_parser("export")
    export.add_argument("--query", required=True)
    export.add_argument("--output", required=True, type=Path)
    backup = commands.add_parser("backup").add_subparsers(dest="action", required=True)
    backup.add_parser("create").add_argument("--output", required=True, type=Path)
    backup.add_parser("verify").add_argument("--path", required=True, type=Path)
    restore = backup.add_parser("restore")
    restore.add_argument("--path", required=True, type=Path)
    restore.add_argument("--target", required=True, type=Path)
    release = commands.add_parser("release").add_subparsers(dest="action", required=True)
    release.add_parser("status").add_argument(
        "--adapter", choices=list(load_sources().sources), required=True
    )
    update = commands.add_parser("update", help="官方 main 更新检测（仅提醒）").add_subparsers(
        dest="action", required=True
    )
    update.add_parser("check", help="检查更新，默认使用缓存").add_argument(
        "--force", action="store_true", help="绕过缓存重新检查 GitHub"
    )
    from ftr.knowledge.cli import add_parsers

    add_parsers(commands)
    commands.add_parser("schema")
    scheduler = commands.add_parser(
        "scheduler", help="持续回看、定时采集与自动补漏（默认关闭）"
    ).add_subparsers(dest="action", required=True)
    scheduler.add_parser("run", help="前台运行；启用配置后由 systemd 托管").add_argument(
        "--progress-mode", choices=["periodic", "summary"]
    )
    for action in ("status", "preview"):
        command = scheduler.add_parser(action, help="只读查看计划或状态")
        command.add_argument("--view", choices=["summary", "full"], default="full")
        if action == "status":
            command.add_argument("--source", help="只查看一个来源的运行状态")
            command.add_argument("--page", type=int, default=1)
            command.add_argument("--page-size", type=int, default=20)
    scheduler.add_parser("resume", help="处理故障后恢复来源，不清除人工任务标记").add_argument(
        "--source", choices=list(load_sources().sources), required=True
    )
    return root


def run(args: argparse.Namespace) -> OperationResponse:
    if getattr(args, "page", 1) < 1 or not 1 <= getattr(args, "page_size", 20) <= 100:
        raise ValueError("分页参数无效")
    return response_summary(args, _run(args))


def _run(args: argparse.Namespace) -> OperationResponse:
    overrides: dict = {}
    if getattr(args, "data_dir", None) is not None:
        overrides["data_dir"] = args.data_dir
    if args.command == "serve":
        if args.port is not None and not 1 <= args.port <= 65535:
            raise ValueError("端口必须在 1 到 65535 之间")
        overrides["web"] = {
            key: getattr(args, key) for key in ("host", "port") if getattr(args, key) is not None
        }
    if args.command == "collect":
        overrides["collection"] = {
            key: getattr(args, key)
            for key in ("max_pages", "max_documents")
            if getattr(args, key) is not None
        }
    if getattr(args, "progress_mode", None) is not None:
        overrides.setdefault("collection", {})["progress_mode"] = args.progress_mode
    settings = load_settings(getattr(args, "config", None), overrides=overrides)
    root = settings.data_dir
    if args.command in ("knowledge", "wiki"):
        from ftr.knowledge.cli import run as knowledge_run

        return knowledge_run(args, settings)
    effective_proxy = resolve_proxy(settings.network)
    from ftr.update_check import check_for_updates, emit_notice

    if args.command == "update":
        checked = check_for_updates(settings, force=args.force)
        emit_notice(checked)
        return OperationResponse(operation="update check", status="COMPLETED", data=checked)
    if (
        args.command in ("collect", "serve")
        or (args.command == "task" and args.action == "resume")
        or (args.command == "workbench" and args.action == "start")
    ):
        emit_notice(check_for_updates(settings))
    if args.command == "scheduler":
        from ftr.config import SchedulerSettings
        from ftr.management import effective_plan
        from ftr.schedule_plan import SchedulePlan, ScheduleScope
        from ftr.scheduler import preview, resume_source, run_scheduler, status

        plan = effective_plan(root, settings.scheduler)
        settings = settings.model_copy(
            update={"scheduler": SchedulerSettings.model_validate(plan["settings"])}
        )

        if args.action == "run" and settings.scheduler.enabled:
            emit_notice(check_for_updates(settings))
        result = (
            preview(
                SchedulePlan(
                    settings=settings.scheduler,
                    scope=ScheduleScope.model_validate(plan["scope"]),
                )
            )
            if args.action == "preview"
            else status(root, settings.scheduler)
            if args.action == "status"
            else resume_source(root, args.source)
            if args.action == "resume"
            else run_scheduler(settings)
        )
        if args.action == "status" and args.source:
            result["sources"] = [s for s in result["sources"] if s["source_id"] == args.source]
        return OperationResponse(
            operation=f"scheduler {args.action}",
            status=result.get("state", "COMPLETED"),
            data=result,
        )
    if args.command == "config":
        return OperationResponse(
            operation=f"config {args.action}",
            status="COMPLETED",
            data={
                **settings.describe(),
                "valid": True,
                "effective_proxy": redact_proxy(effective_proxy),
            },
        )
    if args.command == "backup" and args.action in ("verify", "restore"):
        backup_result = (
            verify_backup(args.path)
            if args.action == "verify"
            else restore_backup(args.path, args.target)
        )
        return OperationResponse(
            operation=f"backup {args.action}", status="COMPLETED", data=backup_result
        )
    if args.command == "workbench":
        from ftr.workbench import manage

        result = manage(
            root,
            args.action,
            open_browser=getattr(args, "open", False),
            web_settings=settings.web,
            scheduler_settings=settings.scheduler,
            management=getattr(args, "manage", False),
            runtime_settings=settings,
        )
        return OperationResponse(
            operation=f"workbench {args.action}", status=result["state"], data=result
        )
    if args.command == "serve":
        try:
            from ftr.web.app import serve
        except ImportError as exc:
            raise RuntimeError("请先安装 Web 依赖：uv sync --extra web") from exc
        serve(root, settings.web.port, settings.web, settings.scheduler, runtime_settings=settings)
        return OperationResponse(operation="serve", status="STOPPED")
    if (
        args.command == "collect"
        and not args.request
        and (args.date_from is None or args.date_to is None)
    ):
        raise ValueError("采集时间范围未明确：请同时提供 --date-from 和 --date-to")
    if args.command == "task" and args.action in ("pause", "cancel"):
        database = root / "database.sqlite3"
        if not database.is_file():
            raise KeyError("任务数据库不存在")
        with sqlite3.connect(database, timeout=5) as connection:
            field = "cancel_requested" if args.action == "cancel" else "pause_requested"
            cursor = connection.execute(f"UPDATE tasks SET {field}=1 WHERE id=?", (args.task,))
            if cursor.rowcount != 1:
                raise KeyError("任务不存在")
        return OperationResponse(
            operation=f"task {args.action}", task_id=args.task, status="STOP_REQUESTED"
        )
    if args.command == "sources":
        from ftr.sources import catalog_entries

        entries = catalog_entries()
        items = [
            item
            for item in entries
            if (not args.region or item["region"] == args.region)
            and (not args.authority or item["authority_id"] == args.authority)
            and (not args.category or args.category in item["categories"])
            and (not args.ids or item["source_id"] in args.ids)
        ]
        if args.ids:
            known = {item["source_id"] for item in entries}
            if set(args.ids) - known:
                raise ValueError("来源目录 ID 不存在: " + ",".join(sorted(set(args.ids) - known)))
        return OperationResponse(operation="sources", status="COMPLETED", data={"items": items})
    if args.command == "doctor":
        sources = load_sources()
        report = environment_report(settings)
        if args.mode == "governed":
            return OperationResponse(
                operation="doctor",
                status="BLOCKED",
                data={"mode": args.mode, "checks": report},
                errors=[
                    {
                        "code": "GOVERNED_NOT_IMPLEMENTED",
                        "message": "正式权限隔离尚未实施",
                        "retryable": False,
                    }
                ],
            )
        return OperationResponse(
            operation="doctor",
            status="LOCAL_DEMO_READY"
            if report["core_dependencies_ready"] and report["python"]["supported"]
            else "BLOCKED",
            data={
                "mode": args.mode,
                "source_ids": list(sources.sources),
                "data_dir": str(root),
                "checks": report,
                "effective_proxy": redact_proxy(effective_proxy),
            },
            warnings=[
                "此检查只核对本地配置与依赖，不证明浏览器启动、显示连接、真实来源可访问或正式权限隔离"
            ]
            + (
                ["税务浏览器文件缺失，请安装 Chromium 或配置 executable_path"]
                if not report["browser"]["file_exists"]
                else []
            )
            + (
                ["税务有界面采集缺少显示环境，请使用 xvfb-run"]
                if not report["display"]["available"]
                else []
            ),
        )
    if args.command == "schema":
        from ftr.attachment_notes import NoteAddInput, NoteConfirmInput
        from ftr.research_gaps import ResearchGapRequest
        from ftr.research_register import DisposeRequest, RegisterRequest

        return OperationResponse(
            operation="schema",
            status="COMPLETED",
            data={
                "task_request": TaskRequest.model_json_schema(),
                "runtime_settings": RuntimeSettings.model_json_schema(),
                "knowledge_result": __import__(
                    "ftr.knowledge.models", fromlist=["ProcessingResult"]
                ).ProcessingResult.model_json_schema(),
                "semantic_decision": SemanticDecision.model_json_schema(),
                "research_draft": ResearchDraft.model_json_schema(),
                "research_gaps": ResearchGapRequest.model_json_schema(),
                "research_register": RegisterRequest.model_json_schema(),
                "research_dispose": DisposeRequest.model_json_schema(),
                "research_note_add": NoteAddInput.model_json_schema(),
                "research_note_confirm": NoteConfirmInput.model_json_schema(),
                "extraction_rules": __import__(
                    "ftr.rules", fromlist=["Rules"]
                ).Rules.model_json_schema(),
            },
        )
    if args.command == "task" and args.action == "status":
        database = root / "database.sqlite3"
        if not database.is_file():
            raise KeyError("任务数据库不存在")
        with closing(
            sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
        ) as connection:
            connection.row_factory = sqlite3.Row
            # 在同一只读快照内查询，不争用采集进程的独占锁。
            connection.execute("BEGIN")
            row = connection.execute("SELECT state FROM tasks WHERE id=?", (args.task,)).fetchone()
            if row is None:
                raise KeyError(f"任务不存在: {args.task}")
            source_rows = connection.execute(
                "SELECT source_id,state,next_page,discovery_done,pages_count,documents_count "
                "FROM source_runs WHERE task_id=?",
                (args.task,),
            ).fetchall()
            return OperationResponse(
                operation="task status",
                task_id=args.task,
                status=row["state"],
                data={
                    "sources": [dict(source) for source in source_rows],
                    **task_diagnostics(connection, args.task, root),
                    "report": task_report(connection, args.task),
                },
            )
    readonly = (
        args.command in ("search", "document", "evidence", "candidate", "export", "release")
        or (
            args.command == "research"
            and args.action not in ("register", "dispose", "note-add", "note-confirm")
        )
        or (args.command == "decision" and args.action == "list")
        or (args.command == "repair" and args.action == "context")
        or (args.command == "task" and args.action in ("list", "report", "missing"))
    )
    if readonly:
        return read_operation(args, root)
    if args.command == "research" and args.action in ("register", "dispose"):
        from ftr.research_register import run_write_cli

        return run_write_cli(root, args)
    if (
        args.command == "research"
        and args.action in ("note-add", "note-confirm")
        and not (root / "database.sqlite3").is_file()
    ):
        raise FileNotFoundError("任务数据库不存在；请先采集资料")
    request = None
    if args.command == "collect":
        if args.request:
            if any(
                getattr(args, key) is not None
                for key in (
                    "max_pages",
                    "max_documents",
                    "sources",
                    "date_from",
                    "date_to",
                    "date_basis",
                    "mode",
                    "idempotency_key",
                    "urls_file",
                )
            ):
                raise ValueError("--request 不能与来源、日期、预算或幂等参数同时使用")
            request = TaskRequest.model_validate_json(args.request.read_text(encoding="utf-8"))
        else:
            targets = (
                json.loads(args.urls_file.read_text(encoding="utf-8")) if args.urls_file else []
            )
            if not isinstance(targets, list):
                raise ValueError("定向清单须为JSON数组")
            if args.urls_file and not targets:
                raise ValueError("定向清单不能为空")
            request = TaskRequest(
                source_ids=args.sources
                or (
                    list(dict.fromkeys(t["source_id"] for t in targets))
                    if targets
                    else ["mof", "chinatax"]
                ),
                date_from=args.date_from,
                date_to=args.date_to,
                date_basis=args.date_basis or "source_listing",
                mode=args.mode or ("targeted" if targets else "initial"),
                official_urls=targets,
                max_pages=settings.collection.max_pages,
                max_documents=settings.collection.max_documents,
                idempotency_key=args.idempotency_key,
            )
    if args.command == "collect" and args.preview:
        assert request is not None
        from ftr.sources import freeze_scope

        frozen = request.model_copy(
            update={"source_snapshot": freeze_scope(request.source_ids, request.source_snapshot)}
        )
        return OperationResponse(
            operation="collect_preview",
            status="PREVIEW",
            data={
                "request": frozen.model_dump(mode="json"),
                "budget": settings.collection.model_dump(mode="json"),
            },
        )
    with data_lock(root):
        repo = Repository(root)
        try:
            recover_interrupted(repo)
            if args.command in ("collect", "task") or (
                args.command == "repair" and args.action != "context"
            ):
                from ftr.rule_repair import recover

                recover(root, repo)
            if args.command == "collect":
                assert request is not None
                collector = Collector(root, settings, proxy=effective_proxy)
                try:
                    return collector.collect(request)
                finally:
                    collector.close()
            if args.command == "task":
                repo.task(args.task)
                if args.action == "resume":
                    repo.db.execute("UPDATE tasks SET pause_requested=0 WHERE id=?", (args.task,))
                    repo.db.commit()
                    collector = Collector(root, settings, proxy=effective_proxy)
                    try:
                        return collector.resume(args.task)
                    finally:
                        collector.close()
                raise ValueError("未知任务动作")
            if args.command == "decision":
                decision = SemanticDecision.model_validate_json(
                    args.file.read_text(encoding="utf-8")
                )
                record = repo.submit_decision(decision)
                return OperationResponse(
                    operation="decision submit",
                    status=record.quality_state.upper(),
                    data={"record_id": record.record_id},
                )
            if args.command == "research" and args.action in ("note-add", "note-confirm"):
                from ftr.attachment_notes import add_note_from_file, confirm_note_from_file

                result = (
                    add_note_from_file(repo, args.file)
                    if args.action == "note-add"
                    else confirm_note_from_file(repo, args.file)
                )
                return OperationResponse(
                    operation=f"research {args.action}", status="COMPLETED", data=result
                )
            if args.command == "repair":
                from ftr.rule_repair import (
                    activate,
                    rollback,
                    submit,
                    test_candidate,
                )

                if args.action == "propose-rule":
                    result = submit(root, repo, args.failure, args.file)
                    return OperationResponse(
                        operation="repair propose-rule", status=result["state"], data=result
                    )
                if args.action == "test-rule":
                    result = test_candidate(root, repo, args.candidate, settings, live=args.live)
                    return OperationResponse(
                        operation="repair test-rule", status=result["state"], data=result
                    )
                if args.action == "activate-rule":
                    result = activate(root, repo, args.candidate, settings)
                    return OperationResponse(
                        operation="repair activate-rule", status=result["state"], data=result
                    )
                if args.action == "rollback-rule":
                    result = rollback(root, repo, args.source)
                    return OperationResponse(
                        operation="repair rollback-rule", status=result["state"], data=result
                    )
                if args.action == "test":
                    return OperationResponse(
                        operation="repair test",
                        status="BLOCKED",
                        errors=[
                            {
                                "code": "NO_ISOLATION",
                                "message": "未配置合格隔离执行器，禁止运行未知候选代码",
                                "retryable": False,
                            }
                        ],
                    )
                candidate = prepare_candidate(root, repo, args.failure, args.patch)
                return OperationResponse(
                    operation="repair prepare", status="PATCH_PROPOSED", data=candidate
                )
            if args.command == "backup":
                backup_result = create_backup(root, args.output)
                return OperationResponse(
                    operation=f"backup {args.action}", status="COMPLETED", data=backup_result
                )
            raise ValueError("未知命令")
        finally:
            repo.close()


def read_operation(args, root):
    """Query paths do not initialize, migrate, lock or recover the database."""
    if args.command == "release":
        return OperationResponse(
            operation="release status",
            status="BLOCKED",
            data={"adapter": args.adapter, "mode": "local-demo"},
            errors=[
                {"code": "NO_RELEASE_MANAGER", "message": "正式发布器尚未实施", "retryable": False}
            ],
        )
    if args.command == "candidate":
        return OperationResponse(
            operation="candidate report",
            status="COMPLETED",
            data={"markdown": candidate_report(root, args.candidate)},
        )
    if args.command == "research" and args.action == "gaps":
        from ftr.research_gaps import evaluate_research_gaps

        return OperationResponse(
            operation="research gaps",
            status="COMPLETED",
            data=evaluate_research_gaps(root, args.file),
        )
    if args.command == "search":
        from ftr.research_gaps import search_with_diagnostics

        return OperationResponse(
            operation="search",
            status="COMPLETED",
            data=search_with_diagnostics(
                root,
                args.query,
                include_limited=args.include_limited,
                include_history=args.history,
            ),
        )
    repo = Repository(root, readonly=True)
    try:
        if args.command == "task":
            if args.action == "list":
                if args.page < 1 or not 1 <= args.page_size <= 100:
                    raise ValueError("分页参数无效")
                where, params = (" WHERE state=?", [args.state]) if args.state else ("", [])
                total = repo.db.execute("SELECT COUNT(*) FROM tasks" + where, params).fetchone()[0]
                rows = repo.db.execute(
                    "SELECT * FROM tasks" + where + " ORDER BY created_at DESC,id LIMIT ? OFFSET ?",
                    [*params, args.page_size, (args.page - 1) * args.page_size],
                ).fetchall()
                return OperationResponse(
                    operation="task list",
                    status="COMPLETED",
                    data={
                        "items": [
                            task_list_item(row)
                            if args.view == "summary"
                            else task_report(repo.db, row["id"])
                            for row in rows
                        ],
                        "total": total,
                        "page": args.page,
                        "page_size": args.page_size,
                    },
                )
            report = task_report(repo.db, args.task)
            data = (
                report
                if args.action == "report"
                else {
                    "items": report["missing_items"],
                    "failures": report["failures"],
                    "unseen_matches": report["unseen_matches"],
                    "next_step": report["next_step"],
                }
            )
            return OperationResponse(
                operation=f"task {args.action}",
                task_id=args.task,
                status=report["state"],
                data=data,
            )
        if args.command == "decision":
            return OperationResponse(
                operation="decision list",
                task_id=args.task,
                status="COMPLETED",
                data={
                    "decisions": [
                        x.model_dump(mode="json") for x in repo.pending_decisions(args.task)
                    ]
                },
            )
        if args.command == "document":
            return OperationResponse(
                operation="document show",
                status="COMPLETED",
                data={"record": repo.get_document(args.id).model_dump(mode="json")},
            )
        if args.command == "evidence":
            return OperationResponse(
                operation="evidence show",
                status="COMPLETED",
                data={"evidence": repo.get_evidence(args.id).model_dump(mode="json")},
            )
        if args.command == "repair":
            from ftr.rule_repair import failure_context

            return OperationResponse(
                operation="repair context",
                status="COMPLETED",
                data=failure_context(repo, args.failure),
            )
        if args.command == "research" and args.action in ("watch", "list", "show"):
            from ftr.research_register import run_read_command

            return run_read_command(repo, args)
        if args.command == "research" and args.action == "submit":
            draft = ResearchDraft.model_validate_json(args.file.read_text(encoding="utf-8"))
            return OperationResponse(
                operation="research submit",
                status="COMPLETED",
                data=assess_and_render(repo, draft),
            )
        if args.command == "research" and args.action == "notes":
            from ftr.attachment_notes import list_notes

            return OperationResponse(
                operation="research notes",
                status="COMPLETED",
                data=list_notes(repo, args.record_id),
            )
        records = repo.search(args.query, getattr(args, "include_limited", False))
        if args.command == "export":
            if args.output.exists():
                raise FileExistsError("导出目标已存在")
            args.output.parent.mkdir(parents=True, exist_ok=True)
            with args.output.open("x", encoding="utf-8") as handle:
                for record in records:
                    handle.write(record.model_dump_json() + "\n")
            return OperationResponse(
                operation="export",
                status="COMPLETED",
                data={"output": str(args.output), "count": len(records), "format": "jsonl"},
            )
        return OperationResponse(
            operation="research prepare" if args.command == "research" else "search",
            status="COMPLETED",
            data={
                "records": [x.model_dump(mode="json") for x in records],
                **(
                    {
                        "query": args.query,
                        "context": (
                            ResearchContext.model_validate_json(
                                args.context.read_text(encoding="utf-8")
                            )
                            if args.context
                            else ResearchContext()
                        ).model_dump(mode="json"),
                        "research_schema": ResearchDraft.model_json_schema(),
                        "warning": "请独立复核每项陈述的支持性、条件、时点与指定法源，并绑定输入摘要",
                    }
                    if args.command == "research"
                    else {}
                ),
            },
        )
    finally:
        repo.close()


def main() -> None:
    # 固定 JSON 传输编码，避免 Windows 重定向输出受系统代码页影响。
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8")
    args = parser().parse_args()
    try:
        result = run(args)
        code = 0 if result.status != "BLOCKED" else 3
    except ValidationError as exc:
        messages = [
            f"{'.'.join(map(str, e['loc']))}: {e['msg']}"
            for e in exc.errors(include_input=False, include_context=False)
        ]
        result = OperationResponse(
            operation=args.command,
            status="FAILED",
            errors=[
                {
                    "code": "INPUT_ERROR",
                    "message": safe_message("；".join(messages)),
                    "retryable": False,
                    "next_step": "Agent 按 schema 修正字段；sources 应为 source_ids，不扩大来源范围。",
                }
            ],
        )
        code = 2
    except (ValueError, KeyError, FileNotFoundError) as exc:
        result = OperationResponse(
            operation=args.command,
            status="FAILED",
            errors=[
                {
                    "code": getattr(exc, "code", "INPUT_ERROR"),
                    "message": safe_message(exc),
                    "retryable": False,
                    "next_step": "Agent 检查输入和所选资料目录；需要补充或纠正来源/日期时简短澄清，不自动扩大范围。",
                }
            ],
        )
        code = 2
    except Exception as exc:  # noqa: BLE001
        details = getattr(exc, "details", {})
        locked = "数据目录正由另一宿主使用" in str(exc)
        next_step = details.get("next_step") or (
            "等待当前写入任务结束后说“继续”，由 Agent 重试原任务；不要删除锁文件或终止其他宿主。"
            if locked
            else "Agent 查看实际错误和环境检查；确认原因与恢复条件后再重试，未启动任务时不宣称已经采集。"
        )
        result = OperationResponse(
            operation=args.command,
            status="FAILED",
            errors=[
                {
                    "code": details.get("code", "DATA_LOCKED" if locked else "EXECUTION_ERROR"),
                    "message": safe_message(exc),
                    "retryable": True,
                    "next_step": next_step,
                }
            ],
            data=getattr(exc, "details", {}),
        )
        code = 5
    print(result.model_dump_json())
    sys.exit(code)


if __name__ == "__main__":
    main()
