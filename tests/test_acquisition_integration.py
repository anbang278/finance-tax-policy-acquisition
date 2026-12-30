"""第二轮交叉复审独立集成测试：覆盖 v7→v8 迁移、版本绑定/观察与分页/增量恢复联动。"""

from __future__ import annotations

import io
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path

import pytest
from pypdf import PdfWriter

from ftr.backup import restore_backup, verify_backup
from ftr.config import CollectionSettings, NetworkSettings, RuntimeSettings, load_sources
from ftr.diagnostics import task_report
from ftr.evidence import EvidenceStore
from ftr.models import (
    Attachment,
    DiscoveredRef,
    DocumentRecord,
    DocumentType,
    SemanticDecision,
    TaskRequest,
    digest,
    new_id,
)
from ftr.network import BoundedClient, TransientFailure
from ftr.repository import Repository, associated_document, associated_document_binding
from ftr.runtime import Collector, data_lock


def _settings(root: Path, **collection_overrides) -> RuntimeSettings:
    return RuntimeSettings(
        data_dir=root,
        network=NetworkSettings(
            proxy_mode="direct",
            retry_attempts=1,
            retry_backoff_seconds=0.01,
        ),
        collection=CollectionSettings(**collection_overrides),
    )


def _mof_listing(items: list[tuple[str, str, str | None]], total_pages: int = 1) -> bytes:
    rows = []
    for href, title, listing_date in items:
        date_span = f"<span>{listing_date}</span>" if listing_date else ""
        rows.append(f'<li><a href="{href}">{title}</a>{date_span}</li>')
    return (
        f"<html><body><ul>{''.join(rows)}</ul>"
        f"<script>var countPage = {total_pages};</script></body></html>"
    ).encode()


def _mof_detail(title: str, body: str, attachments: list[tuple[str, str]] | None = None) -> bytes:
    links = "".join(f'<a href="{url}">{label}</a>' for url, label in (attachments or []))
    return (
        f"<html><body><h2>{title}</h2>"
        f'<div class="TRS_Editor"><p>{body}</p>{links}</div></body></html>'
    ).encode()


def _pdf_bytes(text: str) -> bytes:
    """构造可被 pypdf 稳定解析出非空文本的离线合成 PDF。"""
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    # 注入最小标准 Helvetica 文本流，无需外部字体
    from pypdf.generic import (
        DecodedStreamObject,
        DictionaryObject,
        NameObject,
    )

    page = writer.pages[0]
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    font_ref = writer._add_object(font)
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
    )
    stream = DecodedStreamObject()
    stream.set_data(f"BT /F1 12 Tf 10 100 Td ({text}) Tj ET".encode("latin1"))
    page[NameObject("/Contents")] = writer._add_object(stream)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _approve_all(repo: Repository, task_id: str) -> None:
    for req in repo.pending_decisions(task_id):
        repo.submit_decision(
            SemanticDecision(
                decision_id=req.decision_id,
                input_digest=req.input_digest,
                result="PASS",
                reasons=["离线复审通过"],
                evidence_ids=[req.evidence_id],
            )
        )


