"""P0-06 / P1-07 / P1-08 / P1-09 回归测试：任务版本持久绑定、无业务变化不重审、共用业务字段比较、手工增量范围优先及 v8 迁移兼容。"""

from __future__ import annotations

import io
import json
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from pypdf import PdfWriter

from ftr.backup import restore_backup, verify_backup
from ftr.config import RuntimeSettings, load_sources
from ftr.diagnostics import task_report
from ftr.evidence import EvidenceStore
from ftr.knowledge.commands import dispatch
from ftr.knowledge.indexing import prepare_refresh
from ftr.knowledge.service import Knowledge, material
from ftr.material_diff import (
    BUSINESS_FIELDS,
    OBSERVATION_FIELDS,
    compare_materials,
    validate_field_partition,
)
from ftr.models import (
    Attachment,
    DecisionRequest,
    DiscoveredRef,
    DocumentRecord,
    DocumentType,
    SemanticDecision,
    TaskRequest,
    digest,
    new_id,
)
from ftr.network import TransientFailure
from ftr.repository import Repository, associated_document, associated_document_binding
from ftr.runtime import Collector, data_lock
from ftr.summary import report_summary


def _mof_listing(items: list[tuple[str, str, str | None]], *, comment: str = "") -> bytes:
    rows = "".join(f'<li><a href="{href}">{title}</a>{dt or ""}</li>' for href, title, dt in items)
    return (
        f"<html><body><!--{comment}--><ul>{rows}</ul>"
        f"<script>var countPage = 1;</script></body></html>"
    ).encode()


def _mof_detail(
    title: str, body: str, *, attachments: list[tuple[str, str]] | None = None
) -> bytes:
    links = "".join(f'<a href="{url}">{label}</a>' for url, label in (attachments or []))
    return (
        f'<html><body><h2>{title}</h2><div class="TRS_Editor"><p>{body}</p>{links}</div>'
        f"</body></html>"
    ).encode()


def _approve_all(repo: Repository, task_id: str) -> None:
    for decision in repo.pending_decisions(task_id):
        repo.submit_decision(
            SemanticDecision(
                decision_id=decision.decision_id,
                input_digest=decision.input_digest,
                result="PASS",
                reasons=["离线虚构样本复核通过"],
                evidence_ids=[decision.evidence_id],
            )
        )


def _mock_httpx(pages: dict[str, bytes], calls: list[str], entry: str):
    original_client = httpx.Client

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if url != entry:
            calls.append(url)
        payload = pages[url]
        media = "application/octet-stream" if url.endswith(".xls") else "text/html"
        return httpx.Response(200, content=payload, headers={"Content-Type": media})

    def make_client(**kwargs):
        return original_client(transport=httpx.MockTransport(handler), **kwargs)

    return make_client


def _collector_settings(root: Path) -> RuntimeSettings:
    return RuntimeSettings(data_dir=root, network={"proxy_mode": "direct", "interval_seconds": 0})


def _sample_record(
    *,
    url: str = "https://www.mof.gov.cn/p1",
    evidence_id: str = "ev-1",
    quality_state: str = "collected",
    **overrides,
) -> DocumentRecord:
    base = {
        "source_id": "mof",
        "source_url": url,
        "canonical_url": url,
        "listing_title": "测试政策",
        "title": "测试政策",
        "document_type": DocumentType.POLICY_FILE,
        "source_publisher": "财政部",
        "issuing_authorities": ["财政部"],
        "applicable_regions": ["全国"],
        "content_stage": "draft",
        "categories": ["财政"],
        "listing_date": date(2024, 2, 1),
        "listing_date_kind": "column_date",
        "issued_date": date(2024, 1, 20),
        "published_date": date(2024, 2, 1),
        "document_number": "财税〔2024〕1号",
        "source_status_claim": "现行有效",
        "body_text": "正文内容。",
        "body_sha256": digest("正文内容。".encode()),
        "evidence_id": evidence_id,
        "quality_state": quality_state,
        "field_evidence": {"title": evidence_id, "listing_date": "list-1"},
    }
    base.update(overrides)
    return DocumentRecord(**base)


def test_rescan_listing_comment_change_keeps_validated_and_preserves_evidence(tmp_path):
    """P1-07: 仅列表页注释/观察字段变化、详情业务内容不变时，不新建版本也不触发重审，同时保留原件与观察存证。"""
    entry = load_sources().sources["mof"].entry
    link = entry + "t20240201_1.htm"
    pages = {
        entry: _mof_listing([("t20240201_1.htm", "合成通知1", "2024-02-01")]),
        link: _mof_detail("合成通知1", "合成正文第一条。"),
    }
    calls: list[str] = []
    with (
        patch("httpx.Client", _mock_httpx(pages, calls, entry)),
        patch("ftr.runtime.check_url", lambda *_: None),
        patch("ftr.network.check_url", lambda *_: None),
        closing(Collector(tmp_path, _collector_settings(tmp_path))) as collector,
    ):
        t1 = collector.collect(
            TaskRequest(
                source_ids=["mof"],
                date_from=date(2024, 1, 1),
                date_to=date(2024, 12, 31),
                mode="rescan",
            )
        )
        _approve_all(collector.repo, t1.task_id)
        v1 = associated_document(collector.repo.db, t1.task_id, "mof", link)
        assert v1 is not None and v1["quality_state"] == "validated"

        pages[entry] = _mof_listing(
            [("t20240201_1.htm", "合成通知1", "2024-02-01")],
            comment="invisible listing comment changed",
        )
        t2 = collector.collect(
            TaskRequest(
                source_ids=["mof"],
                date_from=date(2024, 1, 1),
                date_to=date(2024, 12, 31),
                mode="rescan",
            )
        )
        assert t2.status == "COMPLETED"
        assert t2.data["pending_decisions"] == 0
        assert collector.repo.db.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 1
        assert [r.record_id for r in collector.repo.search("合成通知1")] == [v1["id"]]
        listing_evidence_ids = {
            row[0]
            for row in collector.repo.db.execute("SELECT evidence_id FROM listing_pages").fetchall()
        }
        assert len(listing_evidence_ids) == 2
        audit_row = collector.repo.db.execute(
            "SELECT details_json FROM audit WHERE task_id=? AND event='document_observation_recorded'",
            (t2.task_id,),
        ).fetchone()
        assert audit_row is not None
        assert "field_evidence" in json.loads(audit_row[0])["changed_observation_fields"]


