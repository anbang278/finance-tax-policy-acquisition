"""Deterministic CLI views. Full evidence and frozen requests remain in their owners."""

from __future__ import annotations


def pick(value: dict, keys: tuple[str, ...]) -> dict:
    return {key: value[key] for key in keys if key in value}


def page_items(items: list, page: int, page_size: int) -> dict:
    if page < 1 or not 1 <= page_size <= 100:
        raise ValueError("分页参数无效")
    start = (page - 1) * page_size
    selected = items[start : start + page_size]
    return {
        "items": selected,
        "total": len(items),
        "page": page,
        "page_size": page_size,
        "omitted_count": len(items) - len(selected),
    }


def source_summary(item: dict) -> dict:
    return pick(
        item,
        (
            "source_id",
            "name",
            "authority_id",
            "region",
            "categories",
            "channel",
            "listing_date_kind",
            "selectable",
            "collectable",
            "verification_status",
        ),
    )


def request_summary(request: dict) -> dict:
    result = pick(
        request,
        (
            "source_ids",
            "date_from",
            "date_to",
            "date_basis",
            "mode",
            "max_pages",
            "max_documents",
        ),
    )
    if request.get("official_urls"):
        result["official_url_count"] = len(request["official_urls"])
    return result


def examples(
    items: list[dict],
    fields: tuple[str, ...] = (
        "source_id",
        "kind",
        "title",
        "label",
        "url",
        "state",
        "date_basis",
        "reason",
        "record_id",
    ),
) -> dict:
    return {
        "count": len(items),
        "examples": [pick(item, fields) for item in items[:3]],
        "omitted_count": max(0, len(items) - 3),
    }


def failure_summary(failures: list[dict]) -> dict:
    active = [failure for failure in failures if not failure["resolved"]]
    grouped: dict[tuple, list] = {}
    for failure in active:
        grouped.setdefault((failure["source_id"], failure["category"]), []).append(failure)
    fields = ("failure_id", "stage", "label", "reason", "certainty", "next_step")
    return {
        "active_count": len(active),
        "resolved_count": len(failures) - len(active),
        "groups": [
            {
                "source_id": source,
                "category": category,
                "count": len(items),
                "examples": [pick(item, fields) for item in items[:3]],
                "omitted_count": max(0, len(items) - 3),
            }
            for (source, category), items in sorted(grouped.items())
        ],
    }


def _summary_sources(report: dict) -> list[dict]:
    """Keep review (current) and review_at_task without duplicating review_current."""
    return [
        {
            key: value
            for key, value in source.items()
            if key not in ("coverage_reason", "discovery_strategy", "review_current")
        }
        for source in report["sources"]
    ]


def report_summary(report: dict) -> dict:
    task_id = report["task_id"]
    return {
        **pick(
            report,
            (
                "task_id",
                "state",
                "unseen_matches",
                "completion",
                "stop_reasons",
                "next_step",
                "view",
                "active_failure_count",
            ),
        ),
        "sources": _summary_sources(report),
        "request": request_summary(report["request"]),
        "bound_version_count": len(report.get("document_versions", [])),
        "follow_up_version_count": sum(
            len(item.get("follow_up_versions", [])) for item in report.get("document_versions", [])
        ),
        "unknown_versions": examples(report.get("unknown_versions", [])),
        "date_unknown_items": examples(
            report.get("date_unknown_items", []), ("source_id", "record_id", "date_basis")
        ),
        "missing_items": examples(report["missing_items"]),
        "content_limits": examples(report["content_limits"]),
        "failures": failure_summary(report["failures"]),
        "detail_argv": ["task", "report", "--task", task_id, "--view", "full"],
    }


def task_list_item(row) -> dict:
    import json

    return {
        "task_id": row["id"],
        "state": row["state"],
        "created_at": row["created_at"],
        **request_summary(json.loads(row["request_json"])),
    }


def scheduler_preview_summary(value: dict) -> dict:
    return pick(
        value,
        (
            "settings",
            "scope",
            "sources",
            "next_run_at",
            "next_window",
            "startup_window",
            "upcoming",
        ),
    )