def test_rescan_attachment_budget_or_failure_never_overwrites_validated_originals(
    tmp_path, monkeypatch
):
    """反例 1A: 已复核带附件资料在后续 rescan 遇预算截断或附件 503 失败时，绝不可覆写原件与 validated 状态。"""
    entry = load_sources().sources["mof"].entry
    link = entry + "t20240201_10.htm"
    att_url = "https://www.mof.gov.cn/zhengwuxinxi/zhengcefabu/annex10.pdf"
    pdf_v1 = _pdf_bytes("Policy Annex V1")
    pdf_v2 = _pdf_bytes("Policy Annex V2 Updated")
    listing_raw = _mof_listing([("t20240201_10.htm", "含附件企业所得税通知", "2024-02-01")])
    detail_raw = _mof_detail(
        "含附件企业所得税通知",
        "正文内容完整。",
        attachments=[(att_url, "附件1：操作目录.pdf")],
    )
    pages: dict[str, bytes | Exception] = {
        entry: listing_raw,
        link: detail_raw,
        att_url: pdf_v1,
    }

    def fake_get(_client, url: str):
        target = pages[url]
        if isinstance(target, Exception):
            raise target
        media = "application/pdf" if url.endswith(".pdf") else "text/html; charset=utf-8"
        return target, url, media

    monkeypatch.setattr(BoundedClient, "get", fake_get)
    monkeypatch.setattr("ftr.runtime.check_url", lambda *_: None)

    # 1) 首次采集并复核通过（validated + 完整原件）
    with closing(Collector(tmp_path, _settings(tmp_path))) as c1:
        t1 = c1.collect(
            TaskRequest(
                source_ids=["mof"],
                date_from=date(2024, 1, 1),
                date_to=date(2024, 12, 31),
                mode="rescan",
            )
        )
        assert t1.status == "WAITING_DECISION"
        _approve_all(c1.repo, t1.task_id)
        v1_row = associated_document(c1.repo.db, t1.task_id, "mof", link)
        assert v1_row is not None and v1_row["quality_state"] == "validated"
        v1_id = str(v1_row["id"])
        v1_rec = c1.repo.get_document(v1_id)
        v1_att_ev = v1_rec.attachments[0].evidence_id
        assert v1_att_ev is not None
        assert [d.record_id for d in c1.repo.search("正文内容完整")] == [v1_id]

    # 2) 后续 rescan 遇到字节预算不足（仅够抓列表+正文，不够抓附件）：不得写入无附件退化版覆盖 v1
    tight_budget = len(listing_raw) + len(detail_raw) + 16
    with closing(
        Collector(
            tmp_path,
            _settings(
                tmp_path,
                max_bytes_per_source=tight_budget,
                max_bytes_per_batch=tight_budget,
            ),
        )
    ) as c2:
        t2 = c2.collect(
            TaskRequest(
                source_ids=["mof"],
                date_from=date(2024, 1, 1),
                date_to=date(2024, 12, 31),
                mode="rescan",
            )
        )
        assert t2.status == "PARTIAL"
        latest = c2.repo.latest_document_row("mof", link)
        assert latest is not None and str(latest["id"]) == v1_id
        assert latest["quality_state"] == "validated"
        assert c2.repo.get_document(v1_id).attachments[0].evidence_id == v1_att_ev
        assert [d.record_id for d in c2.repo.search("正文内容完整")] == [v1_id]
        assert c2.repo.db.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 1

    # 3) 预算恢复后续跑 t2：应平滑复用 v1，不降级 validated，不产生冗余版本
    with closing(Collector(tmp_path, _settings(tmp_path))) as c2_resume:
        t2_done = c2_resume.resume(t2.task_id)
        assert t2_done.status == "COMPLETED"
        assert t2_done.data["pending_decisions"] == 0
        assert c2_resume.repo.db.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 1
        assert associated_document(c2_resume.repo.db, t2.task_id, "mof", link)["id"] == v1_id
        assert [d.record_id for d in c2_resume.repo.search("正文内容完整")] == [v1_id]

    # 4) 后续 rescan 遇到附件 503 故障：同样不得覆盖已复核原件，且任务诚实报告 PARTIAL
    pages[att_url] = TransientFailure("HTTP 503")
    with closing(Collector(tmp_path, _settings(tmp_path))) as c3:
        t3 = c3.collect(
            TaskRequest(
                source_ids=["mof"],
                date_from=date(2024, 1, 1),
                date_to=date(2024, 12, 31),
                mode="rescan",
            )
        )
        assert t3.status == "PARTIAL"
        latest = c3.repo.latest_document_row("mof", link)
        assert latest is not None and str(latest["id"]) == v1_id
        assert latest["quality_state"] == "validated"
        assert [d.record_id for d in c3.repo.search("正文内容完整")] == [v1_id]
        assert c3.repo.db.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 1
        assert t3.data["report"]["active_failure_count"] >= 1

    # 5) 若官网真的替换了同 URL 附件内容：恢复后正常创建 v1.2 进入复核，旧任务绑定仍固定在 v1
    pages[att_url] = pdf_v2
    with closing(Collector(tmp_path, _settings(tmp_path))) as c3_resume:
        t3_done = c3_resume.resume(t3.task_id)
        assert t3_done.status == "WAITING_DECISION"
        assert t3_done.data["report"]["active_failure_count"] == 0
        latest = c3_resume.repo.latest_document_row("mof", link)
        assert latest is not None and str(latest["id"]) != v1_id
        assert int(latest["source_version"]) == 1 and int(latest["extraction_version"]) == 2
        assert latest["quality_state"] == "collected"
        assert associated_document(c3_resume.repo.db, t1.task_id, "mof", link)["id"] == v1_id
        assert associated_document(c3_resume.repo.db, t3.task_id, "mof", link)["id"] == str(
            latest["id"]
        )