def test_observation_only_changes_reuse_while_business_changes_create_version_with_diff(tmp_path):
    """P1-07 & P1-08: 仅观察字段变动复用旧版并存证；任何业务字段变动创建新版并记录差异字段。"""
    with closing(Repository(tmp_path)) as repo:
        t1 = repo.create_task(
            TaskRequest(source_ids=["mof"], date_from=date(2024, 1, 1), date_to=date(2024, 12, 31))
        )
        t2 = repo.create_task(
            TaskRequest(source_ids=["mof"], date_from=date(2024, 1, 1), date_to=date(2024, 12, 31))
        )
        t3 = repo.create_task(
            TaskRequest(source_ids=["mof"], date_from=date(2024, 1, 1), date_to=date(2024, 12, 31))
        )
        rec = _sample_record(quality_state="validated")
        rid1, created1 = repo.add_document(t1, rec)
        assert created1

        obs_only = rec.model_copy(
            deep=True,
            update={
                "record_id": new_id(),
                "listing_title": "列表截断标题...",
                "parser_version": "0.1.9",
                "categories": ["财政", "税收"],
                "related_urls": ["https://www.mof.gov.cn/rel.htm"],
                "collection_notes": ["已阻断2个非内容资源"],
                "field_evidence": {"title": "ev-1", "listing_date": "list-new-hash"},
                "date_range_status": "within_range",
                "quality_state": "collected",
            },
        )
        rid2, created2 = repo.add_document(t2, obs_only)
        assert not created2 and rid2 == rid1
        binding2 = associated_document_binding(repo.db, t2, "mof", rec.canonical_url)
        assert binding2["quality_state_at_bind"] == "validated"
        assert set(binding2["details"]["changed_observation_fields"]) == {
            "listing_title",
            "categories",
            "related_urls",
            "parser_version",
            "collection_notes",
            "field_evidence",
            "date_range_status",
        }

        biz_changed = rec.model_copy(
            deep=True,
            update={
                "record_id": new_id(),
                "issuing_authorities": ["财政部", "税务总局"],
                "content_stage": "formal",
                "applicable_regions": ["广东省"],
                "quality_state": "collected",
            },
        )
        rid3, created3 = repo.add_document(t3, biz_changed)
        assert created3 and rid3 != rid1
        binding3 = associated_document_binding(repo.db, t3, "mof", rec.canonical_url)
        assert binding3["details"]["changed_fields"] == [
            "issuing_authorities",
            "applicable_regions",
            "content_stage",
        ]


def test_task_binding_persists_across_rescan_and_later_new_version_with_quality_snapshots(tmp_path):
    """P0-06: 无附件、无变化 rescan 与后续版本变化后，各历史任务仍绑定自己当时版本并区分当时快照 vs 现在质量。"""
    entry = load_sources().sources["mof"].entry
    link = entry + "t20240201_1.htm"
    pages = {
        entry: _mof_listing([("t20240201_1.htm", "合成通知1", "2024-02-01")]),
        link: _mof_detail("合成通知1", "第一版正文。"),
    }
    calls: list[str] = []
    with (
        patch("httpx.Client", _mock_httpx(pages, calls, entry)),
        patch("ftr.runtime.check_url", lambda *_: None),
        patch("ftr.network.check_url", lambda *_: None),
        closing(Collector(tmp_path, _collector_settings(tmp_path))) as collector,
    ):
        t1 = collector.collect(
            TaskRequest(
                source_ids=["mof"],
                date_from=date(2024, 1, 1),
                date_to=date(2024, 12, 31),
                mode="rescan",
            )
        )
        v1 = associated_document(collector.repo.db, t1.task_id, "mof", link)
        assert v1 is not None
        _approve_all(collector.repo, t1.task_id)

        t2 = collector.collect(
            TaskRequest(
                source_ids=["mof"],
                date_from=date(2024, 1, 1),
                date_to=date(2024, 12, 31),
                mode="rescan",
            )
        )
        pages[link] = _mof_detail("合成通知1", "第二版修订正文。")
        t3 = collector.collect(
            TaskRequest(
                source_ids=["mof"],
                date_from=date(2024, 1, 1),
                date_to=date(2024, 12, 31),
                mode="rescan",
            )
        )
        v2 = associated_document(collector.repo.db, t3.task_id, "mof", link)
        assert v2 is not None and v2["id"] != v1["id"] and v2["source_version"] == 2

        assert associated_document(collector.repo.db, t1.task_id, "mof", link)["id"] == v1["id"]
        assert associated_document(collector.repo.db, t2.task_id, "mof", link)["id"] == v1["id"]

        r1 = task_report(collector.repo.db, t1.task_id)
        r2 = task_report(collector.repo.db, t2.task_id)
        r3 = task_report(collector.repo.db, t3.task_id)
        assert r1["sources"][0]["review_at_task"] == {"collected": 1}
        assert r1["sources"][0]["review_current"] == {"validated": 1}
        assert r1["sources"][0]["review"] == {"validated": 1}
        assert r2["sources"][0]["review_at_task"] == {"validated": 1}
        assert r2["sources"][0]["review_current"] == {"validated": 1}
        assert r3["sources"][0]["review_at_task"] == {"collected": 1}
        assert r3["sources"][0]["review_current"] == {"collected": 1}

        # 再次变更 v1 当前复核状态为 quarantined：T2 当时快照仍保持 validated，现在质量更新为 quarantined
        collector.repo.db.execute(
            "UPDATE documents SET quality_state='quarantined' WHERE id=?", (v1["id"],)
        )
        collector.repo.db.commit()
        r2_after = task_report(collector.repo.db, t2.task_id)
        assert r2_after["sources"][0]["review_at_task"] == {"validated": 1}
        assert r2_after["sources"][0]["review_current"] == {"quarantined": 1}


