from __future__ import annotations

import io
import json
import logging
import os
import signal
import sqlite3
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import portalocker
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright
from pypdf import PdfReader

from ftr.adapters.chinatax import ChinataxAdapter
from ftr.adapters.common import canonical_url, parse_detail
from ftr.adapters.mof import MofAdapter
from ftr.browser import launch_browser
from ftr.config import RuntimeSettings, SourceConfig, load_sources, redact_proxy
from ftr.diagnostics import safe_message, safe_url, task_report
from ftr.evidence import EvidenceStore
from ftr.models import (
    DecisionRequest,
    DiscoveredRef,
    DocumentRecord,
    OperationResponse,
    TaskRequest,
    digest,
    new_id,
)
from ftr.network import (
    AccessBlocked,
    BoundedClient,
    BrowserSessionClient,
    BudgetReached,
    TransientFailure,
    browser_proxy,
    check_url,
    resolve_proxy,
    shared_host_requests,
)
from ftr.repository import Repository
from ftr.rules import ListingPageMeta, Rules, StructureDrift, active_rules, extract_listing_page
from ftr.sources import resolve_source


class PdfWarnings(logging.Handler):
    def __init__(self):
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record):
        self.messages.append(record.getMessage())


_PROXY_UNSET = object()


@contextmanager
def data_lock(data_dir: Path) -> Iterator[None]:
    data_dir.mkdir(parents=True, exist_ok=True)
    with (data_dir / ".runtime.lock").open("a+b") as handle:
        try:
            portalocker.lock(handle, portalocker.LOCK_EX | portalocker.LOCK_NB)
        except portalocker.exceptions.LockException as exc:
            raise RuntimeError("数据目录正由另一宿主使用") from exc
        try:
            yield
        finally:
            portalocker.unlock(handle)


def drain_private_context(context):
    """Stop collector-owned pages before detaching interrupted routes."""
    # Waiting on synchronous route callbacks can deadlock during interruption.
    # Stop request producers while their guards are still installed.
    for page in context.pages:
        with suppress(PlaywrightError):
            page.close(run_before_unload=False)
    with suppress(PlaywrightError):
        context.unroute_all(behavior="ignoreErrors")