def test_old_task_partial_attachment_recovery_reuses_newer_validated_originals_without_loss(
    tmp_path, monkeypatch
):
    """反例 1B: 旧任务续跑恢复部分附件时，绝不可覆盖新任务已完整复核的同正文版本导致原件静默丢失。"""
    entry = load_sources().sources["mof"].entry
    link = entry + "t20240201_20.htm"
    att1 = "https://www.mof.gov.cn/zhengwuxinxi/zhengcefabu/a1.pdf"
    att2 = "https://www.mof.gov.cn/zhengwuxinxi/zhengcefabu/a2.pdf"
    pdf1 = _pdf_bytes("Annex One")
    pdf2 = _pdf_bytes("Annex Two")
    listing_raw = _mof_listing([("t20240201_20.htm", "双附件政策", "2024-02-01")])
    detail_raw = _mof_detail(
        "双附件政策",
        "双附件正文。",
        attachments=[(att1, "附件1"), (att2, "附件2")],
    )
    state = {"fail_att1": True, "fail_att2": True}
    calls: list[str] = []

    def fake_get(_client, url: str):
        calls.append(url)
        if url == entry:
            return listing_raw, url, "text/html"
        if url == link:
            return detail_raw, url, "text/html"
        if url == att1:
            if state["fail_att1"]:
                raise TransientFailure("HTTP 503")
            return pdf1, url, "application/pdf"
        if url == att2:
            if state["fail_att2"]:
                raise TransientFailure("HTTP 503")
            return pdf2, url, "application/pdf"
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(BoundedClient, "get", fake_get)
    monkeypatch.setattr("ftr.runtime.check_url", lambda *_: None)

    with closing(Collector(tmp_path, _settings(tmp_path))) as collector:
        # 1) 旧任务 T1：两个附件都下载失败 -> D1 (v1.1, quarantined)
        t1 = collector.collect(
            TaskRequest(
                source_ids=["mof"],
                date_from=date(2024, 1, 1),
                date_to=date(2024, 12, 31),
                mode="rescan",
            )
        )
        assert t1.status == "PARTIAL"
        d1 = associated_document(collector.repo.db, t1.task_id, "mof", link)
        assert d1 is not None and d1["quality_state"] == "quarantined"

        # 2) 新任务 T2：两个附件都成功下载 -> D2 (v1.2)，复核通过 -> validated
        state["fail_att1"] = False
        state["fail_att2"] = False
        t2 = collector.collect(
            TaskRequest(
                source_ids=["mof"],
                date_from=date(2024, 1, 1),
                date_to=date(2024, 12, 31),
                mode="rescan",
            )
        )
        assert t2.status == "WAITING_DECISION"
        _approve_all(collector.repo, t2.task_id)
        d2 = associated_document(collector.repo.db, t2.task_id, "mof", link)
        assert d2 is not None and d2["quality_state"] == "validated"
        d2_id = str(d2["id"])
        assert [d.record_id for d in collector.repo.search("双附件正文")] == [d2_id]

        # 3) 此时 att2 官网再次临时不可用；续跑旧任务 T1 绝不能新建缺 att2 的 v1.3 盖掉 D2
        state["fail_att2"] = True
        calls.clear()
        t1_resumed = collector.resume(t1.task_id)
        assert t1_resumed.data["report"]["completion"]["downloads"] == "COMPLETE"

        latest = collector.repo.latest_document_row("mof", link)
        assert latest is not None and str(latest["id"]) == d2_id
        assert latest["quality_state"] == "validated"
        assert [d.record_id for d in collector.repo.search("双附件正文")] == [d2_id]
        assert collector.repo.db.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 2
        # 同正文已保存原件直接复用，无需重复网络请求
        assert calls == []

        # 旧任务 T1 绑定完整保留原始 D1 快照，同时生效版本推进到已复核完整的 D2
        b1 = associated_document_binding(collector.repo.db, t1.task_id, "mof", link)
        assert b1["original_record_id"] == str(d1["id"])
        assert b1["original_quality_state_at_bind"] == "quarantined"
        assert b1["record_id"] == d2_id
        assert b1["binding_kind"] == "attachment_recovered"
        assert b1["current_quality_state"] == "validated"


def test_corrupted_local_attachment_original_is_not_blindly_reused(tmp_path, monkeypatch):
    """兼容反例: 本地原件损坏时，附件恢复不得静默复用损坏原件，须重新拉取验证。"""
    entry = load_sources().sources["mof"].entry
    link = entry + "t20240201_21.htm"
    att1 = "https://www.mof.gov.cn/zhengwuxinxi/zhengcefabu/corrupt1.pdf"
    pdf1 = _pdf_bytes("Clean PDF Content")
    listing_raw = _mof_listing([("t20240201_21.htm", "原件损坏校验政策", "2024-02-01")])
    detail_raw = _mof_detail("原件损坏校验政策", "校验正文。", attachments=[(att1, "附件1")])
    fail_att = {"flag": True}
    calls: list[str] = []

    def fake_get(_client, url: str):
        calls.append(url)
        if url == entry:
            return listing_raw, url, "text/html"
        if url == link:
            return detail_raw, url, "text/html"
        if url == att1:
            if fail_att["flag"]:
                raise TransientFailure("HTTP 503")
            return pdf1, url, "application/pdf"
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(BoundedClient, "get", fake_get)
    monkeypatch.setattr("ftr.runtime.check_url", lambda *_: None)

    with closing(Collector(tmp_path, _settings(tmp_path))) as collector:
        t1 = collector.collect(
            TaskRequest(
                source_ids=["mof"],
                date_from=date(2024, 1, 1),
                date_to=date(2024, 12, 31),
                mode="rescan",
            )
        )
        assert t1.status == "PARTIAL"
        fail_att["flag"] = False
        t2 = collector.collect(
            TaskRequest(
                source_ids=["mof"],
                date_from=date(2024, 1, 1),
                date_to=date(2024, 12, 31),
                mode="rescan",
            )
        )
        d2 = associated_document(collector.repo.db, t2.task_id, "mof", link)
        assert d2 is not None
        att_ev_id = collector.repo.get_document(str(d2["id"])).attachments[0].evidence_id
        assert att_ev_id is not None
        ev = collector.repo.get_evidence(att_ev_id)
        # 故意篡改磁盘原件文件以破坏哈希
        (tmp_path / "evidence" / ev.relative_path).write_bytes(b"corrupted-bytes")

        # 续跑 T1：检测到本地文件损坏后必须重新下载，并重写/验证干净文件（此处因 evidence.save 同路径存在但校验哈希失败会显式报错，不会静默复用）
        calls.clear()
        res = collector.resume(t1.task_id)
        assert att1 in calls
        assert res.status == "PARTIAL"