def test_index_refresh_does_not_silently_overwrite_historical_task_binding(tmp_path):
    """复审返修重点: index.refresh 使用旧任务号重解析时，固定保留历史任务原始记录与质量，新版本仅作为后续重解析版本展示。"""
    with closing(Repository(tmp_path)) as repo:
        store = EvidenceStore(tmp_path)
        body_ev = store.save(
            "<html><body><h2>PDF政策</h2></body></html>".encode(),
            "https://www.mof.gov.cn/pdf-policy.htm",
            "https://www.mof.gov.cn/pdf-policy.htm",
            "text/html",
        )
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        buf = io.BytesIO()
        writer.write(buf)
        pdf_ev = store.save(
            buf.getvalue(),
            "https://www.mof.gov.cn/policy.pdf",
            "https://www.mof.gov.cn/policy.pdf",
            "application/pdf",
        )
        repo.save_evidence(body_ev)
        repo.save_evidence(pdf_ev)
        t1 = repo.create_task(
            TaskRequest(source_ids=["mof"], date_from=date(2024, 1, 1), date_to=date(2024, 12, 31))
        )
        url = "https://www.mof.gov.cn/pdf-policy.htm"
        ref = DiscoveredRef(
            source_id="mof",
            url=url,
            listing_title="PDF政策",
            listing_date=date(2024, 2, 1),
            listing_date_kind="column_date",
            discovered_from="list-1",
        )
        repo.save_page(t1, "mof", [ref], None)
        orig = _sample_record(
            url=url,
            title="PDF政策",
            evidence_id=body_ev.evidence_id,
            quality_state="collected",
            attachments=[
                Attachment(
                    url=pdf_ev.source_url,
                    label="正文PDF",
                    download_state="saved",
                    extraction_state="text",
                    evidence_id=pdf_ev.evidence_id,
                    text="旧提取文本",
                )
            ],
        )
        orig_id, _ = repo.add_document(t1, orig)
        repo.set_ref_state(t1, "mof", url, "SAVED")
        raw_orig = repo.db.execute(
            "SELECT record_json FROM documents WHERE id=?", (orig_id,)
        ).fetchone()[0]
        req = DecisionRequest(
            task_id=t1,
            record_id=orig_id,
            input_digest=digest(raw_orig.encode()),
            excerpt="正文",
            evidence_id=body_ev.evidence_id,
        )
        repo.add_decision(req)
        repo.submit_decision(
            SemanticDecision(
                decision_id=req.decision_id,
                input_digest=req.input_digest,
                result="PASS",
                reasons=["原版本核验通过"],
                evidence_ids=[body_ev.evidence_id],
            )
        )
        orig_bound_at = repo.db.execute(
            "SELECT bound_at FROM task_document_bindings WHERE task_id=?", (t1,)
        ).fetchone()[0]

        prepared = prepare_refresh(tmp_path, orig_id)
        refresh_result = dispatch(
            repo,
            {"operation": "index.refresh", "arguments": {"id": orig_id}},
            RuntimeSettings(data_dir=tmp_path),
            prepared,
        )
        reparsed_id = refresh_result["record_id"]
        assert reparsed_id != orig_id

        # 历史任务主绑定绝不能被 index.refresh 静默改写成 reparsed_id
        assert associated_document(repo.db, t1, "mof", url)["id"] == orig_id
        binding = associated_document_binding(repo.db, t1, "mof", url)
        assert binding["original_record_id"] == orig_id
        assert binding["original_quality_state_at_bind"] == "collected"
        assert binding["original_current_quality_state"] == "validated"
        assert binding["original_bound_at"] == orig_bound_at
        assert binding["record_id"] == orig_id
        assert len(binding["follow_up_versions"]) == 1
        followup = binding["follow_up_versions"][0]
        assert followup["record_id"] == reparsed_id
        assert followup["previous_record_id"] == orig_id
        assert followup["binding_kind"] == "reparsed"
        assert followup["quality_state_at_bind"] == "collected"
        assert followup["current_quality_state"] == "collected"
        assert "attachments" in followup["changed_fields"]

        report = task_report(repo.db, t1)
        assert report["sources"][0]["review_at_task"] == {"collected": 1}
        assert report["sources"][0]["review_current"] == {"validated": 1}
        assert report["sources"][0]["follow_up_version_count"] == 1
        assert report["document_versions"][0]["record_id"] == orig_id
        assert report["document_versions"][0]["follow_up_versions"][0]["record_id"] == reparsed_id


