"""P1-11 历史检索、检索诊断、附件预检、主证资格判断与问题驱动补证清单测试。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from contextlib import closing
from datetime import date
from pathlib import Path

import pytest
from pydantic import ValidationError

from ftr.cli import parser, run
from ftr.evidence import EvidenceStore
from ftr.knowledge.indexing import read_evidence as real_read_evidence
from ftr.knowledge.service import Knowledge
from ftr.models import Attachment, DocumentRecord, DocumentType, TaskRequest, digest, new_id
from ftr.repository import Repository
from ftr.research_gaps import assess_record_eligibility
from ftr.runtime import data_lock

EXAMPLE_GAPS = Path(__file__).resolve().parents[1] / "docs/guides/examples/cit-gaps.json"


def invoke(root: Path, *args: str):
    return run(parser().parse_args(["--data-dir", str(root), *args]))


def _seed(tmp_path: Path) -> tuple[Repository, str]:
    repo = Repository(tmp_path)
    task = repo.create_task(
        TaskRequest(
            source_ids=["mof", "chinatax"],
            date_from=date(2018, 1, 1),
            date_to=date(2026, 12, 31),
        )
    )
    return repo, task


def _add_doc(
    repo: Repository,
    task_id: str,
    root: Path,
    *,
    url: str,
    title: str,
    body_text: str,
    source_id: str = "chinatax",
    document_number: str | None = None,
    quality_state: str = "validated",
    content_stage: str = "formal",
    issued_date: date | None = None,
    published_date: date | None = None,
    listing_date: date | None = None,
    listing_date_kind: str = "issued_date",
    limitations: list[str] | None = None,
    attachments: list[tuple[str, str, str, str, str, str | None]] | None = None,
    record_id: str | None = None,
) -> DocumentRecord:
    store = EvidenceStore(root)
    body_ev = store.save(f"<html>{body_text}</html>".encode(), url, url, "text/html")
    repo.save_evidence(body_ev)
    built: list[Attachment] = []
    for a_url, label, role, dl_state, ex_state, text in attachments or []:
        ev_id = None
        if dl_state == "saved":
            media = "text/plain" if ex_state == "text" else "application/vnd.ms-excel"
            att_ev = store.save((text or f"bin-{label}").encode(), a_url, a_url, media)
            repo.save_evidence(att_ev)
            ev_id = att_ev.evidence_id
        built.append(
            Attachment(
                url=a_url,
                label=label,
                content_role=role,  # type: ignore[arg-type]
                download_state=dl_state,  # type: ignore[arg-type]
                extraction_state=ex_state,  # type: ignore[arg-type]
                evidence_id=ev_id,
                text=text if ex_state == "text" else None,
            )
        )
    rec = DocumentRecord(
        record_id=record_id or new_id(),
        source_id=source_id,
        source_url=url,
        canonical_url=url,
        listing_title=title,
        title=title,
        document_type=DocumentType.POLICY_ANNOUNCEMENT,
        listing_date=listing_date,
        listing_date_kind=listing_date_kind,
        document_number=document_number,
        content_stage=content_stage,  # type: ignore[arg-type]
        issued_date=issued_date,
        published_date=published_date,
        body_text=body_text,
        body_sha256=digest(body_text.encode()),
        evidence_id=body_ev.evidence_id,
        attachments=built,
        quality_state=quality_state,  # type: ignore[arg-type]
        limitations=limitations or [],
    )
    repo.add_document(task_id, rec)
    return rec


def _write_json(path: Path, payload: dict) -> str:
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return str(path)


def test_search_empty_missing_and_no_match(tmp_path):
    absent = tmp_path / "absent"
    res = invoke(absent, "search", "--query", "企业所得税")
    assert res.status == "COMPLETED" and res.data["records"] == []
    assert res.data["diagnostics"]["code"] == "empty_store_uncovered"
    assert res.data["diagnostics"]["store_state"] == "missing"
    assert not absent.exists()

    empty = tmp_path / "empty"
    repo, task = _seed(empty)
    repo.close()
    before = (empty / "database.sqlite3").read_bytes()
    e_res = invoke(empty, "search", "--query", "企业所得税")
    assert e_res.data["diagnostics"]["code"] == "empty_store_uncovered"
    assert e_res.data["diagnostics"]["store_state"] == "empty"
    assert (empty / "database.sqlite3").read_bytes() == before

    repo = Repository(empty)
    _add_doc(
        repo,
        task,
        empty,
        url="https://www.mof.gov.cn/a.htm",
        source_id="mof",
        title="甲",
        body_text="正文甲",
    )
    repo.close()
    nm = invoke(empty, "search", "--query", "完全不存在词XYZ")
    assert nm.data["records"] == [] and nm.data["diagnostics"]["code"] == "no_match"


def test_search_history_newer_pending_no_leak_and_no_unrelated_disk_io(tmp_path, monkeypatch):
    repo, task = _seed(tmp_path)
    try:
        url = "https://fgk.chinatax.gov.cn/zcfgk/c100012/c9990001/content.html"
        old = _add_doc(
            repo,
            task,
            tmp_path,
            url=url,
            title="虚构办法旧版",
            document_number="国家税务总局公告2018年第23号",
            body_text="虚构历史已审正文：第十条 留存备查。",
            quality_state="validated",
            record_id="rec-old",
        )
        _add_doc(
            repo,
            task,
            tmp_path,
            url=url,
            title="虚构办法新版",
            document_number="国家税务总局公告2018年第23号",
            body_text="待审秘密正文_DO_NOT_LEAK_987",
            quality_state="collected",
            record_id="rec-new",
        )
        # 额外放无关文档和无关历史，验证 search 绝不读取无关原件
        unrelated_url = "https://www.mof.gov.cn/unrelated.htm"
        unrel_v1 = _add_doc(
            repo,
            task,
            tmp_path,
            url=unrelated_url,
            source_id="mof",
            title="无关旧版",
            body_text="无关正文一",
        )
        unrel_v2 = _add_doc(
            repo,
            task,
            tmp_path,
            url=unrelated_url,
            source_id="mof",
            title="无关新版",
            body_text="无关正文二",
        )
        hit_ok = _add_doc(
            repo,
            task,
            tmp_path,
            url="https://www.mof.gov.cn/hit-ok.htm",
            source_id="mof",
            title="命中正常文件",
            body_text="专用检索词BETA",
        )
        Knowledge(repo).reindex()
    finally:
        repo.close()

    reads: list[str] = []

    def spy_read(r, eid):
        reads.append(eid)
        return real_read_evidence(r, eid)

    monkeypatch.setattr("ftr.research_gaps.read_evidence", spy_read)
    monkeypatch.setattr("ftr.knowledge.indexing.read_evidence", spy_read)

    before = (tmp_path / "database.sqlite3").read_bytes()

    # 默认 search 与 research prepare 均不回退历史、不泄漏待审正文
    default_res = invoke(tmp_path, "search", "--query", "虚构历史已审")
    assert default_res.data["records"] == []
    assert default_res.data["diagnostics"]["code"] == "history_hit_newer_pending"
    assert default_res.data["diagnostics"]["history_hint"] is True
    assert "待审秘密正文_DO_NOT_LEAK_987" not in default_res.model_dump_json()
    assert invoke(tmp_path, "research", "prepare", "--query", "虚构历史已审").data["records"] == []

    # search --history 显式展示旧已审与最新待审身份状态，不泄漏待审正文，且不读无关历史原件
    reads.clear()
    hist = invoke(tmp_path, "search", "--query", "虚构历史已审", "--history")
    assert hist.data["records"] == [] and hist.data["history_mode"] is True
    chain = hist.data["history"][0]
    assert (
        chain["latest"]["record_id"] == "rec-new"
        and chain["latest"]["quality_state"] == "collected"
    )
    assert "body_text" not in chain["latest"]
    assert chain["historical_validated"][0]["record_id"] == old.record_id
    assert chain["historical_validated"][0]["citable"] is False
    assert chain["historical_validated"][0]["research_usable"] is False
    assert "待审秘密正文_DO_NOT_LEAK_987" not in hist.model_dump_json()
    assert unrel_v1.evidence_id not in reads and unrel_v2.evidence_id not in reads
    assert old.evidence_id not in reads

    # 命中正常文档带 --history 时，同一个 evidence_id 最多读盘一次，无关文档 0 次读盘
    reads.clear()
    hit = invoke(tmp_path, "search", "--query", "专用检索词BETA", "--history")
    assert len(hit.data["records"]) == 1 and hit.data["diagnostics"]["code"] == "matched"
    assert reads.count(hit_ok.evidence_id) == 1
    assert unrel_v1.evidence_id not in reads and unrel_v2.evidence_id not in reads
    assert (tmp_path / "database.sqlite3").read_bytes() == before


def test_search_restricted_unreadable_attachment_and_tampered_evidence(tmp_path):
    repo, task = _seed(tmp_path)
    try:
        _add_doc(
            repo,
            task,
            tmp_path,
            url="https://www.mof.gov.cn/q-body.htm",
            source_id="mof",
            title="虚构受限正文",
            body_text="隔离秘密_RESTRICTED",
            quality_state="quarantined",
            limitations=["正文区域未可靠定位"],
        )
        att_doc = _add_doc(
            repo,
            task,
            tmp_path,
            url="https://www.mof.gov.cn/att-unparsed.htm",
            source_id="mof",
            title="虚构已审正文带未解析附件",
            body_text="已审正文，但附件未解析。",
            attachments=[
                (
                    "https://www.mof.gov.cn/s.doc",
                    "补充表.doc",
                    "supplement",
                    "saved",
                    "unsupported",
                    None,
                )
            ],
        )
        good = _add_doc(
            repo,
            task,
            tmp_path,
            url="https://www.mof.gov.cn/mix-ok.htm",
            source_id="mof",
            title="混合正常",
            body_text="共同词MIX",
        )
        _add_doc(
            repo,
            task,
            tmp_path,
            url="https://www.mof.gov.cn/mix-scan.htm",
            source_id="mof",
            title="混合扫描件",
            body_text="共同词MIX",
            quality_state="quarantined",
            limitations=["主附件原件已登记，但内容尚未解析"],
            attachments=[
                ("https://www.mof.gov.cn/s.pdf", "扫描.pdf", "primary", "saved", "scanned", None)
            ],
        )
        assert Knowledge(repo).source_state(att_doc.record_id) == "blocked"
        Knowledge(repo).reindex()
    finally:
        repo.close()

    r_res = invoke(tmp_path, "search", "--query", "虚构受限正文")
    assert r_res.data["records"] == [] and r_res.data["diagnostics"]["code"] == "restricted"
    assert "隔离秘密_RESTRICTED" not in r_res.model_dump_json()

    # 复现 review-attachment.py：返回 1 条兼容记录，但诊断严格标附件不可读且不可引用
    a_res = invoke(tmp_path, "search", "--query", "虚构已审正文带未解析附件")
    assert len(a_res.data["records"]) == 1
    assert a_res.data["diagnostics"]["code"] == "attachment_unreadable"
    assert a_res.data["diagnostics"]["citable_count"] == 0
    pf = a_res.data["diagnostics"]["record_preflight"][0]
    assert pf["source_state"] == "blocked" and pf["citable"] is False
    assert pf["attachment_preflight"]["items"][0]["readable"] is False

    # 混合告警与 --include-limited 不扩大门禁
    mix = invoke(tmp_path, "search", "--query", "共同词MIX")
    assert mix.data["diagnostics"]["code"] == "matched_with_warnings"
    lim = invoke(tmp_path, "search", "--query", "共同词MIX", "--include-limited")
    assert len(lim.data["records"]) == 2 and lim.data["diagnostics"]["citable_count"] == 1

    # 原件被篡改后，search 诊断立即阻断引用
    with closing(Repository(tmp_path, readonly=True)) as check_repo:
        ev = check_repo.get_evidence(good.evidence_id)
    (tmp_path / "evidence" / ev.relative_path).write_bytes(b"tampered")
    tampered = invoke(tmp_path, "search", "--query", "混合正常")
    assert tampered.data["diagnostics"]["code"] == "restricted"
    assert tampered.data["diagnostics"]["citable_count"] == 0


def test_gaps_example_cit_file_missing_store_and_g2_02_relation_check(tmp_path):
    assert EXAMPLE_GAPS.is_file()
    absent = tmp_path / "no-db"
    res = invoke(absent, "research", "gaps", "--file", str(EXAMPLE_GAPS))
    assert res.operation == "research gaps" and res.status == "COMPLETED"
    assert not absent.exists()

    data = res.data
    assert data["store_state"] == "missing" and data["readonly"] is True
    assert (
        data["summary"]["total_requirements"] == 2
        and data["summary"]["ready_for_research"] is False
    )
    assert len(data["missing_facts"]) >= 3 and len(data["follow_up_questions"]) >= 3

    by_id = {item["requirement_id"]: item for item in data["items"]}
    g5 = by_id["G5-01"]
    assert not g5["acquired"] and not g5["citable"] and g5["source_state"] == "missing"
    assert [c["clause"] for c in g5["clauses"]] == ["正文第十条", "附件目录第66项"]
    assert "G2-02" in g5["subsequent_change_check"]["relation_check_ids"]

    # G2-02 局部修改关系核查提示，且不推断税务结论
    assert data["summary"]["relation_check_count"] == 1
    rel = data["relation_checks"][0]
    assert rel["check_id"] == "G2-02"
    assert rel["status"] == "blocked_missing_or_ineligible_source"
    assert "不构成税务" in data["no_tax_conclusion_notice"]

    # 产出的 official_urls 与 request_preview_fields 可直接过 collect --urls-file --preview 校验
    preview = data["collection_preview"]
    assert (
        preview["ready"] is True
        and preview["executed"] is False
        and len(preview["official_urls"]) == 2
        and preview["request_preview_fields"]["mode"] == "targeted"
        and len(preview["request_preview_fields"]["official_urls"]) == 2
    )
    urls_file = tmp_path / "candidates.json"
    urls_file.write_text(json.dumps(preview["official_urls"], ensure_ascii=False), encoding="utf-8")
    col = invoke(
        absent,
        "collect",
        "--urls-file",
        str(urls_file),
        "--date-from",
        "2018-01-01",
        "--date-to",
        "2026-11-06",
        "--preview",
    )
    assert col.status == "PREVIEW" and col.data["request"]["mode"] == "targeted"
    assert not absent.exists()


def _bad_gap_payload(case: str) -> dict:
    base_req: dict = {
        "requirement_id": "r1",
        "document_number": "国家税务总局公告2018年第23号",
        "clauses": [{"clause": "第十条", "target_part": "body"}],
    }
    if case == "extra_field":
        return {"question": "q", "extra_field": 1, "requirements": [base_req]}
    if case == "fuzzy_number":
        return {"question": "q", "requirements": [{**base_req, "document_number": "23号文"}]}
    if case == "outside_url":
        url = {
            "source_id": "chinatax",
            "url": "https://evil.example.com/23.html",
            "title": "x",
            "topic_id": "cit-filing",
            "reason": "x",
        }
        return {"question": "q", "requirements": [{**base_req, "official_urls": [url]}]}
    if case == "cred_url":
        url = {
            "source_id": "chinatax",
            "url": "https://u:p@fgk.chinatax.gov.cn/a.html",
            "title": "x",
            "topic_id": "cit-filing",
            "reason": "x",
        }
        return {"question": "q", "requirements": [{**base_req, "official_urls": [url]}]}
    if case == "empty_clauses":
        return {"question": "q", "requirements": [{**base_req, "clauses": []}]}
    if case == "same_relation":
        rel = {
            "check_id": "dup",
            "source_document_number": "国家税务总局公告2018年第23号",
            "target_document_number": "国家税务总局公告2018年第23号",
            "scope": "同文号",
        }
        return {"question": "q", "requirements": [base_req], "relation_checks": [rel]}
    extra_url = {
        "source_id": "chinatax",
        "url": "https://fgk.chinatax.gov.cn/extra-101.html",
        "title": "101",
        "topic_id": "cit-filing",
        "reason": "超上限",
    }
    top_urls = [
        {
            "source_id": "chinatax",
            "url": f"https://fgk.chinatax.gov.cn/u{i}.html",
            "title": f"t{i}",
            "topic_id": "cit-filing",
            "reason": "r",
        }
        for i in range(100)
    ]
    return {
        "question": "q",
        "requirements": [{**base_req, "official_urls": [extra_url]}],
        "official_urls": top_urls,
    }


@pytest.mark.parametrize(
    "case",
    [
        "extra_field",
        "fuzzy_number",
        "outside_url",
        "cred_url",
        "empty_clauses",
        "same_relation",
        "over_100_urls",
    ],
)
def test_gaps_rejects_strict_invalid_inputs_and_over_100_urls(tmp_path, case):
    absent = tmp_path / "no-db"
    req_path = _write_json(tmp_path / "bad.json", _bad_gap_payload(case))
    with pytest.raises((ValidationError, ValueError)):
        invoke(absent, "research", "gaps", "--file", req_path)
    assert not absent.exists()


def test_gaps_exact_doc_number_and_unassigned_urls_never_leaked(tmp_path):
    repo, task = _seed(tmp_path)
    try:
        _add_doc(
            repo,
            task,
            tmp_path,
            url="https://fgk.chinatax.gov.cn/zcfgk/c100012/c5241820/content.html",
            title="虚构预缴公告（提及国家税务总局公告2018年第23号）",
            document_number="国家税务总局公告2025年第17号",
            issued_date=date(2025, 7, 1),
            body_text="第一条 规范预缴。\n第八条 施行日期，并参考国家税务总局公告2018年第23号第十条。",
            attachments=[
                (
                    "https://fgk.chinatax.gov.cn/zcfgk/c100012/c5241820/files/f.txt",
                    "申报说明.txt",
                    "primary",
                    "saved",
                    "text",
                    "申报说明正文。",
                )
            ],
        )
        # 近似文号或无文号均不得算作 2018年第23号
        _add_doc(
            repo,
            task,
            tmp_path,
            url="https://fgk.chinatax.gov.cn/zcfgk/c100012/c9990002/content.html",
            title="230号",
            document_number="国家税务总局公告2018年第230号",
            body_text="第十条 非23号。",
        )
        _add_doc(
            repo,
            task,
            tmp_path,
            url="https://www.mof.gov.cn/joint-23.htm",
            source_id="mof",
            title="联合23号",
            document_number="财政部 税务总局公告2018年第23号",
            body_text="第十条 联合发文。",
        )
        _add_doc(
            repo,
            task,
            tmp_path,
            url="https://fgk.chinatax.gov.cn/zcfgk/c100012/c9990003/content.html",
            title="宣传稿提及国家税务总局公告2018年第23号",
            document_number=None,
            body_text="第十条 无结构化文号。",
        )
        Knowledge(repo).reindex()
    finally:
        repo.close()

    # 顶层混入未分配的合法 URL（无文号或属于其他文号），验证绝不自动带出
    payload = json.loads(EXAMPLE_GAPS.read_text(encoding="utf-8"))
    payload["official_urls"] = [
        {
            "source_id": "mof",
            "url": "https://www.mof.gov.cn/unassigned-no-num.htm",
            "title": "未分配URL1",
            "topic_id": "cit-filing",
            "reason": "未归属任何核验项",
        },
        {
            "source_id": "mof",
            "url": "https://www.mof.gov.cn/unassigned-other-num.htm",
            "title": "未分配URL2",
            "document_number": "财税〔2020〕99号",
            "topic_id": "cit-filing",
            "reason": "属于非清单文号",
        },
    ]
    res = invoke(
        tmp_path, "research", "gaps", "--file", _write_json(tmp_path / "req.json", payload)
    )
    by_id = {i["requirement_id"]: i for i in res.data["items"]}
    assert by_id["G5-01"]["acquired"] is False and by_id["G5-01"]["mentioned_only_records"]
    assert by_id["G4-02"]["citable"] is True

    preview = res.data["collection_preview"]
    assert [u["document_number"] for u in preview["official_urls"]] == [
        "国家税务总局公告2018年第23号"
    ]
    assert preview["request_preview_fields"]["mode"] == "targeted"
    assert [u["document_number"] for u in preview["request_preview_fields"]["official_urls"]] == [
        "国家税务总局公告2018年第23号"
    ]
    assert preview["ignored_unassigned_url_count"] == 2


def test_gaps_as_of_cutoff_and_draft_blocked_via_unified_eligibility(tmp_path):
    """晚于截止日成文/公开或草案不能作合格主证，须待核且 ready_for_research 必须为 False。"""
    repo, task = _seed(tmp_path)
    try:
        draft_doc = _add_doc(
            repo,
            task,
            tmp_path,
            url="https://fgk.chinatax.gov.cn/zcfgk/c100012/c5194795/content.html",
            title="虚构征求意见稿",
            document_number="国家税务总局公告2018年第23号",
            content_stage="draft",
            issued_date=date(2018, 4, 25),
            body_text="第十条 草案正文。",
        )
        future_doc = _add_doc(
            repo,
            task,
            tmp_path,
            url="https://fgk.chinatax.gov.cn/zcfgk/c100012/c5241820/content.html",
            title="虚构晚于截止日公告",
            document_number="国家税务总局公告2025年第17号",
            content_stage="formal",
            issued_date=date(2025, 11, 10),
            published_date=date(2025, 11, 12),
            body_text="第一条 晚于截止日正文。",
        )
        Knowledge(repo).reindex()

        # 直接验证统一资格函数
        draft_elig = assess_record_eligibility(repo, draft_doc, as_of=date(2025, 11, 1))
        assert draft_elig["eligible"] is False and draft_elig["status"] == "needs_review"
        assert draft_elig["is_draft"] is True

        future_elig = assess_record_eligibility(repo, future_doc, as_of=date(2025, 11, 1))
        assert future_elig["eligible"] is False and future_elig["status"] == "needs_review"
        assert future_elig["after_as_of"] is True

        ok_elig = assess_record_eligibility(repo, future_doc, as_of=date(2025, 12, 1))
        assert ok_elig["eligible"] is True and ok_elig["status"] == "eligible"

        # column_date 与 unknown 栏目日期不能冒充公开日期；明确语义 column_publication_date 才按截止日阻断
        col_date_doc = _add_doc(
            repo,
            task,
            tmp_path,
            url="https://www.mof.gov.cn/col-date.htm",
            source_id="mof",
            title="普通栏目日期文件",
            document_number="财税〔2024〕81号",
            listing_date=date(2026, 1, 15),
            listing_date_kind="column_date",
            body_text="第一条 正文。",
        )
        unknown_date_doc = _add_doc(
            repo,
            task,
            tmp_path,
            url="https://www.mof.gov.cn/unk-date.htm",
            source_id="mof",
            title="未知日期语义文件",
            document_number="财税〔2024〕82号",
            listing_date=date(2026, 1, 15),
            listing_date_kind="unknown",
            body_text="第一条 正文。",
        )
        pub_col_doc = _add_doc(
            repo,
            task,
            tmp_path,
            url="https://www.mof.gov.cn/pub-col-date.htm",
            source_id="mof",
            title="明确栏目发布日期文件",
            document_number="财税〔2024〕83号",
            listing_date=date(2026, 1, 15),
            listing_date_kind="column_publication_date",
            body_text="第一条 正文。",
        )
        assert (
            assess_record_eligibility(repo, col_date_doc, as_of=date(2025, 11, 1))["eligible"]
            is True
        )
        assert (
            assess_record_eligibility(repo, unknown_date_doc, as_of=date(2025, 11, 1))["eligible"]
            is True
        )
        pub_col_elig = assess_record_eligibility(repo, pub_col_doc, as_of=date(2025, 11, 1))
        assert pub_col_elig["eligible"] is False and pub_col_elig["after_as_of"] is True
        assert pub_col_elig["status"] == "needs_review"
    finally:
        repo.close()

    req_file = _write_json(
        tmp_path / "asof.json",
        {
            "question": "截止日与草案主证核验",
            "as_of": "2025-11-01",
            "required_facts": ["所属期"],
            "known_facts": {"所属期": "2025年度"},
            "requirements": [
                {
                    "requirement_id": "R-DRAFT",
                    "document_number": "国家税务总局公告2018年第23号",
                    "clauses": [{"clause": "正文第十条", "target_part": "body"}],
                },
                {
                    "requirement_id": "R-FUTURE",
                    "document_number": "国家税务总局公告2025年第17号",
                    "clauses": [{"clause": "正文第一条", "target_part": "body"}],
                },
            ],
        },
    )
    res = invoke(tmp_path, "research", "gaps", "--file", req_file)
    by_id = {i["requirement_id"]: i for i in res.data["items"]}
    assert (
        by_id["R-DRAFT"]["citable"] is False
        and by_id["R-DRAFT"]["eligibility_status"] == "needs_review"
    )
    assert (
        by_id["R-FUTURE"]["citable"] is False
        and by_id["R-FUTURE"]["eligibility_status"] == "needs_review"
    )
    assert res.data["summary"]["ready_for_research"] is False


def test_gaps_clause_anti_false_positive_and_attachment_gate(tmp_path):
    """覆盖：附件门禁阻断、仅正文转引第十条不判命中、第十条第二款不降级到第十条、第66项独立核查。"""
    # 1. 附件未解析 -> 复用 Knowledge.source_state=blocked，正文第十条也保持阻断
    d1 = tmp_path / "att-blocked"
    repo, task = _seed(d1)
    try:
        doc = _add_doc(
            repo,
            task,
            d1,
            url="https://fgk.chinatax.gov.cn/zcfgk/c100012/c5194795/content.html",
            title="虚构办理办法",
            document_number="国家税务总局公告2018年第23号",
            body_text="第十条 虚构正文第十条。",
            attachments=[
                (
                    "https://fgk.chinatax.gov.cn/zcfgk/c100012/c5194795/files/cat.xls",
                    "优惠事项办理目录.xls",
                    "primary",
                    "saved",
                    "unsupported",
                    None,
                )
            ],
        )
        assert Knowledge(repo).source_state(doc.record_id) == "blocked"
        Knowledge(repo).reindex()
    finally:
        repo.close()

    r1 = invoke(d1, "research", "gaps", "--file", str(EXAMPLE_GAPS))
    g5_1 = next(i for i in r1.data["items"] if i["requirement_id"] == "G5-01")
    cl1 = {c["clause"]: c for c in g5_1["clauses"]}
    assert (
        cl1["附件目录第66项"]["clause_status"] == "attachment_unreadable"
        and not cl1["附件目录第66项"]["citable"]
    )
    assert cl1["正文第十条"]["clause_status"] == "located" and cl1["正文第十条"]["citable"] is False
    assert g5_1["citable"] is False

    # 2. 正文仅“参见本办法第十条”、无“第二款”显式标识、附件中仅提及第66项或仅含166/660 -> 均阻断
    d2 = tmp_path / "false-positive"
    repo, task = _seed(d2)
    try:
        _add_doc(
            repo,
            task,
            d2,
            url="https://fgk.chinatax.gov.cn/zcfgk/c100012/c5194795/content.html",
            title="虚构仅转引文件",
            document_number="国家税务总局公告2018年第23号",
            body_text="第一条 有关事项参见本办法第十条执行。\n第十一条 非第十条。\n第二十条 非第十条。",
            attachments=[
                (
                    "https://fgk.chinatax.gov.cn/zcfgk/c100012/c5194795/files/cat.txt",
                    "优惠事项办理目录.txt",
                    "primary",
                    "saved",
                    "text",
                    "说明：以下事项参见第66项。\n65. 项六五\n166. 项一六六\n660. 项六六零",
                )
            ],
        )
        _add_doc(
            repo,
            task,
            d2,
            url="https://fgk.chinatax.gov.cn/zcfgk/c100012/c5241820/content.html",
            title="虚构仅有第十条单段",
            document_number="国家税务总局公告2025年第17号",
            body_text="第十条 第一自然段正文。\n本条第二自然段无显式款号标注。",
        )
        Knowledge(repo).reindex()
    finally:
        repo.close()

    fp_req = _write_json(
        d2 / "fp.json",
        {
            "question": "防误判条款测试",
            "required_facts": ["所属期"],
            "known_facts": {"所属期": "   "},
            "requirements": [
                {
                    "requirement_id": "REF-ONLY",
                    "document_number": "国家税务总局公告2018年第23号",
                    "clauses": [
                        {"clause": "正文第十条", "target_part": "body"},
                        {"clause": "附件目录第66项", "target_part": "attachment"},
                    ],
                },
                {
                    "requirement_id": "SUB-PARA",
                    "document_number": "国家税务总局公告2025年第17号",
                    "clauses": [{"clause": "第十条第二款", "target_part": "body"}],
                },
            ],
        },
    )
    r2 = invoke(d2, "research", "gaps", "--file", fp_req)
    by2 = {i["requirement_id"]: i for i in r2.data["items"]}
    ref_cl = {c["clause"]: c for c in by2["REF-ONLY"]["clauses"]}
    assert (
        ref_cl["正文第十条"]["clause_status"] == "uncertain"
        and ref_cl["正文第十条"]["citable"] is False
    )
    assert (
        ref_cl["附件目录第66项"]["clause_status"] == "uncertain"
        and ref_cl["附件目录第66项"]["citable"] is False
    )
    sub_cl = by2["SUB-PARA"]["clauses"][0]
    assert sub_cl["clause_status"] == "uncertain" and sub_cl["citable"] is False
    assert "所属期" in r2.data["missing_facts"]

    # 3. 两份文件均完备且段首/目录行首命中 -> 条款可引用且 G2-02 转为人工核查关系提示
    d3 = tmp_path / "both-ok"
    repo, task = _seed(d3)
    try:
        _add_doc(
            repo,
            task,
            d3,
            url="https://fgk.chinatax.gov.cn/zcfgk/c100012/c5194795/content.html",
            title="虚构办理办法",
            document_number="国家税务总局公告2018年第23号",
            issued_date=date(2018, 4, 25),
            body_text="第10条 留存备查要求。",
            attachments=[
                (
                    "https://fgk.chinatax.gov.cn/zcfgk/c100012/c5194795/files/cat.txt",
                    "优惠事项办理目录.txt",
                    "primary",
                    "saved",
                    "text",
                    "65. 前一项\n66. 虚构第66项目录条目",
                )
            ],
        )
        _add_doc(
            repo,
            task,
            d3,
            url="https://fgk.chinatax.gov.cn/zcfgk/c100012/c5241820/content.html",
            title="虚构预缴公告",
            document_number="国家税务总局公告2025年第17号",
            issued_date=date(2025, 7, 1),
            body_text="第一条 预缴口径。\n第八条 施行时间。",
            attachments=[
                (
                    "https://fgk.chinatax.gov.cn/zcfgk/c100012/c5241820/files/f.txt",
                    "预缴附件.txt",
                    "primary",
                    "saved",
                    "text",
                    "附件正文。",
                )
            ],
        )
        Knowledge(repo).reindex()
    finally:
        repo.close()

    r3 = invoke(d3, "research", "gaps", "--file", str(EXAMPLE_GAPS))
    assert all(i["citable"] is True for i in r3.data["items"])
    assert r3.data["relation_checks"][0]["status"] == "requires_manual_relation_check"
    assert r3.data["collection_preview"]["official_urls"] == []
    assert r3.data["summary"]["ready_for_research"] is False  # 示例仍缺必需事实


def test_gaps_history_pending_legacy_schema_readonly_and_cli_exit_codes(tmp_path):
    # 旧版已审新版待审：research gaps 不回退且不泄漏待审正文
    repo, task = _seed(tmp_path)
    try:
        url = "https://fgk.chinatax.gov.cn/zcfgk/c100012/c5194795/content.html"
        _add_doc(
            repo,
            task,
            tmp_path,
            url=url,
            title="旧已审",
            document_number="国家税务总局公告2018年第23号",
            body_text="第十条 旧已审正文。",
            record_id="v1",
        )
        _add_doc(
            repo,
            task,
            tmp_path,
            url=url,
            title="新待审",
            document_number="国家税务总局公告2018年第23号",
            body_text="第十条 待审绝密正文_NEVER_LEAK_42",
            quality_state="collected",
            record_id="v2",
        )
        Knowledge(repo).reindex()
    finally:
        repo.close()

    p_res = invoke(tmp_path, "research", "gaps", "--file", str(EXAMPLE_GAPS))
    g5 = next(i for i in p_res.data["items"] if i["requirement_id"] == "G5-01")
    assert g5["acquired"] is True and g5["reviewed"] is False and g5["citable"] is False
    assert g5["matched_records"][0]["has_historical_validated_with_newer_pending"] is True
    assert "待审绝密正文_NEVER_LEAK_42" not in p_res.model_dump_json()

    # 降级为 schema v0 且删除 v5/v6 表，在写锁下只读查询，验证零迁移零写入
    legacy = tmp_path / "legacy"
    repo, task = _seed(legacy)
    try:
        _add_doc(
            repo,
            task,
            legacy,
            url="https://fgk.chinatax.gov.cn/zcfgk/c100012/c5194795/content.html",
            title="旧库办法",
            document_number="国家税务总局公告2018年第23号",
            body_text="第十条 旧库正文。",
        )
        for tbl in (
            "policy_records",
            "kw_impacts",
            "kw_publications",
            "kw_reviews",
            "kw_dependencies",
            "kw_versions",
            "kw_objects",
            "kw_submissions",
            "kw_attempts",
            "kw_jobs",
            "kw_segments",
            "kw_search",
            "kw_fts",
            "kw_domain_topics",
            "kw_domains",
            "kw_topics",
            "kw_observations",
            "kw_meta",
        ):
            repo.db.execute(f"DROP TABLE IF EXISTS {tbl}")
        repo.db.execute("PRAGMA user_version=0")
        repo.db.commit()
    finally:
        repo.close()

    before = (legacy / "database.sqlite3").read_bytes()
    with data_lock(legacy):
        assert (
            invoke(legacy, "search", "--query", "旧库正文", "--history").data["diagnostics"]["code"]
            == "matched"
        )
        g_leg = invoke(legacy, "research", "gaps", "--file", str(EXAMPLE_GAPS))
        cl_leg = {c["clause"]: c for c in g_leg.data["items"][0]["clauses"]}
        assert cl_leg["正文第十条"]["citable"] is True
        assert cl_leg["附件目录第66项"]["clause_status"] == "attachment_missing"
    assert (legacy / "database.sqlite3").read_bytes() == before
    with closing(Repository(legacy, readonly=True)) as check_repo:
        assert check_repo.db.execute("PRAGMA user_version").fetchone()[0] == 0

    # 子进程实测 CLI 退出码 0 / 2
    absent = tmp_path / "cli-absent"
    # 最小系统白名单：保留 Windows Winsock/路径/用户目录所需系统变量并固定 UTF-8，
    # 不带入其他 FTR_*、凭据或 Python 污染变量。
    env = {
        key: value
        for key in (
            "SYSTEMROOT",
            "WINDIR",
            "SYSTEMDRIVE",
            "COMSPEC",
            "PATH",
            "PATHEXT",
            "TEMP",
            "TMP",
            "TMPDIR",
            "USERPROFILE",
            "HOMEDRIVE",
            "HOMEPATH",
            "HOME",
        )
        if (value := os.environ.get(key))
    }
    env.update(
        {
            "PYTHONUTF8": "1",
            "FTR_UPDATE_CHECK__ENABLED": "false",
            "FTR_NETWORK__PROXY_MODE": "direct",
        }
    )
    ok = subprocess.run(
        [
            sys.executable,
            "-m",
            "ftr.cli",
            "--data-dir",
            str(absent),
            "research",
            "gaps",
            "--file",
            str(EXAMPLE_GAPS),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=False,
    )
    assert (
        ok.returncode == 0
        and json.loads(ok.stdout)["status"] == "COMPLETED"
        and not absent.exists()
    )

    bad_path = _write_json(
        tmp_path / "bad-cli.json", {"question": "x", "unknown": 1, "requirements": []}
    )
    bad = subprocess.run(
        [
            sys.executable,
            "-m",
            "ftr.cli",
            "--data-dir",
            str(absent),
            "research",
            "gaps",
            "--file",
            bad_path,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=False,
    )
    assert bad.returncode == 2 and json.loads(bad.stdout)["errors"][0]["code"] == "INPUT_ERROR"
    assert not absent.exists()


def test_research_gaps_article_10_and_catalog_item_66_independent_and_attachment_gate(tmp_path):
    """核查正文第十条与附件目录第66项独立判断，且附件受限时严格复用 Knowledge.source_state 不扩大门禁。"""
    example = EXAMPLE_GAPS

    # 场景 1：2018年第23号正文含第十条，但附件目录是未解析 .xls -> Knowledge.source_state == blocked，两者均不可引用
    dir_blocked = tmp_path / "case-attachment-blocked"
    repo, task = _seed(dir_blocked)
    try:
        doc = _add_doc(
            repo,
            task,
            dir_blocked,
            url="https://fgk.chinatax.gov.cn/zcfgk/c100012/c5194795/content.html",
            title="虚构办理办法",
            document_number="国家税务总局公告2018年第23号",
            body_text="第十条 虚构正文第十条，详见附件目录第66项。",
            quality_state="validated",
            attachments=[
                (
                    "https://fgk.chinatax.gov.cn/zcfgk/c100012/c5194795/files/catalog.xls",
                    "企业所得税优惠事项办理目录.xls",
                    "primary",
                    "saved",
                    "unsupported",
                    None,
                )
            ],
        )
        k = Knowledge(repo)
        k.reindex()
        assert k.source_state(doc.record_id) == "blocked"
    finally:
        repo.close()

    res_blocked = invoke(dir_blocked, "research", "gaps", "--file", str(example))
    g5_blocked = next(i for i in res_blocked.data["items"] if i["requirement_id"] == "G5-01")
    clauses_blocked = {c["clause"]: c for c in g5_blocked["clauses"]}
    assert g5_blocked["acquired"] is True
    assert g5_blocked["reviewed"] is True
    assert g5_blocked["source_state"] == "blocked"
    assert g5_blocked["citable"] is False
    # 附件目录第66项：不可读且阻断
    assert clauses_blocked["附件目录第66项"]["readable"] is False
    assert clauses_blocked["附件目录第66项"]["citable"] is False
    assert clauses_blocked["附件目录第66项"]["clause_status"] == "attachment_unreadable"
    # 正文第十条：正文可读已定位，但复用 Knowledge.source_state 保持阻断，绝不扩大门禁
    assert clauses_blocked["正文第十条"]["readable"] is True
    assert clauses_blocked["正文第十条"]["citable"] is False
    assert clauses_blocked["正文第十条"]["clause_status"] == "located"
    assert any(
        "source_state" in reason or "附件" in reason
        for reason in clauses_blocked["正文第十条"]["citable_reasons"]
    )

    # 场景 2：附件全可读（source_state=checked），正文有第十条且正文提到了“第66项”，
    # 但附件目录仅含第65项与第166项（无第66项） -> 第十条可引用，第66项因条款未知保持阻断，整项保持阻断
    dir_partial = tmp_path / "case-clause-missing"
    repo, task = _seed(dir_partial)
    try:
        _add_doc(
            repo,
            task,
            dir_partial,
            url="https://fgk.chinatax.gov.cn/zcfgk/c100012/c5194795/content.html",
            title="虚构办理办法",
            document_number="国家税务总局公告2018年第23号",
            body_text="第十条 虚构正文第十条，另参见附件目录第66项。",
            quality_state="validated",
            attachments=[
                (
                    "https://fgk.chinatax.gov.cn/zcfgk/c100012/c5194795/files/catalog.txt",
                    "企业所得税优惠事项办理目录.txt",
                    "primary",
                    "saved",
                    "text",
                    "65. 虚构第65项\n166. 虚构第166项\n660. 虚构第660项",
                )
            ],
        )
        Knowledge(repo).reindex()
    finally:
        repo.close()

    res_partial = invoke(dir_partial, "research", "gaps", "--file", str(example))
    g5_partial = next(i for i in res_partial.data["items"] if i["requirement_id"] == "G5-01")
    clauses_partial = {c["clause"]: c for c in g5_partial["clauses"]}
    assert g5_partial["source_state"] == "checked"
    assert clauses_partial["正文第十条"]["citable"] is True
    assert clauses_partial["正文第十条"]["clause_status"] == "located"
    assert clauses_partial["附件目录第66项"]["citable"] is False
    assert clauses_partial["附件目录第66项"]["clause_status"] == "clause_not_found"
    assert g5_partial["citable"] is False

    # 场景 3：正文含“第10条”且附件目录含“66. ...”，两项均独立核查通过，但后续变化仍需另核、缺事实仍追问
    dir_ok = tmp_path / "case-both-located"
    repo, task = _seed(dir_ok)
    try:
        _add_doc(
            repo,
            task,
            dir_ok,
            url="https://fgk.chinatax.gov.cn/zcfgk/c100012/c5194795/content.html",
            title="虚构办理办法",
            document_number="国家税务总局公告2018年第23号",
            body_text="第10条 虚构正文第十条留存要求。",
            quality_state="validated",
            attachments=[
                (
                    "https://fgk.chinatax.gov.cn/zcfgk/c100012/c5194795/files/catalog.txt",
                    "企业所得税优惠事项办理目录.txt",
                    "primary",
                    "saved",
                    "text",
                    "65. 虚构前一项\n66. 虚构第66项目录条目说明",
                )
            ],
        )
        Knowledge(repo).reindex()
    finally:
        repo.close()

    res_ok = invoke(dir_ok, "research", "gaps", "--file", str(example))
    g5_ok = next(i for i in res_ok.data["items"] if i["requirement_id"] == "G5-01")
    clauses_ok = {c["clause"]: c for c in g5_ok["clauses"]}
    assert g5_ok["citable"] is True
    assert clauses_ok["正文第十条"]["citable"] is True
    assert clauses_ok["附件目录第66项"]["citable"] is True
    assert clauses_ok["附件目录第66项"]["matched_part"] == "attachment"
    assert g5_ok["subsequent_change_check"]["required"] is True
    assert len(g5_ok["missing_facts"]) >= 1
    assert res_ok.data["summary"]["ready_for_research"] is False


def test_clause_boundary_prevents_false_positive_matches(tmp_path):
    """正文仅有第二十条/第十一条时不能命中第十条；已知事实为空白字符串时仍须追问。"""
    repo, task = _seed(tmp_path)
    try:
        _add_doc(
            repo,
            task,
            tmp_path,
            url="https://fgk.chinatax.gov.cn/zcfgk/c100012/c5194795/content.html",
            title="虚构办理办法",
            document_number="国家税务总局公告2018年第23号",
            body_text="第十一条 虚构第十一条。\n第二十条 虚构第二十条。",
            quality_state="validated",
        )
        Knowledge(repo).reindex()
    finally:
        repo.close()

    req_file = tmp_path / "req.json"
    req_file.write_text(
        json.dumps(
            {
                "question": "核查第十条",
                "required_facts": ["所属期"],
                "known_facts": {"所属期": "   "},
                "requirements": [
                    {
                        "requirement_id": "R1",
                        "document_number": "国家税务总局公告2018年第23号",
                        "clauses": [{"clause": "正文第十条", "target_part": "body"}],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    res = invoke(tmp_path, "research", "gaps", "--file", str(req_file))
    item = res.data["items"][0]
    assert item["clauses"][0]["clause_status"] == "clause_not_found"
    assert item["citable"] is False
    assert "所属期" in res.data["missing_facts"]


def test_research_gaps_top_level_official_urls_missing_urls_and_all_ready(tmp_path):
    """验证顶层 official_urls 按文号关联、缺 URL 提示以及全满足时的就绪与后续核查提示。"""
    repo, task = _seed(tmp_path)
    try:
        _add_doc(
            repo,
            task,
            tmp_path,
            url="https://fgk.chinatax.gov.cn/zcfgk/c100012/c5241820/content.html",
            title="虚构预缴公告",
            document_number="国家税务总局公告2025年第17号",
            body_text="第一条 预缴规则。\n第八条 施行时间。",
            quality_state="validated",
            attachments=[
                (
                    "https://fgk.chinatax.gov.cn/zcfgk/c100012/c5241820/files/note.txt",
                    "填报说明.txt",
                    "primary",
                    "saved",
                    "text",
                    "填报说明正文。",
                )
            ],
        )
        Knowledge(repo).reindex()
    finally:
        repo.close()

    # 顶层传 official_urls（2018-23号未取得应进入预览；2025-17号已满足不重复入预览；另加无URL的2023-12号）
    req_file = tmp_path / "top-urls.json"
    req_file.write_text(
        json.dumps(
            {
                "question": "核查三份文件覆盖情况",
                "required_facts": ["税款所属期"],
                "known_facts": {"税款所属期": "2026年度"},
                "official_urls": [
                    {
                        "source_id": "chinatax",
                        "url": "https://fgk.chinatax.gov.cn/zcfgk/c100012/c5194795/content.html",
                        "title": "办法",
                        "document_number": "国家税务总局公告2018年第23号",
                        "topic_id": "cit-filing",
                        "reason": "补采23号",
                    },
                    {
                        "source_id": "chinatax",
                        "url": "https://fgk.chinatax.gov.cn/zcfgk/c100012/c5241820/content.html",
                        "title": "预缴",
                        "document_number": "国家税务总局公告2025年第17号",
                        "topic_id": "cit-filing",
                        "reason": "已存在不应入候选",
                    },
                ],
                "requirements": [
                    {
                        "requirement_id": "R-23",
                        "document_number": "国家税务总局公告2018年第23号",
                        "clauses": [{"clause": "正文第十条", "target_part": "body"}],
                    },
                    {
                        "requirement_id": "R-17",
                        "document_number": "国家税务总局公告2025年第17号",
                        "clauses": [{"clause": "正文第一条", "target_part": "body"}],
                    },
                    {
                        "requirement_id": "R-12",
                        "document_number": "财政部 税务总局公告2023年第12号",
                        "clauses": [{"clause": "第一条", "target_part": "body"}],
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    res = invoke(tmp_path, "research", "gaps", "--file", str(req_file))
    preview = res.data["collection_preview"]
    assert [u["document_number"] for u in preview["official_urls"]] == [
        "国家税务总局公告2018年第23号"
    ]
    assert preview["request_preview_fields"]["mode"] == "targeted"
    assert [m["requirement_id"] for m in preview["missing_url_requirements"]] == ["R-12"]
    assert res.data["missing_facts"] == []
    assert res.data["summary"]["ready_for_research"] is False

    # 只查已满足的 R-17 且事实完整：ready_for_research=True，但仍要求另核后续变化且声明不作税务结论
    ready_file = tmp_path / "ready.json"
    ready_file.write_text(
        json.dumps(
            {
                "question": "核查17号文",
                "required_facts": ["税款所属期"],
                "known_facts": {"税款所属期": "2026年度"},
                "requirements": [
                    {
                        "requirement_id": "R-17",
                        "document_number": "国家税务总局公告2025年第17号",
                        "clauses": [
                            {"clause": "第一条", "target_part": "body"},
                            {"clause": "第八条", "target_part": "body"},
                            {"clause": "所涉附件", "target_part": "attachment"},
                        ],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    ready_res = invoke(tmp_path, "research", "gaps", "--file", str(ready_file))
    assert ready_res.data["summary"]["ready_for_research"] is True
    assert ready_res.data["collection_preview"]["ready"] is False
    assert ready_res.data["collection_preview"]["official_urls"] == []
    assert ready_res.data["items"][0]["subsequent_change_check"]["required"] is True
    assert "不构成税务" in ready_res.data["no_tax_conclusion_notice"]