def test_recover_record_and_add_document_guard_prevent_losing_saved_attachments_on_same_raw(
    tmp_path, monkeypatch
):
    """反例 1C & 存储守卫: 同一正文原件不得写入丢失已保存附件原件的退化版本。"""
    entry = load_sources().sources["mof"].entry
    link = entry + "t20240201_30.htm"
    att_url = "https://www.mof.gov.cn/zhengwuxinxi/zhengcefabu/annex30.pdf"
    good_html = _mof_detail("补正文通知", "修复后的正文。", attachments=[(att_url, "附件")])
    pdf_raw = _pdf_bytes("Annex 30")

    with closing(Repository(tmp_path)) as repo:
        store = EvidenceStore(tmp_path)
        empty_ev = store.save(b"<html><body><h2>empty</h2></body></html>", link, link, "text/html")
        good_ev = store.save(good_html, link, link, "text/html")
        att_ev = store.save(pdf_raw, att_url, att_url, "application/pdf")
        for ev in (empty_ev, good_ev, att_ev):
            repo.save_evidence(ev)

        t1 = repo.create_task(
            TaskRequest(source_ids=["mof"], date_from=date(2024, 1, 1), date_to=date(2024, 12, 31))
        )
        t2 = repo.create_task(
            TaskRequest(source_ids=["mof"], date_from=date(2024, 1, 1), date_to=date(2024, 12, 31))
        )
        ref = DiscoveredRef(
            source_id="mof",
            url=link,
            listing_title="补正文通知",
            listing_date=date(2024, 2, 1),
            listing_date_kind="column_date",
            discovered_from="list-1",
        )
        repo.save_page(t1, "mof", [ref], None)
        repo.set_ref_state(t1, "mof", link, "SAVED")

        # T1 存了缺正文无附件的 D1 (v1.1)
        d1 = DocumentRecord(
            source_id="mof",
            source_url=link,
            canonical_url=link,
            listing_title="补正文通知",
            title="补正文通知",
            document_type=DocumentType.POLICY_FILE,
            listing_date=date(2024, 2, 1),
            listing_date_kind="column_date",
            body_text="",
            body_sha256=digest(b""),
            evidence_id=empty_ev.evidence_id,
            quality_state="quarantined",
            limitations=["正文区域未可靠定位", "标题或正文缺失"],
        )
        d1_id, _ = repo.add_document(t1, d1)

        # T2 采到了完整正文 + 已保存附件的 D2 (v2.1, validated)
        d2 = DocumentRecord(
            source_id="mof",
            source_url=link,
            canonical_url=link,
            listing_title="补正文通知",
            title="补正文通知",
            document_type=DocumentType.POLICY_FILE,
            listing_date=date(2024, 2, 1),
            listing_date_kind="column_date",
            body_text="修复后的正文。",
            body_sha256=digest("修复后的正文。".encode()),
            evidence_id=good_ev.evidence_id,
            attachments=[
                Attachment(
                    url=att_url,
                    label="附件",
                    download_state="saved",
                    extraction_state="text",
                    evidence_id=att_ev.evidence_id,
                    text="Annex 30",
                )
            ],
            quality_state="validated",
        )
        d2_id, _ = repo.add_document(t2, d2)

        # 直接调用 add_document 试图用缺原件退化版覆盖同 raw_sha256 的 D2：必须被存储守卫拒绝
        degraded = d2.model_copy(
            deep=True,
            update={
                "record_id": new_id(),
                "quality_state": "quarantined",
                "limitations": ["部分附件未保存"],
            },
        )
        degraded.attachments[0].download_state = "failed"
        degraded.attachments[0].evidence_id = None
        degraded.attachments[0].text = None
        with pytest.raises(ValueError, match="原件"):
            repo.add_document(t2, degraded)

    # 通过 Collector.recover_record(d1_id) 补正文撞上同 raw_sha256 已含附件的 D2：绝不可把 D2 附件原件抹掉
    monkeypatch.setattr("ftr.runtime.check_url", lambda *_: None)
    monkeypatch.setattr(BoundedClient, "get", lambda _c, url: (good_html, url, "text/html"))
    with closing(Collector(tmp_path, _settings(tmp_path))) as collector:
        with pytest.raises(ValueError, match="原件"):
            collector.recover_record(d1_id)
        latest = collector.repo.latest_document_row("mof", link)
        assert latest is not None and str(latest["id"]) == d2_id
        assert latest["quality_state"] == "validated"
        assert collector.repo.get_document(d2_id).attachments[0].evidence_id == att_ev.evidence_id