def test_consecutive_attachment_recoveries_and_reparse_preserve_original_and_full_history(tmp_path):
    """复审返修重点: 连续多次附件恢复后再重解析，固定保留原始记录/快照，不丢任一次 previous_record_id 与质量快照。"""
    with closing(Repository(tmp_path)) as repo:
        store = EvidenceStore(tmp_path)
        body_ev = store.save(
            "<html><body><h2>多附件政策</h2></body></html>".encode(),
            "https://www.mof.gov.cn/multi.htm",
            "https://www.mof.gov.cn/multi.htm",
            "text/html",
        )
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        buf = io.BytesIO()
        writer.write(buf)
        pdf_ev = store.save(
            buf.getvalue(),
            "https://www.mof.gov.cn/a2.pdf",
            "https://www.mof.gov.cn/a2.pdf",
            "application/pdf",
        )
        xls_ev = store.save(
            b"xls-bytes",
            "https://www.mof.gov.cn/a1.xls",
            "https://www.mof.gov.cn/a1.xls",
            "application/vnd.ms-excel",
        )
        for ev in (body_ev, pdf_ev, xls_ev):
            repo.save_evidence(ev)

        t1 = repo.create_task(
            TaskRequest(source_ids=["mof"], date_from=date(2024, 1, 1), date_to=date(2024, 12, 31))
        )
        url = "https://www.mof.gov.cn/multi.htm"
        ref = DiscoveredRef(
            source_id="mof",
            url=url,
            listing_title="多附件政策",
            listing_date=date(2024, 2, 1),
            listing_date_kind="column_date",
            discovered_from="list-1",
        )
        repo.save_page(t1, "mof", [ref], None)

        # R1: 初始缺两个附件 -> quarantined
        r1 = _sample_record(
            url=url,
            title="多附件政策",
            evidence_id=body_ev.evidence_id,
            quality_state="quarantined",
            limitations=["部分附件未保存"],
            attachments=[
                Attachment(url=xls_ev.source_url, label="表1", download_state="failed"),
                Attachment(url=pdf_ev.source_url, label="文2", download_state="failed"),
            ],
        )
        r1_id, _ = repo.add_document(t1, r1)
        repo.set_ref_state(t1, "mof", url, "SAVED")

        # R2: 第一次附件恢复，补齐表1，仍缺文2 -> quarantined
        r2 = r1.model_copy(
            deep=True, update={"record_id": new_id(), "quality_state": "quarantined"}
        )
        r2.attachments[0].download_state = "saved"
        r2.attachments[0].extraction_state = "unsupported"
        r2.attachments[0].evidence_id = xls_ev.evidence_id
        r2_id, _ = repo.add_document(
            t1, r2, base_record_id=r1_id, binding_kind="attachment_recovered"
        )

        # R3: 第二次附件恢复，补齐文2 -> collected，随后人工通过 -> validated
        r3 = r2.model_copy(
            deep=True,
            update={"record_id": new_id(), "quality_state": "collected", "limitations": []},
        )
        r3.attachments[1].download_state = "saved"
        r3.attachments[1].extraction_state = "text"
        r3.attachments[1].evidence_id = pdf_ev.evidence_id
        r3.attachments[1].text = "旧PDF文字"
        r3_id, _ = repo.add_document(
            t1, r3, base_record_id=r2_id, binding_kind="attachment_recovered"
        )
        repo.db.execute("UPDATE documents SET quality_state='validated' WHERE id=?", (r3_id,))
        repo.db.commit()

        # R4: 知识库 index.refresh 对 R3 重解析 -> collected
        prepared = prepare_refresh(tmp_path, r3_id)
        r4_id = dispatch(
            repo,
            {"operation": "index.refresh", "arguments": {"id": r3_id}},
            RuntimeSettings(data_dir=tmp_path),
            prepared,
        )["record_id"]

        binding = associated_document_binding(repo.db, t1, "mof", url)
        # 原始记录与当时质量快照固定不变
        assert binding["original_record_id"] == r1_id
        assert binding["original_binding_kind"] == "created"
        assert binding["original_quality_state_at_bind"] == "quarantined"
        assert binding["original_current_quality_state"] == "quarantined"
        assert binding["original_bound_at"] is not None

        # 任务生效版本推进到最后一次附件恢复 R3，绝不被 R4 重解析静默改写
        assert binding["record_id"] == r3_id
        assert associated_document(repo.db, t1, "mof", url)["id"] == r3_id
        assert binding["binding_kind"] == "attachment_recovered"
        assert binding["quality_state_at_bind"] == "collected"
        assert binding["current_quality_state"] == "validated"

        # 完整保留全部 3 次连续历史，不丢 previous_record_id 和各自质量快照
        history = binding["follow_up_versions"]
        assert [(h["record_id"], h["previous_record_id"], h["binding_kind"]) for h in history] == [
            (r2_id, r1_id, "attachment_recovered"),
            (r3_id, r2_id, "attachment_recovered"),
            (r4_id, r3_id, "reparsed"),
        ]
        assert [h["quality_state_at_bind"] for h in history] == [
            "quarantined",
            "collected",
            "collected",
        ]
        assert [h["current_quality_state"] for h in history] == [
            "quarantined",
            "validated",
            "collected",
        ]

        report = task_report(repo.db, t1)
        assert report["completion"]["downloads"] == "COMPLETE"
        assert report["sources"][0]["review_at_task"] == {"quarantined": 1}
        assert report["sources"][0]["review_current"] == {"validated": 1}
        assert report["sources"][0]["follow_up_version_count"] == 3
        summary = report_summary(report)
        assert summary["bound_version_count"] == 1
        assert summary["follow_up_version_count"] == 3
        assert "document_versions" not in summary


def test_incremental_checks_date_range_before_cache_reuse_and_isolates_unknown(tmp_path):
    """P1-09: 手工增量必须先判定日期范围，再复用缓存，排除区间外，日期未知单列。"""
    entry = load_sources().sources["mof"].entry
    u_in = entry + "t20240201_1.htm"
    u_out = entry + "t20230501_2.htm"
    u_unknown = entry + "t20240203_3.htm"
    pages = {
        entry: _mof_listing(
            [
                ("t20240201_1.htm", "2024年内通知", "2024-02-01"),
                ("t20230501_2.htm", "2023年区间外通知", "2023-05-01"),
                ("t20240203_3.htm", "日期未知通知", None),
            ]
        ),
        u_in: _mof_detail("2024年内通知", "2024年正文。"),
        u_out: _mof_detail("2023年区间外通知", "2023年正文。"),
        u_unknown: _mof_detail("日期未知通知", "无日期正文。"),
    }
    calls: list[str] = []
    with (
        patch("httpx.Client", _mock_httpx(pages, calls, entry)),
        patch("ftr.runtime.check_url", lambda *_: None),
        patch("ftr.network.check_url", lambda *_: None),
        closing(Collector(tmp_path, _collector_settings(tmp_path))) as collector,
    ):
        t_seed = collector.collect(
            TaskRequest(
                source_ids=["mof"],
                date_from=date(2023, 1, 1),
                date_to=date(2024, 12, 31),
                mode="rescan",
            )
        )
        _approve_all(collector.repo, t_seed.task_id)
        calls.clear()

        t_dec2026 = collector.collect(
            TaskRequest(
                source_ids=["mof"],
                date_from=date(2026, 12, 1),
                date_to=date(2026, 12, 29),
                mode="incremental",
            )
        )
        src_2026 = t_dec2026.data["report"]["sources"][0]
        assert src_2026["queue"].get("OUT_OF_SCOPE") == 2
        assert src_2026["documents_within_range"] == 0
        assert src_2026["date_unknown_documents"] == 1
        assert len(t_dec2026.data["report"]["date_unknown_items"]) == 1
        assert u_in not in calls and u_out not in calls
        calls.clear()

        t_2024 = collector.collect(
            TaskRequest(
                source_ids=["mof"],
                date_from=date(2024, 1, 1),
                date_to=date(2024, 12, 31),
                mode="incremental",
            )
        )
        src_2024 = t_2024.data["report"]["sources"][0]
        assert src_2024["queue"].get("OUT_OF_SCOPE") == 1
        assert src_2024["queue"].get("UNCHANGED_SKIP") == 1
        assert u_in not in calls and u_out not in calls
        assert src_2024["documents_within_range"] == 1
        assert src_2024["date_unknown_documents"] == 1
        assert len(t_2024.data["report"]["date_unknown_items"]) == 1
        reused = associated_document(collector.repo.db, t_2024.task_id, "mof", u_in)
        assert reused is not None and reused["source_version"] == 1

        pages[u_in] = _mof_detail("2024年内通知", "2024年变更正文。")
        collector.collect(
            TaskRequest(
                source_ids=["mof"],
                date_from=date(2024, 1, 1),
                date_to=date(2024, 12, 31),
                mode="rescan",
            )
        )
        assert (
            associated_document(collector.repo.db, t_2024.task_id, "mof", u_in)["id"]
            == reused["id"]
        )