class Collector:
    def __init__(
        self,
        data_dir: Path,
        settings: RuntimeSettings | None = None,
        *,
        proxy: object = _PROXY_UNSET,
        rule_overrides: dict[str, Rules] | None = None,
        detail_limit: int | None = None,
        stop_event: threading.Event | None = None,
    ):
        self.settings = settings or RuntimeSettings(data_dir=data_dir)
        selected = resolve_proxy(self.settings.network) if proxy is _PROXY_UNSET else proxy
        assert selected is None or isinstance(selected, str)
        self.proxy = selected
        self.data_dir = data_dir
        self.repo = Repository(data_dir)
        self.evidence = EvidenceStore(data_dir)
        self.sources = load_sources().sources
        self.rules: dict[str, Rules] = {}
        self.rule_overrides = rule_overrides or {}
        self.adapters: dict = {}
        self._host_requests = shared_host_requests(str(data_dir.resolve()))
        self.failure_ids: list[str] = []
        self.processed_documents = 0
        self.incomplete_documents = 0
        self.detail_limit = detail_limit
        self.stop_event = stop_event
        self.detail_attempts = 0
        self._transient_streak: dict[str, int] = {}
        self._interrupted = False
        self._progress_snapshot: dict = {}
        self._stop_reasons: list[str] = []

    def make_adapter(self, source_id, config, client, page=None):
        """One factory for discovery, targeted collection, and recovery."""
        if config.adapter == "mof":
            return MofAdapter(config, client)
        if config.adapter == "chinatax":
            return ChinataxAdapter(
                config, page, client, timeout_seconds=self.settings.browser.timeout_seconds
            )
        from ftr.adapters.public import PublicAdapter

        return PublicAdapter(
            source_id,
            config,
            client,
            page=page,
            timeout_seconds=self.settings.browser.timeout_seconds,
        )

    def close(self) -> None:
        self.repo.close()

    def collect(self, request: TaskRequest, *, trusted_snapshot: bool = False) -> OperationResponse:
        task_id = self.repo.create_task(request, trusted_snapshot=trusted_snapshot)
        return self.resume(task_id)

    def resume(self, task_id: str, *, bounded_source: str | None = None) -> OperationResponse:
        finished = threading.Event()
        self._interrupted = False
        self._stop_reasons = []
        self.failure_ids = []
        self.processed_documents = 0
        self.incomplete_documents = 0
        self.detail_attempts = 0
        self._transient_streak = {}
        self._progress_phase = None
        self._progress_failures: set[tuple[str, str, str]] = set()
        self._progress_started = time.monotonic()
        counts = dict(
            self.repo.db.execute(
                "SELECT state,COUNT(*) FROM discovered WHERE task_id=? GROUP BY state", (task_id,)
            )
        )
        runs = self.repo.db.execute(
            "SELECT source_id,next_page,pages_count FROM source_runs WHERE task_id=?", (task_id,)
        ).fetchall()
        self._progress_snapshot = {
            "task_id": task_id,
            "stage": "starting",
            "discovered": sum(counts.values()),
            "saved": counts.get("SAVED", 0),
            "failed": counts.get("FAILED", 0),
            "pages": sum(run["pages_count"] for run in runs),
            "last_checkpoint": {
                "source_next_pages": {run["source_id"]: run["next_page"] for run in runs},
                "at": datetime.now(UTC).isoformat(),
            },
        }
        previous = {}
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGINT, signal.SIGTERM):
                previous[signum] = signal.getsignal(signum)
                signal.signal(signum, self._interrupt)
        reporter = threading.Thread(target=self._report_progress, args=(finished,), daemon=True)
        periodic = self.settings.collection.progress_mode == "periodic"
        if periodic:
            reporter.start()
        else:
            self._summary_progress("batch_started", task_id=task_id)
        try:
            return self._resume(task_id, bounded_source=bounded_source)
        except KeyboardInterrupt:
            self.repo.set_task_state(task_id, "PARTIAL")
            self.repo.audit(task_id, "batch_stopped", {"reasons": ["INTERRUPTED"]})
            return OperationResponse(
                operation="collect",
                task_id=task_id,
                status="PARTIAL",
                data={
                    "stop_reasons": ["INTERRUPTED"],
                    "resume_argv": self._resume_argv(task_id),
                    "report": task_report(self.repo.db, task_id),
                },
            )
        finally:
            finished.set()
            if periodic:
                reporter.join(timeout=1)
            else:
                self._summary_progress(
                    "batch_finished",
                    task_id=task_id,
                    state=self.repo.task(task_id)["state"],
                    processed_documents=self.processed_documents,
                    failure_count=len(self.failure_ids),
                    stop_reasons=list(dict.fromkeys(self._stop_reasons)),
                )
            for signum, handler in previous.items():
                signal.signal(signum, handler)

    def _interrupt(self, signum, frame):
        self._interrupted = True
        if self.stop_event is not None:
            self.stop_event.set()

    def _summary_progress(self, event, **facts):
        if self.settings.collection.progress_mode == "summary":
            print(
                "ftr progress " + json.dumps({"event": event, **facts}, ensure_ascii=False),
                file=sys.stderr,
                flush=True,
            )

    def _report_progress(self, finished):
        while not finished.wait(self.settings.collection.progress_interval_seconds):
            snapshot = {
                **self._progress_snapshot,
                "elapsed_seconds": round(time.monotonic() - self._progress_started, 1),
            }
            print(
                "ftr progress " + json.dumps(snapshot, ensure_ascii=False),
                file=sys.stderr,
                flush=True,
            )

    def _resume_argv(self, task_id):
        args = [sys.executable, "-m", "ftr.cli"]
        if self.settings._config_path:
            args += ["--config", str(self.settings._config_path)]
        return args + [
            "--data-dir",
            str(self.data_dir.resolve()),
            "task",
            "resume",
            "--task",
            task_id,
        ]

    def _checkpoint(self, task_id, source_id, started):
        row = self.repo.task(task_id)
        if self.stop_event is not None and self.stop_event.is_set():
            self._interrupted = True
        if self._interrupted:
            raise BudgetReached("收到中断信号，检查点已保留", "INTERRUPTED")
        if row["cancel_requested"]:
            raise BudgetReached("收到取消请求", "CANCEL_REQUESTED")
        if row["pause_requested"]:
            raise BudgetReached("收到暂停请求", "PAUSE_REQUESTED")
        if time.monotonic() - started >= self.settings.collection.max_duration_seconds:
            raise BudgetReached("达到本次采集时间预算，请续跑")
        counts = dict(
            self.repo.db.execute(
                "SELECT state,COUNT(*) FROM discovered WHERE task_id=? GROUP BY state", (task_id,)
            )
        )
        run = self.repo.source_run(task_id, source_id)
        self._progress_snapshot = {
            "task_id": task_id,
            "source_id": source_id,
            "discovered": sum(counts.values()),
            "saved": counts.get("SAVED", 0),
            "failed": counts.get("FAILED", 0),
            "pages": run["pages_count"],
            "last_checkpoint": {"next_page": run["next_page"], "at": datetime.now(UTC).isoformat()},
            "stage": getattr(self, "_request_stage", "checkpoint"),
        }
        phase = (source_id, self._progress_snapshot["stage"])
        if phase != getattr(self, "_progress_phase", None):
            self._progress_phase = phase
            self._summary_progress(
                "phase_changed", task_id=task_id, source_id=source_id, stage=phase[1]
            )

    def _network_request(self, task_id, source_id, started, url, client=None):
        self._checkpoint(task_id, source_id, started)
        self._last_request_url = url
        if client is not None:
            remaining = self._remaining_bytes(task_id, source_id)
            if remaining <= 0:
                raise BudgetReached("达到来源或整批下载预算")
            client.max_bytes = self.settings.network.max_file_bytes
            client.remaining_bytes = remaining
        if self.detail_limit is not None:
            if self._request_stage == "discover":
                if self._list_attempts >= 1:
                    raise BudgetReached("达到有界验证的列表请求上限")
                self._list_attempts += 1
            else:
                if self.detail_attempts >= self.detail_limit:
                    raise BudgetReached("达到有界验证的详情请求上限")
                self.detail_attempts += 1

    def _resume(self, task_id: str, *, bounded_source: str | None = None) -> OperationResponse:
        self._active_task = task_id
        task = self.repo.task(task_id)
        request = TaskRequest.from_saved(task["request_json"])
        all_source_ids = list(request.source_ids)
        if bounded_source:
            request = request.model_copy(
                update={"source_ids": [bounded_source], "max_pages": 1, "max_documents": 2}
            )
        if task["cancel_requested"]:
            return OperationResponse(
                operation="collect",
                task_id=task_id,
                status="CANCELLED",
                data={
                    "stop_reasons": ["CANCEL_REQUESTED"],
                    "report": task_report(self.repo.db, task_id),
                },
            )
        self.repo.set_task_state(task_id, "RUNNING")
        self.repo.audit(
            task_id,
            "runtime_config",
            {
                "settings": self.settings.public_dict(),
                "effective_proxy": redact_proxy(self.proxy),
            },
        )
        started = time.monotonic()
        self._budget_baseline: dict[str, sqlite3.Row] = {
            source_id: self.repo.source_run(task_id, source_id) for source_id in request.source_ids
        }
        warnings: list[str] = []
        with ExitStack() as stack:
            browser = None
            try:
                for source_id in request.source_ids:
                    try:
                        config = resolve_source(source_id, request.source_snapshot)
                        if config.adapter in ("mof", "chinatax"):
                            self.rules[source_id] = self.rule_overrides.get(
                                source_id
                            ) or active_rules(self.data_dir, source_id)
                    except (ValueError, RuntimeError, OSError) as exc:
                        self._last_request_url = (
                            self.sources[source_id].entry if source_id in self.sources else ""
                        )
                        self._failure(task_id, source_id, exc, "discover")
                        warnings.append(f"{source_id}: {safe_message(exc)}")
                        self._stop_reasons.append("SOURCE_FAILURE")
                        continue
                    direct_targeted = request.mode == "targeted" and config.adapter == "chinatax"
                    client: BoundedClient | BrowserSessionClient
                    client = (
                        BrowserSessionClient(
                            config.allowed_hosts, settings=self.settings.network, proxy=self.proxy
                        )
                        if config.adapter in ("chinatax", "public_browser") and not direct_targeted
                        else BoundedClient(
                            config.allowed_hosts, settings=self.settings.network, proxy=self.proxy
                        )
                    )
                    client.host_requests = self._host_requests
                    self._list_attempts = 0
                    self._request_stage = "discover"
                    self._last_request_url = config.entry
                    client.checkpoint = lambda source_id=source_id: self._checkpoint(
                        task_id, source_id, started
                    )
                    client.before_request = lambda url, source_id=source_id, client=client: (
                        self._network_request(task_id, source_id, started, url, client)
                    )
                    adapter: Any = None
                    page = None
                    context = None
                    try:
                        self._checkpoint(task_id, source_id, started)
                        if config.adapter == "mof":
                            assert isinstance(client, BoundedClient)
                            adapter = self.make_adapter(source_id, config, client)
                            page = None
                        elif config.adapter == "public_html":
                            adapter = self.make_adapter(source_id, config, client)
                        elif direct_targeted:
                            adapter = None
                            page = None
                        else:
                            if browser is None:
                                try:
                                    if (
                                        sys.platform.startswith("linux")
                                        and not self.settings.browser.headless
                                        and not os.environ.get("DISPLAY")
                                        and not os.environ.get("WAYLAND_DISPLAY")
                                    ):
                                        raise RuntimeError(
                                            "缺少显示环境，请使用 xvfb-run 启动税务采集"
                                        )
                                    playwright = stack.enter_context(sync_playwright())
                                    browser, _selected = launch_browser(
                                        playwright,
                                        self.settings.browser,
                                        proxy=browser_proxy(self.proxy),
                                        args=["--no-proxy-server"] if self.proxy is None else [],
                                    )
                                except PlaywrightError as exc:
                                    raise RuntimeError(
                                        "无法启动浏览器访问税务站，请检查安装与显示环境"
                                    ) from exc
                            assert isinstance(client, BrowserSessionClient)
                            if config.adapter == "public_browser":
                                context = browser.new_context(service_workers="block")
                                page = context.new_page()
                                client.public_browser_service_workers_blocked = True
                                adapter = self.make_adapter(source_id, config, client, page)
                            else:
                                page = browser.new_page()
                                adapter = self.make_adapter(source_id, config, client, page)
                        if adapter is not None:
                            self.adapters[source_id] = adapter
                            if source_id in self.rules:
                                adapter.rules = self.rules[source_id]
                        else:
                            self.adapters.pop(source_id, None)
                        self.repo.audit(
                            task_id,
                            "rule_version",
                            {
                                "source_id": source_id,
                                "version": self.rules[source_id].version
                                if source_id in self.rules
                                else config.registry_version,
                            },
                        )
                        self._run_source(
                            task_id,
                            request,
                            source_id,
                            config,
                            client,
                            adapter,
                            page,
                            started,
                            warnings,
                        )
                    except (AccessBlocked, BudgetReached, ValueError, RuntimeError) as exc:
                        if isinstance(exc, BudgetReached):
                            self._stop_reasons.append(exc.code)
                            warnings.append(f"{source_id}: {exc}")
                            continue
                        self._stop_reasons.append(
                            "TRANSIENT_NETWORK"
                            if isinstance(exc, TransientFailure)
                            else "SOURCE_FAILURE"
                        )
                        snapshot = getattr(adapter, "last_response", None)
                        evidence_id = None
                        failure_url = None
                        if snapshot and isinstance(exc, StructureDrift):
                            raw, url, media, _page_number = snapshot
                            failure_url = url
                            if not getattr(self, "_current_response_accounted", False):
                                self._received(task_id, source_id, len(raw))
                            evidence = self.evidence.save(raw, url, url, media)
                            self.repo.save_evidence(evidence)
                            evidence_id = evidence.evidence_id
                        failure_id = self._failure(
                            task_id,
                            source_id,
                            exc,
                            "discover",
                            evidence_id=evidence_id,
                            url=failure_url,
                        )
                        warnings.append(
                            f"{source_id}: {safe_message(exc)}（failure_id={failure_id}）"
                        )
                    finally:
                        if context is not None:
                            drain_private_context(context)
                        if page is not None:
                            page.close()
                        if hasattr(adapter, "close"):
                            adapter.close()
                        if context is not None:
                            context.close()
                        client.close()
            finally:
                if browser is not None:
                    browser.close()
        if self._interrupted:
            self._stop_reasons.append("INTERRUPTED")
            warnings.append("收到中断信号，检查点已保留")
        if self.repo.task(task_id)["pause_requested"]:
            self._stop_reasons.append("PAUSE_REQUESTED")
            warnings.append("收到暂停请求，检查点已保留")
        runs = [self.repo.source_run(task_id, source_id) for source_id in all_source_ids]
        if self.repo.task(task_id)["cancel_requested"]:
            self.repo.set_task_state(task_id, "CANCELLED")
            self.repo.audit(
                task_id, "batch_stopped", {"reasons": ["CANCEL_REQUESTED"], "state": "CANCELLED"}
            )
            return OperationResponse(
                operation="collect",
                task_id=task_id,
                status="CANCELLED",
                warnings=warnings,
                data={
                    "stop_reasons": ["CANCEL_REQUESTED"],
                    "report": task_report(self.repo.db, task_id),
                },
            )
        pending = len(self.repo.pending_decisions(task_id))
        failures = self.repo.db.execute(
            "SELECT COUNT(*) FROM discovered WHERE task_id=? AND state='FAILED'", (task_id,)
        ).fetchone()[0]
        unresolved_failures = sum(
            1
            for (details_json,) in self.repo.db.execute(
                "SELECT details_json FROM failures WHERE task_id=?", (task_id,)
            )
            if not (details := json.loads(details_json)).get("resolved")
            and details.get("stage") != "attachment_extraction"
        )
        attachments_pending = self.repo.db.execute(
            "SELECT COUNT(*) FROM attachment_work WHERE task_id=? AND state='PENDING'", (task_id,)
        ).fetchone()[0]
        complete = (
            not attachments_pending
            and not unresolved_failures
            and all(
                row["discovery_done"] and not self.repo.pending_refs(task_id, row["source_id"])
                for row in runs
            )
        )
        if warnings or failures or not complete:
            state = "PARTIAL"
        elif pending:
            state = "WAITING_DECISION"
        else:
            count = self.repo.db.execute(
                "SELECT COUNT(*) FROM discovered WHERE task_id=?", (task_id,)
            ).fetchone()[0]
            state = "COMPLETED_EMPTY" if count == 0 else "COMPLETED"
        self.repo.set_task_state(task_id, state)
        counts = dict(
            self.repo.db.execute(
                "SELECT state,COUNT(*) FROM discovered WHERE task_id=? GROUP BY state", (task_id,)
            )
        )
        if not self._stop_reasons and (failures or not complete):
            self._stop_reasons.append("INCOMPLETE_QUEUE")
        self.repo.audit(
            task_id,
            "batch_stopped",
            {
                "reasons": list(dict.fromkeys(self._stop_reasons)),
                "remaining_queue": counts,
                "state": state,
            },
        )
        return OperationResponse(
            operation="collect",
            task_id=task_id,
            status=state,
            data={
                "report": task_report(self.repo.db, task_id),
                "pending_attachments": attachments_pending,
                "stop_reasons": list(dict.fromkeys(self._stop_reasons)),
                "remaining_queue": counts,
                "resume_argv": self._resume_argv(task_id) if state == "PARTIAL" else None,
                "pending_decisions": pending,
                "failure_ids": self.failure_ids,
                "processed_documents": self.processed_documents,
                "incomplete_documents": self.incomplete_documents,
                "sources": [
                    {
                        "source_id": row["source_id"],
                        "pages": row["pages_count"],
                        "documents": row["documents_count"],
                        "discovery_done": bool(row["discovery_done"]),
                    }
                    for row in runs
                ],
            },
            warnings=warnings,
        )

    def _failure(self, task_id, source_id, exc, stage, *, evidence_id=None, ref=None, url=None):
        import re

        run = self.repo.source_run(task_id, source_id)
        category = (
            "ACCESS_RESTRICTED"
            if isinstance(exc, AccessBlocked)
            else "STRUCTURE_DRIFT"
            if isinstance(exc, StructureDrift)
            else "TRANSIENT_NETWORK"
            if isinstance(exc, TransientFailure)
            else "BROWSER_ERROR"
            if "浏览器" in str(exc) or "显示环境" in str(exc)
            else "UNKNOWN"
        )
        status = re.search(r"HTTP[ :：]*(\d{3})", str(exc))
        failure_url = url or (ref.url if ref else getattr(self, "_last_request_url", None))
        details = {
            "url_digest": digest(failure_url.encode()) if failure_url else None,
            "request_url": safe_url(getattr(self, "_last_request_url", None)),
            "message": safe_message(exc),
            "http_status": int(status[1]) if status else None,
            "url": safe_url(url or (ref.url if ref else getattr(self, "_last_request_url", None))),
            "cause_type": type(exc.__cause__).__name__ if exc.__cause__ else None,
            "resolved": False,
            "stage": stage,
            "page": run["next_page"],
            "evidence_id": evidence_id,
            "rule_version": self.rules[source_id].version
            if source_id in self.rules
            else "unloaded",
            "response": {"sha256": evidence_id},
            "expected": "列表含标题/官方链接，日期有出处或明确为空，分页前进；正文与标题可靠定位",
            "error_type": type(exc).__name__,
            "ref": {**ref.model_dump(mode="json"), "url": safe_url(ref.url)} if ref else None,
        }
        if isinstance(exc, StructureDrift) and exc.code:
            details["integrity_code"] = exc.code
            if exc.details:
                details["listing_integrity"] = exc.details
        failure_id = self.repo.add_failure(task_id, source_id, category, details)
        self.failure_ids.append(failure_id)
        key = (source_id, category, stage)
        seen = getattr(self, "_progress_failures", set())
        if key not in seen:
            seen.add(key)
            self._progress_failures = seen
            self._summary_progress(
                "failure",
                task_id=task_id,
                source_id=source_id,
                category=category,
                stage=stage,
                failure_id=failure_id,
            )
        return failure_id

    def _remaining_bytes(self, task_id, source_id):
        run = self.repo.source_run(task_id, source_id)
        base = getattr(self, "_budget_baseline", {}).get(source_id)
        used = run["bytes_count"] - (base["bytes_count"] if base else 0)
        return min(
            self.settings.collection.max_bytes_per_source - used,
            self.settings.collection.max_bytes_per_batch - self._batch_totals()["bytes_count"],
        )

    def _received(self, task_id, source_id, size):
        self.repo.db.execute(
            "UPDATE source_runs SET bytes_count=bytes_count+? WHERE task_id=? AND source_id=?",
            (size, task_id, source_id),
        )
        self.repo.db.commit()

    def _batch_totals(self):
        totals = {"pages_count": 0, "documents_count": 0, "bytes_count": 0}
        for source_id, base in getattr(self, "_budget_baseline", {}).items():
            current = self.repo.source_run(base["task_id"], source_id)
            for key in totals:
                totals[key] += current[key] - base[key]
        return totals

    def _budget(self, started: float, request: TaskRequest, row, check_pages: bool = True) -> None:
        base = self._budget_baseline[str(row["source_id"])]
        totals = self._batch_totals()
        if (
            (check_pages and totals["pages_count"] >= self.settings.collection.max_pages_per_batch)
            or totals["documents_count"] >= self.settings.collection.max_documents_per_batch
            or totals["bytes_count"] >= self.settings.collection.max_bytes_per_batch
        ):
            raise BudgetReached("达到整批采集预算，请续跑")
        if (
            time.monotonic() - started >= self.settings.collection.max_duration_seconds
            or (check_pages and row["pages_count"] - base["pages_count"] >= request.max_pages)
            or row["documents_count"] - base["documents_count"] >= request.max_documents
            or row["bytes_count"] - base["bytes_count"]
            >= self.settings.collection.max_bytes_per_source
        ):
            raise BudgetReached("达到本次采集预算，请续跑")

    def _load_listing_state(
        self, task_id: str, source_id: str, config: SourceConfig
    ) -> dict[str, Any]:
        rows = self.repo.db.execute(
            "SELECT page,evidence_id,request_url,final_url FROM listing_pages "
            "WHERE task_id=? AND source_id=? ORDER BY page",
            (task_id, source_id),
        ).fetchall()
        saved_pages: dict[int, str] = {}
        seen_pages: set[str] = set()
        for row in rows:
            saved_pages[int(row["page"])] = str(row["evidence_id"])
            seen_pages.add(str(row["evidence_id"]))
        seen_urls = {
            canonical_url(row[0])
            for row in self.repo.db.execute(
                "SELECT url FROM discovered WHERE task_id=? AND source_id=?",
                (task_id, source_id),
            )
        }
        audited: dict[tuple[int, str], dict[str, Any]] = {}
        for row in self.repo.db.execute(
            "SELECT details_json FROM audit WHERE task_id=? AND event='listing_page' ORDER BY id",
            (task_id,),
        ):
            payload = json.loads(row["details_json"])
            if (
                payload.get("source_id") == source_id
                and "page" in payload
                and "evidence_id" in payload
            ):
                audited[(int(payload["page"]), str(payload["evidence_id"]))] = payload
        baseline_total: int | None = None
        baseline_rows: int | None = None
        baseline_total_pages: int | None = None
        baseline_inconsistent = False

        def record_meta(total: int | None, rows_count: int | None, total_pages: int | None) -> None:
            nonlocal baseline_total, baseline_rows, baseline_total_pages, baseline_inconsistent
            if total is not None:
                if baseline_total is None:
                    baseline_total = total
                elif baseline_total != total:
                    baseline_inconsistent = True
            if rows_count is not None:
                if baseline_rows is None:
                    baseline_rows = rows_count
                elif baseline_rows != rows_count:
                    baseline_inconsistent = True
            if total_pages is not None:
                if baseline_total_pages is None:
                    baseline_total_pages = total_pages
                elif baseline_total_pages != total_pages:
                    baseline_inconsistent = True

        for row in rows:
            page_no = int(row["page"])
            ev_id = str(row["evidence_id"])
            cached = audited.get((page_no, ev_id))
            if cached is not None:
                record_meta(
                    cached.get("total"),
                    cached.get("rows"),
                    cached.get("total_pages"),
                )
                continue
            if config.adapter not in ("mof", "chinatax") or source_id not in self.rules:
                continue
            try:
                evidence = self.repo.get_evidence(ev_id)
                raw = self.evidence.read(evidence)
            except (KeyError, OSError):
                continue
            url = str(row["final_url"] or config.entry)
            restored: ListingPageMeta | None = None
            for candidate_rules in (self.rules[source_id], Rules(source_id=source_id)):
                try:
                    restored = extract_listing_page(candidate_rules, raw, url, page_no).meta
                    break
                except StructureDrift:
                    continue
            if restored is not None:
                record_meta(restored.total, restored.rows, restored.total_pages)

        return {
            "saved_pages": saved_pages,
            "seen_pages": seen_pages,
            "seen_urls": seen_urls,
            "baseline_total": baseline_total,
            "baseline_rows": baseline_rows,
            "baseline_total_pages": baseline_total_pages,
            "baseline_inconsistent": baseline_inconsistent,
        }

    def _listing_meta_for(
        self,
        source_id: str,
        config: SourceConfig,
        adapter: Any,
        raw: bytes,
        final_url: str,
        page_number: int,
    ) -> ListingPageMeta | None:
        meta = getattr(adapter, "last_listing_meta", None)
        if isinstance(meta, ListingPageMeta) and meta.page == page_number:
            return meta
        if config.adapter in ("mof", "chinatax") and source_id in self.rules:
            page_size = (
                getattr(adapter, "page_size", None) if config.adapter == "chinatax" else None
            )
            return extract_listing_page(
                self.rules[source_id], raw, final_url or config.entry, page_number, page_size
            ).meta
        return None

    def _validate_page_checkpoint(
        self,
        run: sqlite3.Row,
        page_number: int,
        state: dict[str, Any],
    ) -> None:
        if not 1 <= page_number <= 10_000:
            raise StructureDrift(
                f"分页检查点页码异常：{page_number}",
                code="LISTING_PROGRESS_ERROR",
                details={"page": page_number},
            )
        saved_pages: dict[int, str] = state["saved_pages"]
        if saved_pages:
            ordered = sorted(saved_pages)
            if ordered != list(range(1, len(ordered) + 1)):
                raise StructureDrift(
                    "已保存列表页存在页码断层，无法保证完整覆盖",
                    code="LISTING_PROGRESS_ERROR",
                    details={"page": page_number, "saved_pages": ordered},
                )
            last_saved = ordered[-1]
            if page_number <= last_saved:
                raise StructureDrift(
                    f"分页检查点倒退或重复请求已保存页码：第 {page_number} 页（已保存至第 {last_saved} 页）",
                    code="LISTING_PROGRESS_ERROR",
                    details={"page": page_number, "last_saved_page": last_saved},
                )
            if page_number != last_saved + 1:
                raise StructureDrift(
                    f"分页检查点发生跳页：期望第 {last_saved + 1} 页，实际请求第 {page_number} 页",
                    code="LISTING_PROGRESS_ERROR",
                    details={"page": page_number, "expected_page": last_saved + 1},
                )
        elif page_number > 1 and int(run["pages_count"]) == 0 and self.detail_limit is None:
            raise StructureDrift(
                f"尚未保存首页但分页检查点指向第 {page_number} 页",
                code="LISTING_PROGRESS_ERROR",
                details={"page": page_number},
            )
        baseline_total_pages = state["baseline_total_pages"]
        if baseline_total_pages is not None and page_number > baseline_total_pages:
            raise StructureDrift(
                f"请求页码({page_number})超出已记录总页数({baseline_total_pages})",
                code="LISTING_PAGE_MISMATCH",
                details={"page": page_number, "baseline_total_pages": baseline_total_pages},
            )

    def _validate_discovered_page(
        self,
        run: sqlite3.Row,
        page_number: int,
        refs: list[DiscoveredRef],
        next_page: int | None,
        page_hash: str,
        meta: ListingPageMeta | None,
        state: dict[str, Any],
    ) -> list[str]:
        if next_page is not None and next_page != page_number + 1:
            raise StructureDrift(
                "分页必须向下一页前进",
                code="LISTING_PROGRESS_ERROR",
                details={"page": page_number, "next_page": next_page},
            )
        if page_hash in state["seen_pages"]:
            raise StructureDrift(
                "列表页内容重复，停止分页",
                code="LISTING_DUPLICATE_ACROSS_PAGES",
                details={"page": page_number},
            )
        page_keys = [canonical_url(ref.url) for ref in refs]
        if len(set(page_keys)) != len(page_keys):
            raise StructureDrift(
                f"第 {page_number} 页内存在重复条目，不能计入完整覆盖",
                code="LISTING_DUPLICATE_IN_PAGE",
                details={
                    "page": page_number,
                    "item_count": len(page_keys),
                    "unique_item_count": len(set(page_keys)),
                },
            )
        overlap = [key for key in page_keys if key in state["seen_urls"]]
        if overlap:
            raise StructureDrift(
                f"第 {page_number} 页与已采集页存在 {len(overlap)} 条重复条目，翻页结果不自洽",
                code="LISTING_DUPLICATE_ACROSS_PAGES",
                details={
                    "page": page_number,
                    "duplicate_count": len(overlap),
                    "item_count": len(page_keys),
                },
            )
        if meta is not None:
            if state["baseline_inconsistent"]:
                raise StructureDrift(
                    "历史已保存列表页的总数或页容量不一致，无法确认完整覆盖",
                    code="LISTING_TOTAL_DRIFT",
                    details={"page": page_number},
                )
            if state["baseline_rows"] is not None and meta.rows != state["baseline_rows"]:
                raise StructureDrift(
                    f"翻页过程中页容量发生变化（由 {state['baseline_rows']} 变为 {meta.rows}），分页窗口已偏移",
                    code="LISTING_TOTAL_DRIFT",
                    details={
                        "page": page_number,
                        "baseline_rows": state["baseline_rows"],
                        "observed_rows": meta.rows,
                    },
                )
            if state["baseline_total"] is not None and meta.total != state["baseline_total"]:
                raise StructureDrift(
                    f"翻页过程中列表总数发生变化（由 {state['baseline_total']} 变为 {meta.total}），分页窗口已偏移",
                    code="LISTING_TOTAL_DRIFT",
                    details={
                        "page": page_number,
                        "baseline_total": state["baseline_total"],
                        "observed_total": meta.total,
                    },
                )
            if (
                state["baseline_total_pages"] is not None
                and meta.total_pages != state["baseline_total_pages"]
            ):
                raise StructureDrift(
                    f"翻页过程中总页数发生变化（由 {state['baseline_total_pages']} 变为 {meta.total_pages}），分页窗口已偏移",
                    code="LISTING_TOTAL_DRIFT",
                    details={
                        "page": page_number,
                        "baseline_total_pages": state["baseline_total_pages"],
                        "observed_total_pages": meta.total_pages,
                    },
                )
            if (
                next_page is not None
                and page_number > 1
                and meta.rows is not None
                and meta.item_count < meta.rows
            ):
                raise StructureDrift(
                    f"非末页（第 {page_number} 页）返回 {meta.item_count} 条，少于页容量 {meta.rows}，禁止推进检查点",
                    code="LISTING_COUNT_INCONSISTENT",
                    details={
                        "page": page_number,
                        "item_count": meta.item_count,
                        "rows": meta.rows,
                        "total": meta.total,
                    },
                )
            if next_page is None:
                if meta.total == 0:
                    if page_number != 1 or state["saved_pages"] or state["seen_urls"] or page_keys:
                        raise StructureDrift(
                            "零总数响应与历史页或当前条目冲突",
                            code="LISTING_COUNT_INCONSISTENT",
                            details={"page": page_number, "total": 0},
                        )
                else:
                    if meta.total_pages is not None and page_number != meta.total_pages:
                        raise StructureDrift(
                            f"末页页码({page_number})与总页数({meta.total_pages})不一致",
                            code="LISTING_PAGE_MISMATCH",
                            details={"page": page_number, "total_pages": meta.total_pages},
                        )
                    is_probe_offset = (
                        self.detail_limit is not None
                        and page_number > 1
                        and not state["saved_pages"]
                        and int(run["pages_count"]) == 0
                    )
                    if not is_probe_offset and meta.total is not None:
                        cumulative_unique = len(state["seen_urls"]) + len(page_keys)
                        if cumulative_unique != meta.total:
                            raise StructureDrift(
                                f"列表末页累计唯一条目数({cumulative_unique})与声明总数({meta.total})不一致，禁止宣告完整覆盖",
                                code="LISTING_COVERAGE_SHORTFALL",
                                details={
                                    "page": page_number,
                                    "cumulative_unique": cumulative_unique,
                                    "expected_total": meta.total,
                                },
                            )
        return page_keys

    def _run_source(
        self,
        task_id: str,
        request: TaskRequest,
        source_id: str,
        config: SourceConfig,
        client: BoundedClient | BrowserSessionClient,
        adapter,
        page,
        started: float,
        warnings: list[str],
    ) -> None:
        listing_state = self._load_listing_state(task_id, source_id, config)
        self._checkpoint(task_id, source_id, started)
        if isinstance(adapter, ChinataxAdapter) and request.mode != "targeted":
            adapter.ensure_session()
        self.repo.rebuild_attachment_work(task_id, source_id)
        self._recover_attachments(task_id, request, source_id, config, client, started, warnings)
        self.repo.retry_failed_refs(task_id, source_id)
        run = self.repo.source_run(task_id, source_id)
        while not run["discovery_done"]:
            self._process_refs(task_id, request, source_id, config, client, page, started, warnings)
            run = self.repo.source_run(task_id, source_id)
            self._budget(started, request, run)
            self._checkpoint(task_id, source_id, started)
            self._request_stage = "discover"
            self._checkpoint(task_id, source_id, started)
            page_number = int(run["next_page"])
            if hasattr(adapter, "last_response"):
                adapter.last_response = None
            if hasattr(adapter, "last_listing_meta"):
                adapter.last_listing_meta = None
            self._validate_page_checkpoint(run, page_number, listing_state)
            self._current_response_accounted = False
            refs, next_page, raw, media_type = adapter.discover(page_number)
            remaining_bytes = min(
                self.settings.collection.max_bytes_per_source
                - (run["bytes_count"] - self._budget_baseline[source_id]["bytes_count"]),
                self.settings.collection.max_bytes_per_batch - self._batch_totals()["bytes_count"],
            )
            self._received(task_id, source_id, len(raw))
            self._current_response_accounted = True
            if len(raw) > remaining_bytes:
                raise BudgetReached("列表超过剩余字节预算")
            page_hash = digest(raw)
            listing_url = adapter.list_url if isinstance(adapter, ChinataxAdapter) else config.entry
            assert listing_url is not None
            snapshot = getattr(adapter, "last_response", None)
            final_listing_url = snapshot[1] if snapshot else listing_url
            listing_url = getattr(adapter, "last_request_url", None) or listing_url
            meta = self._listing_meta_for(
                source_id, config, adapter, raw, final_listing_url, page_number
            )
            page_keys = self._validate_discovered_page(
                run, page_number, refs, next_page, page_hash, meta, listing_state
            )
            listing_evidence = self.evidence.save(raw, listing_url, final_listing_url, media_type)
            self.repo.save_evidence(listing_evidence)
            self._save_captures(task_id, source_id, adapter, listing_evidence.evidence_id)
            for ref in refs:
                ref.discovered_from = listing_evidence.evidence_id
            self.repo.db.execute(
                "INSERT OR REPLACE INTO listing_pages(task_id,source_id,page,evidence_id,request_url,final_url) VALUES(?,?,?,?,?,?)",
                (
                    task_id,
                    source_id,
                    page_number,
                    listing_evidence.evidence_id,
                    listing_url,
                    final_listing_url,
                ),
            )
            if meta is not None:
                self.repo.db.execute(
                    "INSERT INTO audit(task_id,event,details_json) VALUES(?,?,?)",
                    (
                        task_id,
                        "listing_page",
                        json.dumps(
                            {**meta.to_audit_dict(), "evidence_id": listing_evidence.evidence_id},
                            ensure_ascii=False,
                        ),
                    ),
                )
            self.repo.save_page(task_id, source_id, refs, next_page)
            self.repo.db.commit()
            listing_state["saved_pages"][page_number] = listing_evidence.evidence_id
            listing_state["seen_pages"].add(page_hash)
            listing_state["seen_urls"].update(page_keys)
            if meta is not None:
                if listing_state["baseline_total"] is None and meta.total is not None:
                    listing_state["baseline_total"] = meta.total
                if listing_state["baseline_rows"] is None and meta.rows is not None:
                    listing_state["baseline_rows"] = meta.rows
                if listing_state["baseline_total_pages"] is None and meta.total_pages is not None:
                    listing_state["baseline_total_pages"] = meta.total_pages
            for recovered_url in dict.fromkeys((listing_url, final_listing_url, config.entry)):
                self.repo.resolve_failures(
                    task_id, source_id, "discover", recovered_url, page=page_number
                )
            run = self.repo.source_run(task_id, source_id)
        self._process_refs(task_id, request, source_id, config, client, page, started, warnings)

    def _save_captures(self, task_id, source_id, adapter, rendered_id):
        original_ids = []
        for raw, url, media, status in getattr(adapter, "last_original_responses", []):
            if digest(raw) != rendered_id and len(raw) > self._remaining_bytes(task_id, source_id):
                raise BudgetReached("浏览器原始响应超过剩余证据保存预算")
            evidence = self.evidence.save(raw, url, url, media)
            self.repo.save_evidence(evidence)
            if evidence.evidence_id != rendered_id:
                self._received(task_id, source_id, len(raw))
            original_ids.append({"evidence_id": evidence.evidence_id, "status": status})
        capture = getattr(adapter, "last_capture", None)
        if capture and capture.get("capture_kind") == "browser_dom" and not original_ids:
            raise StructureDrift("浏览器DOM缺少已保存的原始响应，不能进入资料复核")
        if capture:
            self.repo.audit(
                task_id,
                "source_capture",
                {
                    "source_id": source_id,
                    "rendered_evidence_id": rendered_id,
                    "original_responses": original_ids,
                    "capture": capture,
                },
            )

    def _process_refs(
        self,
        task_id: str,
        request: TaskRequest,
        source_id: str,
        config: SourceConfig,
        client: BoundedClient | BrowserSessionClient,
        page,
        started: float,
        warnings: list[str],
    ) -> None:
        for row in self.repo.pending_refs(task_id, source_id):
            run = self.repo.source_run(task_id, source_id)
            self._budget(started, request, run, check_pages=False)
            self._checkpoint(task_id, source_id, started)
            ref = DiscoveredRef.model_validate_json(row["ref_json"])
            if (
                request.date_basis == "source_listing"
                and ref.listing_date is not None
                and not request.date_from <= ref.listing_date <= request.date_to
            ):
                self.repo.set_ref_state(task_id, source_id, ref.url, "OUT_OF_SCOPE")
                continue
            if (
                request.mode == "incremental"
                and ref.listing_date is not None
                and ref.listing_date < datetime.now(UTC).date() - timedelta(days=14)
            ):
                c_url = canonical_url(ref.url)
                cached_row = self.repo.latest_document_row(source_id, c_url)
                if cached_row is not None:
                    cached_record = DocumentRecord.model_validate_json(cached_row["record_json"])
                    if (
                        cached_record.listing_date == ref.listing_date
                        and cached_record.listing_date_kind == ref.listing_date_kind
                    ):
                        target_date = (
                            ref.listing_date
                            if request.date_basis == "source_listing"
                            else cached_record.issued_date
                            if request.date_basis == "issued_date"
                            else cached_record.published_date
                        )
                        if target_date is not None and not (
                            request.date_from <= target_date <= request.date_to
                        ):
                            self.repo.set_ref_state(task_id, source_id, ref.url, "OUT_OF_SCOPE")
                            continue
                        date_status = "within_range" if target_date is not None else "unknown"
                        with self.repo.db:
                            self.repo.sync_attachments(task_id, cached_record)
                            self.repo.bind_task_document(
                                task_id,
                                source_id,
                                c_url,
                                str(cached_row["id"]),
                                binding_kind="reused_incremental",
                                quality_state_at_bind=str(cached_row["quality_state"]),
                                details={
                                    "date_basis": request.date_basis,
                                    "date_range_status": date_status,
                                    "observed_listing_evidence": ref.discovered_from,
                                },
                                commit=False,
                            )
                            self.repo.db.execute(
                                "UPDATE discovered SET state='UNCHANGED_SKIP', error=NULL "
                                "WHERE task_id=? AND source_id=? AND url=?",
                                (task_id, source_id, ref.url),
                            )
                        continue
            evidence = None
            try:
                self._request_stage = "detail"
                if self.detail_limit is not None and self.detail_attempts >= self.detail_limit:
                    raise BudgetReached("达到有界验证的详情请求上限")
                check_url(ref.url, config.allowed_hosts, self.proxy)
                adapter: Any = self.adapters.get(source_id)
                raw, final_url, media_type = (
                    adapter.fetch_detail(ref.url)
                    if hasattr(adapter, "fetch_detail")
                    else client.get(ref.url)
                )
                check_url(final_url, config.allowed_hosts, self.proxy)
                remaining = min(
                    self.settings.collection.max_bytes_per_source
                    - (run["bytes_count"] - self._budget_baseline[source_id]["bytes_count"]),
                    self.settings.collection.max_bytes_per_batch
                    - self._batch_totals()["bytes_count"],
                )
                self._received(task_id, source_id, len(raw))
                if len(raw) > remaining:
                    raise BudgetReached("正文超过剩余下载预算，请续跑或调整运行预算")
                evidence = self.evidence.save(raw, ref.url, final_url, media_type)
                self.repo.save_evidence(evidence)
                self._save_captures(task_id, source_id, adapter, evidence.evidence_id)
                parse_ref = ref
                if request.mode == "targeted":
                    parse_ref = ref.model_copy(
                        update={"listing_title": "", "document_number_hint": None}
                    )
                record = (
                    adapter.parse_detail(parse_ref, raw, evidence.evidence_id)
                    if hasattr(adapter, "parse_detail")
                    else parse_detail(parse_ref, raw, evidence.evidence_id, self.rules[source_id])
                )
                record.source_publisher = config.publisher or config.name
                record.categories = config.categories
                if request.mode == "targeted":
                    self._check_targeted_number(request, source_id, ref.url, record)
                if (
                    source_id in self.rules
                    and self.rules[source_id].version != Rules(source_id=source_id).version
                ):
                    record.parser_version += ":" + self.rules[source_id].version
                if not record.title or (not record.body_text and not record.attachments):
                    raise StructureDrift("正文或标题区域未可靠定位")
                remaining_bytes = min(
                    remaining - len(raw),
                    self.settings.collection.max_bytes_per_batch
                    - self._batch_totals()["bytes_count"],
                )
                self._attachments(record, config, client, warnings, remaining_bytes, started)
                self._transient_streak[source_id] = 0
                if (
                    request.date_basis == "issued_date"
                    and record.issued_date
                    and not request.date_from <= record.issued_date <= request.date_to
                ):
                    self.repo.set_ref_state(task_id, source_id, ref.url, "OUT_OF_SCOPE")
                    continue
                if (
                    request.date_basis == "published_date"
                    and record.published_date
                    and not request.date_from <= record.published_date <= request.date_to
                ):
                    self.repo.set_ref_state(task_id, source_id, ref.url, "OUT_OF_SCOPE")
                    continue
                selected_date = (
                    record.listing_date
                    if request.date_basis == "source_listing"
                    else record.issued_date
                    if request.date_basis == "issued_date"
                    else record.published_date
                )
                record.date_range_status = "within_range" if selected_date else "unknown"
                if not record.title or not record.body_text:
                    record.limitations.append("标题或正文缺失")
                existing_latest = self.repo.latest_document_row(source_id, record.canonical_url)
                if (
                    existing_latest is not None
                    and existing_latest["raw_sha256"] == record.evidence_id
                ):
                    existing_record = DocumentRecord.model_validate_json(
                        existing_latest["record_json"]
                    )
                    if self.repo.loses_saved_attachments(existing_record, record):
                        if self._attachment_stop is not None:
                            raise self._attachment_stop
                        self.repo.set_ref_state(
                            task_id,
                            source_id,
                            ref.url,
                            "FAILED",
                            "同正文原件已有已保存附件，本次重采附件失败，已保留现有原件",
                        )
                        warnings.append(
                            f"保留已保存附件原件，未覆盖 {safe_url(record.canonical_url)}"
                        )
                        continue
                self._save_record(
                    task_id,
                    record,
                    binding_details={
                        "date_basis": request.date_basis,
                        "date_range_status": record.date_range_status,
                        "observed_listing_evidence": ref.discovered_from,
                    },
                )
                self.repo.resolve_failures(task_id, source_id, "detail", ref.url)
                self.repo.set_ref_state(task_id, source_id, ref.url, "SAVED")
                self.repo.db.commit()
                if self._attachment_stop is not None:
                    raise self._attachment_stop
            except BudgetReached:
                raise
            except (AccessBlocked, ValueError, RuntimeError) as exc:
                self.repo.set_ref_state(task_id, source_id, ref.url, "FAILED", safe_message(exc))
                failure_id = self._failure(
                    task_id,
                    source_id,
                    exc,
                    "detail",
                    evidence_id=evidence.evidence_id if evidence else None,
                    ref=ref,
                )
                warnings.append(f"条目失败，failure_id={failure_id}")
                if isinstance(exc, TransientFailure):
                    streak = self._transient_streak.get(source_id, 0) + 1
                    self._transient_streak[source_id] = streak
                    if streak < self.settings.collection.consecutive_failure_limit:
                        continue
                    raise BudgetReached(
                        "来源连续瞬态失败停止，请诊断后续跑", "TRANSIENT_FAILURE_LIMIT"
                    ) from exc
                raise BudgetReached("来源因条目失败停止，请先诊断", "SOURCE_FAILURE") from exc

    def _save_record(
        self,
        task_id,
        record,
        *,
        base_record_id=None,
        binding_kind=None,
        binding_details=None,
    ):
        record.quality_state = "quarantined" if record.limitations else "collected"
        self.processed_documents += 1
        self.incomplete_documents += bool(record.limitations)
        record_id, created = self.repo.add_document(
            task_id,
            record,
            base_record_id=base_record_id,
            binding_kind=binding_kind,
            binding_details=binding_details,
        )
        stored = self.repo.get_document(record_id)
        # A crash between document and decision must not lose the review work item.
        exists = self.repo.db.execute(
            "SELECT 1 FROM decisions WHERE record_id=?", (record_id,)
        ).fetchone()
        if not stored.limitations and stored.quality_state == "collected" and not exists:
            primary_text = "\n".join(
                att.text or ""
                for att in stored.attachments
                if att.content_role == "primary" and att.extraction_state == "text"
            )
            self.repo.add_decision(
                DecisionRequest(
                    task_id=task_id,
                    record_id=record_id,
                    input_digest=digest(
                        self.repo.db.execute(
                            "SELECT record_json FROM documents WHERE id=?", (record_id,)
                        )
                        .fetchone()[0]
                        .encode()
                    ),
                    excerpt=(stored.body_text + "\n" + primary_text)[:1500],
                    evidence_id=stored.evidence_id,
                )
            )
        return record_id, created

    def _check_targeted_number(
        self, request: TaskRequest, source_id: str, url: str, record: DocumentRecord
    ) -> None:
        from ftr.policy import policy_identity

        target = next(
            (t for t in request.official_urls if t.source_id == source_id and t.url == url),
            None,
        )
        if target is not None and target.document_number:
            expected = policy_identity(target.document_number, "", "expected")
            observed = policy_identity(record.document_number, record.title, record.record_id)
            if (
                expected["identity_status"] != "candidate"
                or expected["policy_key"] != observed["policy_key"]
            ):
                record.limitations.append("定向文号与原文未匹配，需核对所选政策身份")

    def recover_record(self, record_id: str) -> dict:
        """Recover only registered missing content; never enumerate or expand the task."""
        original = self.repo.get_document(record_id)
        row = self.repo.db.execute("SELECT * FROM documents WHERE id=?", (record_id,)).fetchone()
        task_id = row["task_id"]
        task = self.repo.task(task_id)
        if task["cancel_requested"] or task["pause_requested"] or task["state"] == "CANCELLED":
            raise ValueError("原任务人工暂停或取消，不自动补取")
        source_id = original.source_id
        saved_request = TaskRequest.from_saved(task["request_json"])
        config = resolve_source(source_id, saved_request.source_snapshot)
        if config.adapter in ("mof", "chinatax"):
            self.rules[source_id] = self.rule_overrides.get(source_id) or active_rules(
                self.data_dir, source_id
            )
        self._active_task = task_id
        self._budget_baseline = {source_id: self.repo.source_run(task_id, source_id)}
        self._request_stage = "attachment"
        started = time.monotonic()
        record = original.model_copy(
            deep=True, update={"record_id": new_id(), "quality_state": "collected"}
        )
        warnings: list[str] = []
        used_bytes = 0
        direct_targeted = saved_request.mode == "targeted" and config.adapter == "chinatax"
        with ExitStack() as stack:
            client = (
                BrowserSessionClient(
                    config.allowed_hosts, settings=self.settings.network, proxy=self.proxy
                )
                if config.adapter in ("chinatax", "public_browser") and not direct_targeted
                else BoundedClient(
                    config.allowed_hosts, settings=self.settings.network, proxy=self.proxy
                )
            )
            stack.callback(client.close)
            client.host_requests = self._host_requests
            adapter: Any = None
            context = None
            if config.adapter == "public_html":
                adapter = self.make_adapter(source_id, config, client)
                stack.callback(adapter.close)
            client.checkpoint = lambda: self._checkpoint(task_id, source_id, started)
            client.before_request = lambda url: self._network_request(
                task_id, source_id, started, url, client
            )
            if config.adapter in ("chinatax", "public_browser") and not direct_targeted:
                playwright = stack.enter_context(sync_playwright())
                browser, _ = launch_browser(
                    playwright,
                    self.settings.browser,
                    proxy=browser_proxy(self.proxy),
                    args=["--no-proxy-server"] if self.proxy is None else [],
                )
                stack.callback(browser.close)
                assert isinstance(client, BrowserSessionClient)
                if config.adapter == "public_browser":
                    context = browser.new_context(service_workers="block")
                    stack.callback(context.close)
                    page = context.new_page()
                    client.public_browser_service_workers_blocked = True
                    adapter = self.make_adapter(source_id, config, client, page)
                    stack.callback(adapter.close)
                else:
                    page = browser.new_page()
                    adapter = self.make_adapter(source_id, config, client, page)
                    adapter.ensure_session()
                stack.callback(page.close)
                if context is not None:
                    stack.callback(drain_private_context, context)
            if not original.body_text.strip():
                ref_row = self.repo.db.execute(
                    "SELECT ref_json FROM discovered WHERE task_id=? AND source_id=? AND url=?",
                    (task_id, source_id, original.source_url),
                ).fetchone()
                if not ref_row:
                    raise ValueError("原任务没有已登记的详情引用，禁止扩大补取范围")
                ref = DiscoveredRef.model_validate_json(ref_row[0])
                check_url(ref.url, config.allowed_hosts, self.proxy)
                raw, final_url, media_type = (
                    adapter.fetch_detail(ref.url)
                    if hasattr(adapter, "fetch_detail")
                    else client.get(ref.url)
                )
                check_url(final_url, config.allowed_hosts, self.proxy)
                used_bytes = len(raw)
                self._received(task_id, source_id, len(raw))
                if used_bytes > self.settings.collection.max_bytes_per_source:
                    raise BudgetReached("正文超过本批补取字节预算")
                evidence = self.evidence.save(raw, ref.url, final_url, media_type)
                self.repo.save_evidence(evidence)
                self._save_captures(task_id, source_id, adapter, evidence.evidence_id)
                parse_ref = (
                    ref.model_copy(update={"listing_title": "", "document_number_hint": None})
                    if saved_request.mode == "targeted"
                    else ref
                )
                parsed = (
                    adapter.parse_detail(parse_ref, raw, evidence.evidence_id)
                    if hasattr(adapter, "parse_detail")
                    else parse_detail(parse_ref, raw, evidence.evidence_id, self.rules[source_id])
                )
                if not parsed.body_text.strip():
                    raise ValueError("正文仍无法可靠定位；需人工处理结构或内容限制")
                if saved_request.mode == "targeted" and not parsed.title.strip():
                    raise ValueError("定向正文标题仍无法可靠定位；不能使用定向提示代替原文")
                # Preserve original attachment registry: this operation cannot add new URLs.
                record.body_text, record.body_sha256 = parsed.body_text, parsed.body_sha256
                record.evidence_id = evidence.evidence_id
                if saved_request.mode == "targeted":
                    record.listing_title = ""
                    record.title = parsed.title
                    record.document_number = parsed.document_number
                else:
                    if parsed.title:
                        record.title = parsed.title
                    if parsed.document_number is not None:
                        record.document_number = parsed.document_number
                record.document_type = parsed.document_type
                record.issuing_authorities = parsed.issuing_authorities
                record.applicable_regions = parsed.applicable_regions
                record.content_stage = parsed.content_stage
                record.issued_date = parsed.issued_date
                record.published_date = parsed.published_date
                record.source_status_claim = parsed.source_status_claim
                record.field_evidence = parsed.field_evidence
                record.parser_version = parsed.parser_version
                if (
                    source_id in self.rules
                    and self.rules[source_id].version != Rules(source_id=source_id).version
                ):
                    record.parser_version += ":" + self.rules[source_id].version
                record.limitations = [
                    x
                    for x in record.limitations
                    if x
                    not in (
                        "正文区域未可靠定位",
                        "标题或正文缺失",
                        "定向文号与原文未匹配，需核对所选政策身份",
                    )
                ]
                if saved_request.mode == "targeted":
                    self._check_targeted_number(saved_request, source_id, ref.url, record)
            record.limitations = [x for x in record.limitations if x != "部分附件未保存"]
            used_bytes += self._attachments(
                record,
                config,
                client,
                warnings,
                self.settings.collection.max_bytes_per_source - used_bytes,
                started,
            )
            record.limitations = list(dict.fromkeys(record.limitations))
            incomplete = any(a.download_state != "saved" for a in record.attachments)
            interrupted = (
                isinstance(self._attachment_stop, BudgetReached)
                and self._attachment_stop.code == "INTERRUPTED"
            )
            budget = (
                isinstance(self._attachment_stop, BudgetReached)
                and self._attachment_stop.code == "BUDGET_REACHED"
            )
            if used_bytes == 0:
                if interrupted:
                    return {
                        "record_id": record_id,
                        "created": False,
                        "needs_review": True,
                        "recovery_complete": False,
                        "warnings": warnings,
                    }
                raise ValueError("补取无进展；检查来源、单文件预算或未支持解析后重试")
            if incomplete and not (budget or interrupted):
                # Preserve newly recovered originals even if another original is restricted.
                record.limitations = list(dict.fromkeys(record.limitations))
            if self.repo._material_digest(record) == self.repo._material_digest(original):
                raise ValueError("没有可补取的变化；未支持的 Office/OCR 解析需进一步核查")
            new_record_id, created = self._save_record(
                task_id,
                record,
                base_record_id=record_id if record.evidence_id == original.evidence_id else None,
                binding_kind="attachment_recovered"
                if record.evidence_id == original.evidence_id
                else "content_recovered",
            )
            return {
                "record_id": new_record_id,
                "created": created,
                "needs_review": True,
                "recovery_complete": not incomplete,
                "blocked": incomplete and not (budget or interrupted),
                "warnings": warnings,
            }

    def _reuse_same_raw_attachments(self, record: DocumentRecord) -> None:
        """同正文原件若已有已保存且本地完整的附件原件，直接复用，避免覆盖或重复下载。"""
        latest = self.repo.db.execute(
            "SELECT * FROM documents WHERE source_id=? AND canonical_url=? AND raw_sha256=? "
            "ORDER BY source_version DESC, extraction_version DESC LIMIT 1",
            (record.source_id, record.canonical_url, record.evidence_id),
        ).fetchone()
        if latest is None:
            return
        latest_record = DocumentRecord.model_validate_json(latest["record_json"])
        saved_by_url = {
            att.url: att
            for att in latest_record.attachments
            if att.download_state == "saved" and att.evidence_id
        }
        if not saved_by_url:
            return
        reused_any = False
        for idx, att in enumerate(record.attachments):
            if att.download_state == "saved" and att.evidence_id:
                continue
            reusable = saved_by_url.get(att.url)
            if reusable is None or not reusable.evidence_id:
                continue
            try:
                evidence = self.repo.get_evidence(reusable.evidence_id)
                self.evidence.read(evidence)
            except (KeyError, OSError, RuntimeError, ValueError):
                continue
            record.attachments[idx] = reusable.model_copy(deep=True)
            self.repo.resolve_failures(self._active_task, record.source_id, "attachment", att.url)
            reused_any = True
        pdf_warning = "PDF 解析产生警告，内容完整性待复核"
        if (
            reused_any
            and pdf_warning in latest_record.limitations
            and pdf_warning not in record.limitations
        ):
            record.limitations.append(pdf_warning)

    def _recover_attachments(self, task_id, request, source_id, config, client, started, warnings):
        for original in self.repo.pending_attachment_records(task_id, source_id):
            run = self.repo.source_run(task_id, source_id)
            self._budget(started, request, run, check_pages=False)
            self._checkpoint(task_id, source_id, started)
            record = original.model_copy(deep=True, update={"record_id": new_id()})
            key = {
                "source_listing": "listing_date",
                "issued_date": "issued_date",
                "published_date": "published_date",
            }[request.date_basis]
            record.date_range_status = (
                "within_range" if getattr(record, key) is not None else "unknown"
            )
            before = self.repo._material_digest(record)
            self._reuse_same_raw_attachments(record)
            remaining = self._remaining_bytes(task_id, source_id)
            self._request_stage = "attachment"
            self._attachments(record, config, client, warnings, remaining, started)
            if self.repo._material_digest(record) != before:
                self._save_record(
                    task_id,
                    record,
                    base_record_id=original.record_id,
                    binding_kind="attachment_recovered",
                )
            self.repo.db.commit()
            if self._attachment_stop is not None:
                raise self._attachment_stop
        # Do not advance discovery while known missing originals remain.
        if self.repo.pending_attachment_records(task_id, source_id):
            raise BudgetReached("仍有附件未保存，请按失败详情处理后续跑", "INCOMPLETE_ATTACHMENTS")

    def _attachments(
        self,
        record: DocumentRecord,
        config: SourceConfig,
        client: BoundedClient | BrowserSessionClient,
        warnings: list[str],
        remaining_bytes: int,
        started: float,
    ) -> int:
        downloaded_bytes = 0
        self._attachment_stop = None
        generated = {
            "筛选日期缺失，范围待确认",
            "部分附件未保存",
            "主附件原件已登记，但内容尚未解析",
            "主内容可能位于未解析附件",
        }
        record.limitations = [item for item in record.limitations if item not in generated]
        for attachment in record.attachments:
            if attachment.download_state == "saved" and attachment.evidence_id:
                continue
            try:
                if (
                    remaining_bytes <= 0
                    or time.monotonic() - started >= self.settings.collection.max_duration_seconds
                ):
                    attachment.download_state = "blocked"
                    attachment.extraction_state = "pending"
                    warnings.append(f"附件 {attachment.url}: 达到任务预算")
                    self._attachment_stop = BudgetReached("附件达到本批预算，请续跑")
                    break
                self._request_stage = "attachment"
                check_url(attachment.url, config.allowed_hosts, self.proxy)
                raw, final_url, media_type = client.get(attachment.url)
                self._received(self._active_task, record.source_id, len(raw))
                check_url(final_url, config.allowed_hosts, self.proxy)
                if len(raw) > remaining_bytes:
                    attachment.download_state = "blocked"
                    attachment.extraction_state = "pending"
                    warnings.append(f"附件 {attachment.url}: 达到任务下载预算")
                    self._attachment_stop = BudgetReached(
                        "附件超过剩余下载预算，请续跑或调整运行预算"
                    )
                    break
                evidence = self.evidence.save(raw, attachment.url, final_url, media_type)
                self.repo.save_evidence(evidence)
                remaining_bytes -= len(raw)
                downloaded_bytes += len(raw)
                attachment.evidence_id = evidence.evidence_id
                attachment.download_state = "saved"
                if (
                    urlsplit(attachment.url).path.lower().endswith(".pdf")
                    or "application/pdf" in media_type.lower()
                    or raw.lstrip().startswith(b"%PDF-")
                ):
                    handler = PdfWarnings()
                    logger = logging.getLogger("pypdf")
                    old_handlers, old_propagate = logger.handlers[:], logger.propagate
                    logger.handlers, logger.propagate = [handler], False
                    try:
                        reader = PdfReader(io.BytesIO(raw))
                        text = "\n".join(page.extract_text() or "" for page in reader.pages)
                    finally:
                        logger.handlers, logger.propagate = old_handlers, old_propagate
                        if handler.messages:
                            record.limitations.append("PDF 解析产生警告，内容完整性待复核")
                            warnings.append(
                                f"PDF 解析警告 {len(handler.messages)} 条；内容完整性待复核"
                            )
                            # Preserve full warnings as local evidence, not console noise.
                            warning_bytes = json.dumps(
                                handler.messages, ensure_ascii=False
                            ).encode()
                            warning_evidence = self.evidence.save(
                                warning_bytes, attachment.url, final_url, "application/json"
                            )
                            self.repo.save_evidence(warning_evidence)
                            self.repo.audit(
                                self._active_task,
                                "pdf_warnings",
                                {
                                    "evidence_id": warning_evidence.evidence_id,
                                    "attachment_evidence_id": attachment.evidence_id,
                                    "count": len(handler.messages),
                                },
                            )
                    attachment.text = text or None
                    attachment.extraction_state = "text" if text else "scanned"
                else:
                    attachment.extraction_state = "unsupported"
                self.repo.resolve_failures(
                    self._active_task, record.source_id, "attachment", attachment.url
                )
            except BudgetReached as exc:
                self._attachment_stop = exc
                break
            except (AccessBlocked, ValueError, RuntimeError, OSError) as exc:
                attachment.download_state = (
                    "saved"
                    if attachment.evidence_id
                    else "blocked"
                    if isinstance(exc, AccessBlocked)
                    else "failed"
                )
                attachment.extraction_state = "failed"
                failure_id = self._failure(
                    self._active_task,
                    record.source_id,
                    exc,
                    "attachment_extraction" if attachment.evidence_id else "attachment",
                    evidence_id=attachment.evidence_id,
                    url=attachment.url,
                )
                warnings.append(f"附件失败，failure_id={failure_id}")
                if isinstance(exc, AccessBlocked):
                    self._attachment_stop = BudgetReached(
                        "来源限制附件访问，停止该来源", "SOURCE_FAILURE"
                    )
                    break
        if any(att.download_state != "saved" for att in record.attachments):
            record.limitations.append("部分附件未保存")
        if any(
            att.content_role == "primary" and att.extraction_state != "text"
            for att in record.attachments
        ):
            record.limitations.append("主附件原件已登记，但内容尚未解析")
        if not record.body_text and any(
            att.extraction_state != "text" for att in record.attachments
        ):
            record.limitations.append("主内容可能位于未解析附件")
        return downloaded_bytes