def test_bounded_source_resume_on_multi_source_task_never_claims_complete(tmp_path, monkeypatch):
    """反例 2A: 多来源任务单源有界续跑后，若其余来源尚未完成，绝不可把任务状态写成 COMPLETED/WAITING_DECISION。"""
    entry = load_sources().sources["mof"].entry
    listing_raw = _mof_listing(
        [("t20240201_40.htm", "单页已存在政策", "2024-02-01")], total_pages=1
    )
    detail_raw = _mof_detail("单页已存在政策", "已复核正文。")

    monkeypatch.setattr("ftr.runtime.check_url", lambda *_: None)
    monkeypatch.setattr(
        BoundedClient,
        "get",
        lambda _c, url: (listing_raw if url == entry else detail_raw, url, "text/html"),
    )

    with closing(Collector(tmp_path, _settings(tmp_path))) as collector:
        # 先让 mof 的这条政策在库中已复核，使后续 mof 单源续跑不会产生新 pending_decisions
        seed = collector.collect(
            TaskRequest(
                source_ids=["mof"],
                date_from=date(2024, 1, 1),
                date_to=date(2024, 12, 31),
                mode="rescan",
            )
        )
        _approve_all(collector.repo, seed.task_id)

        # 创建一个双来源任务 ["mof", "chinatax"]，其中 chinatax 尚未开始（discovery_done=0）
        multi_task_id = collector.repo.create_task(
            TaskRequest(
                source_ids=["mof", "chinatax"],
                date_from=date(2024, 1, 1),
                date_to=date(2024, 12, 31),
                mode="rescan",
            )
        )
        # 模拟 Repair 启用规则后的首次单源有界续跑（仅运行 mof）
        res = collector.resume(multi_task_id, bounded_source="mof")
        report = res.data["report"]

        assert report["completion"]["coverage"] == "INCOMPLETE"
        assert res.status == "PARTIAL"
        assert collector.repo.task(multi_task_id)["state"] == "PARTIAL"
        assert res.data["resume_argv"] is not None
        # sources 摘要仍须反映真实全任务来源，不能隐藏未开始的 chinatax
        returned_sources = {item["source_id"]: item for item in res.data["sources"]}
        assert set(returned_sources) == {"mof", "chinatax"}
        assert returned_sources["mof"]["discovery_done"] is True
        assert returned_sources["chinatax"]["discovery_done"] is False

        # 即使 mof 产生了待复核 pending_decisions，只要另一来源未完成仍须为 PARTIAL 而非 WAITING_DECISION
        new_link = entry + "t20240202_41.htm"
        listing_new = _mof_listing(
            [("t20240202_41.htm", "新增待复核政策", "2024-02-02")], total_pages=1
        )
        detail_new = _mof_detail("新增待复核政策", "全新正文。")
        monkeypatch.setattr(
            BoundedClient,
            "get",
            lambda _c, url: (listing_new if url == entry else detail_new, url, "text/html"),
        )
        multi_task_2 = collector.repo.create_task(
            TaskRequest(
                source_ids=["mof", "chinatax"],
                date_from=date(2024, 1, 1),
                date_to=date(2024, 12, 31),
                mode="rescan",
            )
        )
        res2 = collector.resume(multi_task_2, bounded_source="mof")
        assert res2.data["pending_decisions"] == 1
        assert res2.data["report"]["completion"]["coverage"] == "INCOMPLETE"
        assert res2.status == "PARTIAL"
        assert collector.repo.task(multi_task_2)["state"] == "PARTIAL"
        assert associated_document(collector.repo.db, multi_task_2, "mof", new_link) is not None