def test_incremental_issued_date_basis_excludes_out_of_range_and_isolates_unknown(tmp_path):
    """P1-09: issued_date 口径下手工增量先按缓存成文日期判区间，区间外排除、区间内复用、成文日期缺失单列未知。"""
    entry = load_sources().sources["mof"].entry
    u_in = entry + "t20240201_101.htm"
    u_out = entry + "t20240202_102.htm"
    u_unknown = entry + "t20240203_103.htm"
    pages = {
        entry: _mof_listing(
            [
                ("t20240201_101.htm", "成文区间内", "2024-02-01"),
                ("t20240202_102.htm", "成文区间外", "2024-02-02"),
                ("t20240203_103.htm", "成文日期缺失", "2024-02-03"),
            ]
        ),
        u_in: _mof_detail("成文区间内", "正文1"),
        u_out: _mof_detail("成文区间外", "正文2"),
        u_unknown: _mof_detail("成文日期缺失", "正文3"),
    }
    calls: list[str] = []
    with (
        patch("httpx.Client", _mock_httpx(pages, calls, entry)),
        patch("ftr.runtime.check_url", lambda *_: None),
        patch("ftr.network.check_url", lambda *_: None),
        closing(Collector(tmp_path, _collector_settings(tmp_path))) as collector,
    ):
        seed_task = collector.repo.create_task(
            TaskRequest(source_ids=["mof"], date_from=date(2023, 1, 1), date_to=date(2024, 12, 31))
        )
        for url, ldate, idate in (
            (u_in, date(2024, 2, 1), date(2024, 1, 15)),
            (u_out, date(2024, 2, 2), date(2023, 11, 1)),
            (u_unknown, date(2024, 2, 3), None),
        ):
            collector.repo.add_document(
                seed_task,
                _sample_record(
                    url=url,
                    listing_date=ldate,
                    issued_date=idate,
                    quality_state="validated",
                ),
            )
        calls.clear()
        res = collector.collect(
            TaskRequest(
                source_ids=["mof"],
                date_from=date(2024, 1, 1),
                date_to=date(2024, 12, 31),
                date_basis="issued_date",
                mode="incremental",
            )
        )
        assert calls == []
        src = res.data["report"]["sources"][0]
        assert src["queue"] == {"OUT_OF_SCOPE": 1, "UNCHANGED_SKIP": 2}
        assert src["documents_within_range"] == 1
        assert src["date_unknown_documents"] == 1
        assert len(res.data["report"]["date_unknown_items"]) == 1
        assert res.data["report"]["date_unknown_items"][0]["date_basis"] == "issued_date"
        assert associated_document(collector.repo.db, res.task_id, "mof", u_out) is None


def test_material_diff_normalizes_legacy_dicts_and_catches_unclassified_fields():
    """P1-08 & 返修重点: 经 DocumentRecord 归一兼容缺失字段旧记录，逐一检测业务字段差异并防呆新增未分类字段。"""
    legacy_dict = {
        "source_id": "mof",
        "source_url": "https://www.mof.gov.cn/p1",
        "canonical_url": "https://www.mof.gov.cn/p1",
        "listing_title": "旧版政策",
        "title": "旧版政策",
        "document_type": "policy_file",
        "listing_date_kind": "column_date",
        "body_text": "正文",
        "body_sha256": digest("正文".encode()),
        "evidence_id": "ev-1",
        "attachments": [{"url": "https://www.mof.gov.cn/a.pdf", "label": "附件1"}],
    }
    modern_record = DocumentRecord(
        source_id="mof",
        source_url="https://www.mof.gov.cn/p1",
        canonical_url="https://www.mof.gov.cn/p1",
        listing_title="旧版政策",
        title="旧版政策",
        document_type=DocumentType.POLICY_FILE,
        listing_date_kind="column_date",
        body_text="正文",
        body_sha256=digest("正文".encode()),
        evidence_id="ev-1",
        attachments=[Attachment(url="https://www.mof.gov.cn/a.pdf", label="附件1")],
    )
    diff = compare_materials(legacy_dict, modern_record)
    assert diff.equivalent
    assert diff.changed_fields == ()

    # 每个业务字段变化都能精准定位到具体字段名
    mutations = {
        "title": "新标题",
        "document_type": DocumentType.POLICY_ANNOUNCEMENT,
        "source_publisher": "税务总局",
        "issuing_authorities": ["财政部", "税务总局"],
        "applicable_regions": ["北京市"],
        "content_stage": "formal",
        "listing_date": date(2024, 3, 1),
        "listing_date_kind": "published_date",
        "issued_date": date(2024, 2, 20),
        "published_date": date(2024, 3, 2),
        "document_number": "财税〔2024〕99号",
        "source_status_claim": "已废止",
        "body_text": "变化后的正文",
        "attachments": [
            Attachment(
                url="https://www.mof.gov.cn/a.pdf",
                label="附件1",
                download_state="saved",
                evidence_id="att-ev",
            )
        ],
        "limitations": ["部分附件未保存"],
    }
    assert tuple(mutations) == BUSINESS_FIELDS
    for field, value in mutations.items():
        mutated = modern_record.model_copy(deep=True, update={field: value})
        field_diff = compare_materials(modern_record, mutated)
        assert not field_diff.equivalent
        assert field_diff.changed_fields == (field,)
        assert field in field_diff.field_changes

    # 校验 DocumentRecord 新增字段不会被默默排除
    validate_field_partition()
    with pytest.raises(ValueError, match="未分类的新增字段"):
        validate_field_partition([*DocumentRecord.model_fields, "effective_date"])
    assert set(OBSERVATION_FIELDS).isdisjoint(BUSINESS_FIELDS)