def scheduler_status_summary(value: dict, page: int, page_size: int) -> dict:
    result = pick(
        value,
        (
            "state",
            "settings",
            "scope",
            "config_source",
            "config_matches",
            "revision",
            "applied_revision",
            "last_check_at",
            "next_run_at",
            "next_window",
            "heartbeat_fresh",
        ),
    )
    heartbeat = value.get("heartbeat")
    result["heartbeat"] = pick(heartbeat, ("at", "running", "activity")) if heartbeat else None
    sources = []
    for source in value["sources"]:
        item = pick(
            source,
            (
                "source_id",
                "active_task_id",
                "last_task_id",
                "paused_reason",
                "user_paused",
                "scope_removed",
                "retry_count",
                "no_progress_count",
                "next_attempt_at",
                "last_result",
                "next_step",
            ),
        )
        pending = source.get("pending_window")
        item["pending_window"] = (
            pick(pending, ("date_from", "date_to", "slot")) if pending else None
        )
        report = source.get("report")
        if report:
            item["report"] = {
                **pick(
                    report, ("task_id", "state", "completion", "stop_reasons", "unseen_matches")
                ),
                "sources": _summary_sources(report),
                "missing_count": len(report["missing_items"]),
                "content_limit_count": len(report["content_limits"]),
                "unknown_version_count": len(report.get("unknown_versions", [])),
                "date_unknown_count": len(report.get("date_unknown_items", [])),
                "failures": failure_summary(report["failures"]),
                "detail_argv": ["task", "report", "--task", report["task_id"], "--view", "full"],
            }
        sources.append(item)
    result["source_counts"] = {
        "total": len(sources),
        "paused": sum(bool(s.get("paused_reason") or s.get("user_paused")) for s in sources),
        "active": sum(bool(s.get("active_task_id")) for s in sources),
    }
    result["sources"] = page_items(sources, page, page_size)
    return result


def scheduler_event(value: dict) -> dict:
    """Whitelist public event facts instead of serializing scheduler source state."""
    return pick(
        value,
        (
            "state",
            "source_id",
            "active_task_id",
            "last_task_id",
            "paused_reason",
            "retry_count",
            "no_progress_count",
            "next_attempt_at",
            "last_result",
        ),
    )


def response_summary(args, response):
    if getattr(args, "view", "full") != "summary":
        return response
    data = response.data
    if args.command == "sources":
        data = page_items(
            [source_summary(item) for item in data["items"]], args.page, args.page_size
        )
    elif args.command == "scheduler":
        data = (
            scheduler_status_summary(data, args.page, args.page_size)
            if args.action == "status"
            else scheduler_preview_summary(data)
        )
    elif args.command == "collect" and args.preview:
        request = data["request"]
        data = {
            "request_summary": request_summary(request),
            "budget": data["budget"],
            "sources": [
                {"source_id": source, **pick(item["config"], ("name", "listing_date_kind"))}
                for source, item in request["source_snapshot"].items()
            ],
            "full_preview_hint": "沿用本次来源、日期和预算，将 --view 改为 full 获取完整请求",
            "request_file_compatible": False,
        }
    elif args.command == "task" and args.action == "list":
        return response
    elif args.command == "task" and args.action == "report":
        data = report_summary(data)
    elif "report" in data:
        data = {**data, "report": report_summary(data["report"])}
        if data.get("resume_argv"):
            data["resume_argv"] = [*data["resume_argv"], "--view", "summary"]
            if getattr(args, "progress_mode", None):
                data["resume_argv"] += ["--progress-mode", args.progress_mode]
        if "failure_ids" in data:
            data["failure_count"] = len(data["failure_ids"])
            data["failure_ids"] = data["failure_ids"][:3]
    if response.warnings:
        data = {
            **data,
            "warning_count": len(response.warnings),
            "warnings_omitted_count": max(0, len(response.warnings) - 3),
        }
    return response.model_copy(update={"data": data, "warnings": response.warnings[:3]})