def test_v7_to_v8_migration_with_pagination_incremental_and_attachment_recovery_linkage(
    tmp_path, monkeypatch
):
    """端到端联动: v7 旧库升级 v8 -> 跨页断点续跑 -> 增量复用与边界保护 -> 版本绑定与已复核原件保持。"""
    entry = load_sources().sources["mof"].entry
    u1 = entry + "t20240201_51.htm"
    u2 = entry + "t20240202_52.htm"
    att1 = "https://www.mof.gov.cn/zhengwuxinxi/zhengcefabu/annex51.pdf"
    p1_raw = _mof_listing([("t20240201_51.htm", "分页通知一", "2024-02-01")], total_pages=2)
    p2_raw = _mof_listing([("t20240202_52.htm", "分页通知二", "2024-02-02")], total_pages=2)
    p2_drift_raw = _mof_listing([("t20240202_52.htm", "分页通知二", "2024-02-02")], total_pages=3)
    d1_raw = _mof_detail("分页通知一", "通知一正文。", attachments=[(att1, "附件一")])
    d2_raw = _mof_detail("分页通知二", "通知二正文。")
    pdf1 = _pdf_bytes("Annex 51")

    root = tmp_path / "v7-linked"
    page2_mode = {"drift": True}
    att_ok = {"ready": False}

    def fake_get(_client, url: str):
        if url == entry:
            return p1_raw, url, "text/html"
        if url.endswith("index_1.htm"):
            return (p2_drift_raw if page2_mode["drift"] else p2_raw), url, "text/html"
        if url == u1:
            return d1_raw, url, "text/html"
        if url == u2:
            return d2_raw, url, "text/html"
        if url == att1:
            if not att_ok["ready"]:
                raise TransientFailure("HTTP 503")
            return pdf1, url, "application/pdf"
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(BoundedClient, "get", fake_get)
    monkeypatch.setattr("ftr.runtime.check_url", lambda *_: None)

    # 1) 在当前库跑出第 1 页（附件失败，分页停在 page=2），再构造另一个旧复用任务（无确证证据），然后退回 v7 形态
    with closing(Collector(root, _settings(root))) as c_init:
        t_paginated = c_init.collect(
            TaskRequest(
                source_ids=["mof"],
                date_from=date(2024, 1, 1),
                date_to=date(2024, 12, 31),
                max_pages=1,
            )
        )
        assert t_paginated.status == "PARTIAL"
        v1_id = str(associated_document(c_init.repo.db, t_paginated.task_id, "mof", u1)["id"])

        # 退回真实 v7 旧库形态：移除 v8 表、触发器及 listing_page 审计，设 user_version=7
        c_init.repo.db.execute("DROP TABLE task_document_bindings")
        c_init.repo.db.execute("DROP TABLE attachment_notes")
        c_init.repo.db.execute("DROP TABLE attachment_note_reviews")
        c_init.repo.db.execute("DROP TABLE research_dispositions")
        c_init.repo.db.execute("DROP TABLE research_registrations")
        c_init.repo.db.execute("DELETE FROM audit WHERE event='listing_page'")
        c_init.repo.db.execute("PRAGMA user_version=7")
        c_init.repo.db.commit()

    db_file = root / "database.sqlite3"
    v7_bytes = db_file.read_bytes()

    # 2) 只读检查 v7 旧库绝不写库、准确恢复确证绑定
    with data_lock(root), closing(Repository(root, readonly=True)) as ro:
        assert ro.db.execute("PRAGMA user_version").fetchone()[0] == 7
        rep_ro = task_report(ro.db, t_paginated.task_id)
        assert rep_ro["sources"][0]["documents_saved"] == 1
        assert rep_ro["sources"][0]["next_page"] == 2
        assert rep_ro["completion"]["coverage"] == "INCOMPLETE"
        assert rep_ro["completion"]["downloads"] == "INCOMPLETE"
    assert db_file.read_bytes() == v7_bytes

    # 3) 写路径升级到 v8 + 自动迁移前备份 + 续跑恢复附件 + 第 2 页遇总页数漂移被拦
    att_ok["ready"] = True
    with closing(Collector(root, _settings(root))) as c_v8:
        assert c_v8.repo.db.execute("PRAGMA user_version").fetchone()[0] == 8
        res_drift = c_v8.resume(t_paginated.task_id)
        assert res_drift.status == "PARTIAL"
        rep_drift = res_drift.data["report"]
        assert rep_drift["completion"]["coverage"] == "INCOMPLETE"
        assert rep_drift["sources"][0]["next_page"] == 2
        assert any(
            f["details"].get("integrity_code") == "LISTING_TOTAL_DRIFT"
            for f in rep_drift["failures"]
            if not f["resolved"]
        )

        # 4) 第 2 页恢复正常 -> 续跑完成全部 2 页并清除 discover 故障
        page2_mode["drift"] = False
        res_done = c_v8.resume(t_paginated.task_id)
        assert res_done.status == "WAITING_DECISION"
        rep_done = res_done.data["report"]
        assert rep_done["completion"]["coverage"] == "COMPLETE"
        assert rep_done["completion"]["downloads"] == "COMPLETE"
        assert rep_done["active_failure_count"] == 0
        assert rep_done["sources"][0]["pages_scanned"] == 2
        assert rep_done["sources"][0]["documents_saved"] == 2

        # 复核通过全部资料 -> validated
        _approve_all(c_v8.repo, t_paginated.task_id)
        b_u1 = associated_document_binding(c_v8.repo.db, t_paginated.task_id, "mof", u1)
        assert b_u1["original_record_id"] == v1_id
        assert b_u1["original_bound_at"] is None
        assert b_u1["binding_kind"] == "attachment_recovered"
        assert b_u1["current_quality_state"] == "validated"
        u1_valid_id = str(b_u1["record_id"])

        # 5) 增量新任务复用已复核资料并固定绑定，不触发重抓且不漂移旧任务版本
        t_inc = c_v8.collect(
            TaskRequest(
                source_ids=["mof"],
                date_from=date(2024, 1, 1),
                date_to=date(2024, 12, 31),
                mode="incremental",
            )
        )
        assert t_inc.status == "COMPLETED"
        inc_src = t_inc.data["report"]["sources"][0]
        assert inc_src["queue"].get("UNCHANGED_SKIP") == 2
        assert inc_src["review_at_task"] == {"validated": 2}
        assert associated_document(c_v8.repo.db, t_inc.task_id, "mof", u1)["id"] == u1_valid_id

    # 6) 校验迁移自动生成的 v7 备份完整可恢复
    backups = list(tmp_path.glob("v7-linked-migration-*"))
    assert len(backups) == 1
    verify_backup(backups[0])
    restored = tmp_path / "v7-restored"
    restore_backup(backups[0], restored)
    with sqlite3.connect(restored / "database.sqlite3") as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 7