def test_knowledge_scan_does_not_treat_substantive_business_field_change_as_equivalent(tmp_path):
    """P1-08: 知识 scan 使用共用业务字段比较，机构/阶段/地区/日期等实质字段变化不得判为等价且带差异字段。"""
    with closing(Repository(tmp_path)) as repo:
        store = EvidenceStore(tmp_path)
        ev1 = store.save(
            b"<html>v1</html>",
            "https://www.mof.gov.cn/p1",
            "https://www.mof.gov.cn/p1",
            "text/html",
        )
        ev2 = store.save(
            b"<html>v2</html>",
            "https://www.mof.gov.cn/p1",
            "https://www.mof.gov.cn/p1",
            "text/html",
        )
        ev3 = store.save(
            b"<html>v3-nav-only</html>",
            "https://www.mof.gov.cn/p1",
            "https://www.mof.gov.cn/p1",
            "text/html",
        )
        for ev in (ev1, ev2, ev3):
            repo.save_evidence(ev)
        task = repo.create_task(
            TaskRequest(source_ids=["mof"], date_from=date(2026, 1, 1), date_to=date(2026, 12, 31))
        )
        base = _sample_record(
            url="https://www.mof.gov.cn/p1",
            evidence_id=ev1.evidence_id,
            quality_state="validated",
            body_text="正文内容完全相同。",
            body_sha256=digest("正文内容完全相同。".encode()),
        )
        repo.add_document(task, base)
        k = Knowledge(repo)
        k.seed()
        k.reindex()

        # 仅变更机构/地区/阶段/日期（旧 material 曾漏掉）
        changed = base.model_copy(
            deep=True,
            update={
                "record_id": new_id(),
                "evidence_id": ev2.evidence_id,
                "source_publisher": "国家税务总局",
                "issuing_authorities": ["财政部", "税务总局"],
                "applicable_regions": ["上海市"],
                "content_stage": "formal",
                "listing_date": date(2026, 2, 5),
                "quality_state": "collected",
            },
        )
        repo.add_document(task, changed)
        assert material(base) != material(changed)
        k.scan()
        assert k.source_state(base.record_id) == "needs_review"
        assert (
            repo.db.execute(
                "SELECT 1 FROM kw_observations WHERE id=?",
                ("equivalent:" + base.record_id + ":" + changed.record_id,),
            ).fetchone()
            is None
        )
        diff_obs = repo.db.execute(
            "SELECT data_json FROM kw_observations WHERE id=?",
            ("diff:" + base.record_id + ":" + changed.record_id,),
        ).fetchone()
        assert diff_obs is not None
        assert set(json.loads(diff_obs[0])["changed_fields"]) == {
            "source_publisher",
            "issuing_authorities",
            "applicable_regions",
            "content_stage",
            "listing_date",
        }

        # 仅页面 HTML 外壳变化、全部共用业务字段与 changed 完全一致：scan 应判为等价
        html_only = changed.model_copy(
            deep=True,
            update={"record_id": new_id(), "evidence_id": ev3.evidence_id},
        )
        repo.add_document(task, html_only)
        k.scan()
        assert (
            repo.db.execute(
                "SELECT 1 FROM kw_observations WHERE id=?",
                ("equivalent:" + changed.record_id + ":" + html_only.record_id,),
            ).fetchone()
            is not None
        )


def test_legacy_v7_readonly_and_v8_migration_backup_recover_proven_only_without_forging_time(
    tmp_path,
):
    """P0-06 & 返修重点: 旧库只读与 v8 迁移仅恢复确证版本、绝不伪造抓取时间或快照、证据不足标未知且禁用全库最新。"""
    root = tmp_path / "legacy-v7"
    with closing(Repository(root)) as repo:
        assert repo.db.execute("PRAGMA user_version").fetchone()[0] == 8
        t_own = repo.create_task(
            TaskRequest(source_ids=["mof"], date_from=date(2024, 1, 1), date_to=date(2024, 12, 31))
        )
        t_att = repo.create_task(
            TaskRequest(source_ids=["mof"], date_from=date(2024, 1, 1), date_to=date(2024, 12, 31))
        )
        t_dec = repo.create_task(
            TaskRequest(source_ids=["mof"], date_from=date(2024, 1, 1), date_to=date(2024, 12, 31))
        )
        t_unknown = repo.create_task(
            TaskRequest(
                source_ids=["mof"],
                date_from=date(2024, 1, 1),
                date_to=date(2024, 12, 31),
                mode="rescan",
            )
        )
        t_newer = repo.create_task(
            TaskRequest(
                source_ids=["mof"],
                date_from=date(2024, 1, 1),
                date_to=date(2024, 12, 31),
                mode="rescan",
            )
        )
        url = "https://www.mof.gov.cn/legacy-1.htm"
        ref = DiscoveredRef(
            source_id="mof",
            url=url,
            listing_title="旧任务政策",
            listing_date=date(2024, 2, 1),
            listing_date_kind="column_date",
            discovered_from="list-1",
        )
        for tid in (t_own, t_att, t_dec, t_unknown, t_newer):
            repo.save_page(tid, "mof", [ref], None)
            repo.set_ref_state(tid, "mof", url, "SAVED")

        # t_own 初始版（缺附件） + 附件恢复版 + index.refresh 重解析版
        v1 = _sample_record(
            url=url,
            evidence_id="ev-v1",
            quality_state="quarantined",
            limitations=["部分附件未保存"],
            attachments=[
                Attachment(
                    url="https://www.mof.gov.cn/a.pdf", label="附件", download_state="failed"
                )
            ],
        )
        v1_id, _ = repo.add_document(t_own, v1)
        v1_rec = v1.model_copy(
            deep=True,
            update={"record_id": new_id(), "quality_state": "validated", "limitations": []},
        )
        v1_rec.attachments[0].download_state = "saved"
        v1_rec.attachments[0].extraction_state = "text"
        v1_rec.attachments[0].evidence_id = "att-ev-1"
        v1_rec.attachments[0].text = "原始PDF文本"
        v1_rec_id, _ = repo.add_document(t_own, v1_rec, base_record_id=v1_id)

        v1_reparse = v1_rec.model_copy(
            deep=True,
            update={
                "record_id": new_id(),
                "quality_state": "collected",
                "parser_version": v1_rec.parser_version + ":wiki-v1",
            },
        )
        v1_reparse.attachments[0].text = "重解析PDF文本"
        v1_reparse_id, _ = repo.add_document(t_own, v1_reparse, base_record_id=v1_rec_id)

        # t_att 仅有 attachment_work 确证指向 v1_rec_id
        repo.db.execute(
            "INSERT INTO attachment_work(task_id,source_id,canonical_url,url,record_id,state) "
            "VALUES(?,?,?,?,?,?)",
            (t_att, "mof", url, "https://www.mof.gov.cn/a.pdf", v1_rec_id, "DONE"),
        )
        # t_dec 仅有 decisions 确证指向 v1_rec_id
        repo.add_decision(
            DecisionRequest(
                task_id=t_dec,
                record_id=v1_rec_id,
                input_digest="legacy-digest",
                excerpt="正文",
                evidence_id="ev-v1",
            )
        )
        # t_newer 产生全库最新 source_version=2
        v2 = _sample_record(
            url=url,
            evidence_id="ev-v2",
            body_text="全库最新版本正文",
            body_sha256=digest("全库最新版本正文".encode()),
            quality_state="collected",
        )
        v2_id, _ = repo.add_document(t_newer, v2)
        assert v2_id != v1_rec_id

        # 退回 v7 旧库形态
        repo.db.execute("DROP TABLE task_document_bindings")
        repo.db.execute("PRAGMA user_version=7")
        repo.db.commit()

    db_file = root / "database.sqlite3"
    before_bytes = db_file.read_bytes()

    def _assert_legacy_semantics(db: sqlite3.Connection) -> None:
        # t_own: 恢复原始版 v1、生效版 v1_rec（非重解析版、非全库最新 v2），且绝不伪造时间与当时快照
        b_own = associated_document_binding(db, t_own, "mof", url)
        assert b_own["status"] == "legacy_recovered"
        assert b_own["original_record_id"] == v1_id
        assert b_own["record_id"] == v1_rec_id
        assert b_own["original_bound_at"] is None and b_own["bound_at"] is None
        assert b_own["original_quality_state_at_bind"] is None
        assert b_own["current_quality_state"] == "validated"
        assert [
            (h["record_id"], h["binding_kind"], h["bound_at"]) for h in b_own["follow_up_versions"]
        ] == [
            (v1_rec_id, "attachment_recovered", None),
            (v1_reparse_id, "reparsed", None),
        ]

        # t_att 与 t_dec: 各自通过唯一确证表恢复为 v1_rec_id，不漂移到 v2，不伪造时间
        for tid, src in ((t_att, "attachment_work"), (t_dec, "decisions")):
            b = associated_document_binding(db, tid, "mof", url)
            assert b["status"] == "legacy_recovered"
            assert b["evidence_source"] == src
            assert b["record_id"] == v1_rec_id
            assert b["original_bound_at"] is None and b["bound_at"] is None
            assert b["original_quality_state_at_bind"] is None

        # t_unknown: 证据不足标未知，绝不使用全库最新 v2
        assert associated_document(db, t_unknown, "mof", url) is None
        r_unk = task_report(db, t_unknown)
        assert r_unk["sources"][0]["documents_saved"] == 0
        assert r_unk["sources"][0]["unknown_version_documents"] == 1
        assert len(r_unk["unknown_versions"]) == 1
        assert r_unk["completion"]["review"] == "UNKNOWN"
        assert r_unk["completion"]["downloads"] == "UNKNOWN"
        assert r_unk["completion"]["readability"] == "UNKNOWN"
        assert report_summary(r_unk)["unknown_versions"]["count"] == 1

    # 1) 旧库只读检查：在写锁保护下不改一字节
    with data_lock(root), closing(Repository(root, readonly=True)) as ro:
        _assert_legacy_semantics(ro.db)
    assert db_file.read_bytes() == before_bytes

    # 2) 写路径升级到 v8：自动预备份 + 事务回填 + 语义完全一致且不伪造时间
    with closing(Repository(root)) as migrated:
        assert migrated.db.execute("PRAGMA user_version").fetchone()[0] == 8
        _assert_legacy_semantics(migrated.db)
        # 确认数据库中 legacy_recovered 的 bound_at 为 NULL
        null_bound_rows = migrated.db.execute(
            "SELECT COUNT(*) FROM task_document_bindings WHERE binding_kind='legacy_recovered' AND bound_at IS NOT NULL"
        ).fetchone()[0]
        assert null_bound_rows == 0
        # t_unknown 绝没有被写入 task_document_bindings
        assert (
            migrated.db.execute(
                "SELECT 1 FROM task_document_bindings WHERE task_id=?", (t_unknown,)
            ).fetchone()
            is None
        )

    backups = list(tmp_path.glob("legacy-v7-migration-*"))
    assert len(backups) == 1
    verify_backup(backups[0])
    restored = tmp_path / "restored-v7"
    restore_backup(backups[0], restored)
    with sqlite3.connect(restored / "database.sqlite3") as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 7