def test_legacy_discover_failure_resolves_only_matching_source_and_page_without_false_complete(
    tmp_path, monkeypatch
):
    """专项: 旧无 URL 的 discover 故障仅在同源同页通过后收敛；其他页/来源/URL/附件故障不误清且阻止假完成。"""
    entry = load_sources().sources["mof"].entry
    u1 = entry + "t20240201_61.htm"
    p1_raw = _mof_listing([("t20240201_61.htm", "收敛测试通知", "2024-02-01")], total_pages=1)
    d1_raw = _mof_detail("收敛测试通知", "收敛测试正文。")

    monkeypatch.setattr("ftr.runtime.check_url", lambda *_: None)
    monkeypatch.setattr(
        BoundedClient,
        "get",
        lambda _c, url: (p1_raw if url == entry else d1_raw, url, "text/html"),
    )

    with closing(Collector(tmp_path, _settings(tmp_path))) as collector:
        # 1) 正例：旧无 URL 但带 page=1 的 discover 故障，在第 1 页成功后精准收敛，任务可正常进入 WAITING_DECISION
        t_ok = collector.repo.create_task(
            TaskRequest(
                source_ids=["mof"],
                date_from=date(2024, 1, 1),
                date_to=date(2024, 12, 31),
                mode="rescan",
            )
        )
        fid_same_page = collector.repo.add_failure(
            t_ok,
            "mof",
            "STRUCTURE_DRIFT",
            {"stage": "discover", "page": 1, "rule_version": "legacy"},
        )
        r_ok = collector.resume(t_ok)
        assert r_ok.status == "WAITING_DECISION"
        assert r_ok.data["report"]["active_failure_count"] == 0
        f_ok = {f["failure_id"]: f["resolved"] for f in r_ok.data["report"]["failures"]}
        assert f_ok[fid_same_page] is True
        assert associated_document(collector.repo.db, t_ok, "mof", u1) is not None

        # 2) 反例：同源不同页(page=2)、其他来源(chinatax page=1)、带不同 URL 的 discover、无 page 故障、
        #    以及附件未解决故障均不得被 mof 第 1 页通过误清，且存在未核清采集故障时绝不可假报 COMPLETED/WAITING_DECISION
        t_guard = collector.repo.create_task(
            TaskRequest(
                source_ids=["mof"],
                date_from=date(2024, 1, 1),
                date_to=date(2024, 12, 31),
                mode="rescan",
            )
        )
        fid_p1 = collector.repo.add_failure(
            t_guard, "mof", "STRUCTURE_DRIFT", {"stage": "discover", "page": 1}
        )
        fid_p2 = collector.repo.add_failure(
            t_guard, "mof", "STRUCTURE_DRIFT", {"stage": "discover", "page": 2}
        )
        fid_other_source = collector.repo.add_failure(
            t_guard, "chinatax", "STRUCTURE_DRIFT", {"stage": "discover", "page": 1}
        )
        fid_other_url = collector.repo.add_failure(
            t_guard,
            "mof",
            "STRUCTURE_DRIFT",
            {
                "stage": "discover",
                "page": 1,
                "url": "https://www.mof.gov.cn/zhengwuxinxi/zhengcefabu/index_9.htm",
                "url_digest": digest(
                    b"https://www.mof.gov.cn/zhengwuxinxi/zhengcefabu/index_9.htm"
                ),
            },
        )
        fid_no_page = collector.repo.add_failure(
            t_guard, "mof", "ACCESS_RESTRICTED", {"stage": "discover"}
        )
        fid_att = collector.repo.add_failure(
            t_guard,
            "mof",
            "TRANSIENT_NETWORK",
            {
                "stage": "attachment",
                "page": 1,
                "url": "https://www.mof.gov.cn/zhengwuxinxi/zhengcefabu/unrecovered.pdf",
                "url_digest": digest(
                    b"https://www.mof.gov.cn/zhengwuxinxi/zhengcefabu/unrecovered.pdf"
                ),
            },
        )

        r_guard = collector.resume(t_guard)
        f_map = {f["failure_id"]: f["resolved"] for f in r_guard.data["report"]["failures"]}
        assert f_map[fid_p1] is True
        assert f_map[fid_p2] is False
        assert f_map[fid_other_source] is False
        assert f_map[fid_other_url] is False
        assert f_map[fid_no_page] is False
        assert f_map[fid_att] is False
        # 存在未核清采集故障时必须为 PARTIAL，不可假报 COMPLETED/WAITING_DECISION
        assert r_guard.status == "PARTIAL"
        assert collector.repo.task(t_guard)["state"] == "PARTIAL"
        assert r_guard.data["report"]["completion"]["downloads"] == "INCOMPLETE"


def test_attachment_set_full_replacement_allowed_while_degradation_and_unverified_rejected(
    tmp_path,
):
    """专项: 同正文合法整体替换新完整附件（有真实新证据且保留旧版）放行；空集合/删减/未保存/伪造证据均拒绝。"""
    entry = load_sources().sources["mof"].entry
    link = entry + "t20240201_70.htm"
    att_old_url = "https://www.mof.gov.cn/zhengwuxinxi/zhengcefabu/old70.pdf"
    att_new_url = "https://www.mof.gov.cn/zhengwuxinxi/zhengcefabu/new70.pdf"
    att_extra_url = "https://www.mof.gov.cn/zhengwuxinxi/zhengcefabu/extra70.pdf"
    html_raw = _mof_detail("整体替换测试政策", "测试正文。")
    pdf_old = _pdf_bytes("Old Annex 70")
    pdf_new = _pdf_bytes("New Complete Annex 70")

    with closing(Repository(tmp_path)) as repo:
        store = EvidenceStore(tmp_path)
        body_ev = store.save(html_raw, link, link, "text/html")
        ev_old = store.save(pdf_old, att_old_url, att_old_url, "application/pdf")
        ev_new = store.save(pdf_new, att_new_url, att_new_url, "application/pdf")
        for ev in (body_ev, ev_old, ev_new):
            repo.save_evidence(ev)

        task = repo.create_task(
            TaskRequest(source_ids=["mof"], date_from=date(2024, 1, 1), date_to=date(2024, 12, 31))
        )
        base = DocumentRecord(
            source_id="mof",
            source_url=link,
            canonical_url=link,
            listing_title="整体替换测试政策",
            title="整体替换测试政策",
            document_type=DocumentType.POLICY_FILE,
            listing_date=date(2024, 2, 1),
            listing_date_kind="column_date",
            body_text="测试正文。",
            body_sha256=digest("测试正文。".encode()),
            evidence_id=body_ev.evidence_id,
            attachments=[
                Attachment(
                    url=att_old_url,
                    label="旧附件",
                    download_state="saved",
                    extraction_state="text",
                    evidence_id=ev_old.evidence_id,
                    text="Old Annex 70",
                )
            ],
            quality_state="validated",
        )
        base_id, _ = repo.add_document(task, base)

        # 反例 1：空集合不得覆盖已有已保存附件
        empty_atts = base.model_copy(
            deep=True,
            update={"record_id": new_id(), "attachments": [], "quality_state": "collected"},
        )
        with pytest.raises(ValueError, match="原件"):
            repo.add_document(task, empty_atts)

        # 反例 2：替换集合不完整（含未保存附件）不得放行
        partial_replace = base.model_copy(
            deep=True,
            update={
                "record_id": new_id(),
                "quality_state": "quarantined",
                "attachments": [
                    Attachment(
                        url=att_new_url,
                        label="新附件1",
                        download_state="saved",
                        extraction_state="text",
                        evidence_id=ev_new.evidence_id,
                        text="New Complete Annex 70",
                    ),
                    Attachment(
                        url=att_extra_url,
                        label="未保存附件2",
                        download_state="failed",
                        extraction_state="failed",
                    ),
                ],
            },
        )
        with pytest.raises(ValueError, match="原件"):
            repo.add_document(task, partial_replace)

        # 反例 3：伪造不存在于 evidence 表的证据 ID 不得放行
        fake_ev = base.model_copy(
            deep=True,
            update={
                "record_id": new_id(),
                "quality_state": "collected",
                "attachments": [
                    Attachment(
                        url=att_new_url,
                        label="伪造证据",
                        download_state="saved",
                        extraction_state="text",
                        evidence_id="f" * 64,
                        text="forged",
                    )
                ],
            },
        )
        with pytest.raises(ValueError, match="原件"):
            repo.add_document(task, fake_ev)

        # 反例 4：同 URL 未保存即使附加一个已保存新 URL 也不得放行
        mixed_degraded = base.model_copy(
            deep=True,
            update={
                "record_id": new_id(),
                "quality_state": "quarantined",
                "attachments": [
                    Attachment(
                        url=att_old_url,
                        label="旧附件退化",
                        download_state="failed",
                        extraction_state="failed",
                    ),
                    Attachment(
                        url=att_new_url,
                        label="新附件",
                        download_state="saved",
                        extraction_state="text",
                        evidence_id=ev_new.evidence_id,
                        text="New Complete Annex 70",
                    ),
                ],
            },
        )
        with pytest.raises(ValueError, match="原件"):
            repo.add_document(task, mixed_degraded)

        # 正例：完整替换为不同 URL 的真实新 PDF（全部已保存、有真实新证据），合法建新版本且完整保留旧版
        full_replace = base.model_copy(
            deep=True,
            update={
                "record_id": new_id(),
                "quality_state": "collected",
                "attachments": [
                    Attachment(
                        url=att_new_url,
                        label="完整新附件",
                        download_state="saved",
                        extraction_state="text",
                        evidence_id=ev_new.evidence_id,
                        text="New Complete Annex 70",
                    )
                ],
            },
        )
        new_id_val, created = repo.add_document(task, full_replace)
        assert created and new_id_val != base_id
        # 旧版本与原件完整保留
        assert repo.get_document(base_id).attachments[0].evidence_id == ev_old.evidence_id
        assert repo.get_document(new_id_val).attachments[0].evidence_id == ev_new.evidence_id