def test_v8_migration_failure_rolls_back_atomically_and_rejects_future_schema(
    tmp_path, monkeypatch
):
    """v8 写路径迁移失败原子回滚；高于 v8 的数据库拒绝写入。"""
    import ftr.repository as repo_mod

    root = tmp_path / "rollback-v7"
    with closing(Repository(root)) as repo:
        repo.create_task(
            TaskRequest(source_ids=["mof"], date_from=date(2024, 1, 1), date_to=date(2024, 12, 31))
        )
        repo.db.execute("DROP TABLE task_document_bindings")
        repo.db.execute("PRAGMA user_version=7")
        repo.db.commit()

    db_file = root / "database.sqlite3"
    before = db_file.read_bytes()
    monkeypatch.setattr(
        repo_mod,
        "TASK_BINDINGS_SCHEMA",
        "CREATE TABLE partial_v8(id TEXT); BROKEN SQL SYNTAX;",
    )
    with pytest.raises(sqlite3.OperationalError):
        Repository(root)
    assert db_file.read_bytes() == before
    with closing(Repository(root, readonly=True)) as ro:
        assert ro.db.execute("PRAGMA user_version").fetchone()[0] == 7
        assert (
            ro.db.execute("SELECT 1 FROM sqlite_master WHERE name='partial_v8'").fetchone() is None
        )

    # 高于当前 schema v8 的数据库必须拒绝写入
    monkeypatch.undo()
    future_root = tmp_path / "future-v9"
    with closing(Repository(future_root)) as repo:
        repo.db.execute("PRAGMA user_version=9")
        repo.db.commit()
    with pytest.raises(ValueError, match="高于当前程序"):
        Repository(future_root)


def test_attachment_recovery_via_collector_keeps_original_snapshot_and_updates_effective_version(
    tmp_path, monkeypatch
):
    """P0-06: 端到端 Collector 附件失败与续跑恢复，保留原始缺附件版本与快照，生效版本推进到恢复版且下载完成。"""
    entry = load_sources().sources["mof"].entry
    link = entry + "t20240201_201.htm"
    att_url = "https://www.mof.gov.cn/form.xls"
    listing_bytes = _mof_listing([("t20240201_201.htm", "带附件通知", "2024-02-01")])
    detail_bytes = _mof_detail("带附件通知", "正文。", attachments=[(att_url, "附件表格")])

    fail_att = True

    def fake_get(_client, url):
        if url == entry:
            return listing_bytes, url, "text/html"
        if url == att_url:
            if fail_att:
                raise TransientFailure("HTTP 503")
            return b"xls-content", url, "application/vnd.ms-excel"
        return detail_bytes, url, "text/html"

    monkeypatch.setattr("ftr.network.BoundedClient.get", fake_get)
    monkeypatch.setattr("ftr.runtime.check_url", lambda *_: None)

    with closing(Collector(tmp_path, _collector_settings(tmp_path))) as collector:
        first = collector.collect(
            TaskRequest(
                source_ids=["mof"],
                date_from=date(2024, 1, 1),
                date_to=date(2024, 12, 31),
                mode="rescan",
            )
        )
        assert first.status == "PARTIAL"
        first_binding = associated_document_binding(collector.repo.db, first.task_id, "mof", link)
        first_id = first_binding["original_record_id"]
        assert first_id is not None
        assert first_binding["original_quality_state_at_bind"] == "quarantined"

        fail_att = False
        second = collector.resume(first.task_id)
        assert second.data["report"]["completion"]["downloads"] == "COMPLETE"
        after_binding = associated_document_binding(collector.repo.db, first.task_id, "mof", link)
        assert after_binding["original_record_id"] == first_id
        assert after_binding["original_quality_state_at_bind"] == "quarantined"
        assert after_binding["record_id"] != first_id
        assert after_binding["binding_kind"] == "attachment_recovered"
        assert after_binding["quality_state_at_bind"] == "collected"
        assert len(after_binding["follow_up_versions"]) == 1
        assert after_binding["follow_up_versions"][0]["previous_record_id"] == first_id


@pytest.mark.parametrize("scenario", ["fewer", "corrupt", "duplicate", "complete"])
def test_replacement_must_preserve_attachment_count_and_verified_evidence(tmp_path, scenario):
    """同一正文换附件时，光有数据库里的 saved 标记不够。"""
    with closing(Repository(tmp_path)) as repo:
        store = EvidenceStore(tmp_path)
        task = repo.create_task(
            TaskRequest(source_ids=["mof"], date_from=date(2024, 1, 1), date_to=date(2024, 12, 31))
        )

        def saved(name):
            url = f"https://www.mof.gov.cn/{name}.txt"
            ev = store.save(name.encode(), url, url, "text/plain")
            repo.save_evidence(ev)
            return Attachment(
                url=url,
                label=name,
                evidence_id=ev.evidence_id,
                download_state="saved",
                extraction_state="text",
                text=name,
            )

        old = _sample_record(attachments=[saved("a"), saved("b")], quality_state="validated")
        original_id, _ = repo.add_document(task, old)
        new = old.model_copy(
            deep=True, update={"record_id": new_id(), "quality_state": "collected"}
        )
        new.attachments = [saved("c"), saved("d")]
        if scenario == "fewer":
            new.attachments.pop()
        elif scenario == "corrupt":
            ev = repo.get_evidence(new.attachments[1].evidence_id)
            (store.root / ev.relative_path).write_bytes(b"unexpected")
        elif scenario == "duplicate":
            new.attachments[1].url = new.attachments[0].url

        if scenario == "complete":
            new_id_val, created = repo.add_document(task, new)
            assert created and new_id_val != original_id
            assert repo.get_document(new_id_val).attachments == new.attachments
        else:
            with pytest.raises(ValueError, match="原件"):
                repo.add_document(task, new)
            assert repo.latest_document_row(old.source_id, old.canonical_url)["id"] == original_id
        assert repo.get_document(original_id).attachments == old.attachments
