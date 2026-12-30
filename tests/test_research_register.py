"""P2 research report registration, change watch, and append-only dispositions."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import threading
import types
from contextlib import closing
from datetime import date

import pytest

from ftr.backup import create_backup, restore_backup, verify_backup
from ftr.cli import parser, run
from ftr.evidence import EvidenceStore
from ftr.knowledge.models import Anchor
from ftr.knowledge.service import Knowledge
from ftr.models import Attachment, DocumentRecord, DocumentType, TaskRequest, digest, new_id
from ftr.repository import Repository
from ftr.research import ResearchDraft
from ftr.research_register import RegisterError, _relation_warnings, register_research
from ftr.runtime import data_lock


def _make_doc(
    repo: Repository,
    task_id: str,
    *,
    url: str,
    title: str,
    body_text: str,
    published_date: date = date(2023, 3, 26),
    document_number: str | None = None,
    attachment_text: str | None = None,
    quality_state: str = "validated",
) -> DocumentRecord:
    store = EvidenceStore(repo.path.parent)
    ev = store.save(body_text.encode("utf-8"), url, url, "text/html")
    repo.save_evidence(ev)
    attachments: list[Attachment] = []
    if attachment_text is not None:
        att_url = url + "/attachment.txt"
        att_ev = store.save(attachment_text.encode("utf-8"), att_url, att_url, "text/plain")
        repo.save_evidence(att_ev)
        attachments.append(
            Attachment(
                url=att_url,
                label="虚构附件说明",
                evidence_id=att_ev.evidence_id,
                download_state="saved",
                extraction_state="text",
                text=attachment_text,
            )
        )
    record = DocumentRecord(
        source_id="mof",
        source_url=url,
        canonical_url=url,
        title=title,
        listing_title=title,
        listing_date_kind="published_date",
        published_date=published_date,
        issued_date=published_date,
        content_stage="formal",
        document_type=DocumentType.POLICY_FILE,
        document_number=document_number,
        body_text=body_text,
        body_sha256=digest(body_text.encode("utf-8")),
        evidence_id=ev.evidence_id,
        quality_state=quality_state,
        attachments=attachments,
    )
    repo.add_document(task_id, record)
    return record


def _anchor_for(repo: Repository, record_id: str, quote: str) -> dict:
    cols = (
        "segment_id",
        "record_id",
        "evidence_id",
        "source_part",
        "text_version_digest",
        "page_number",
    )
    for (raw,) in repo.db.execute(
        "SELECT data_json FROM kw_segments WHERE record_id=?", (record_id,)
    ).fetchall():
        seg = json.loads(raw)
        if seg["source_part"] == "body" and quote in seg["text"]:
            start = seg["text"].index(quote)
            return {
                **{k: seg[k] for k in cols},
                "quote": quote,
                "start_offset": start,
                "end_offset": start + len(quote),
            }
    raise AssertionError(f"找不到锚点片段: {record_id}")


def _build_checked_draft(
    repo: Repository,
    main_doc: DocumentRecord,
    temporal_doc: DocumentRecord,
    precheck_doc: DocumentRecord,
) -> dict:
    mq = "对小型微利企业减按25%计算应纳税所得额，按20%的税率缴纳企业所得税。"
    tq = "上述小型微利企业所得税优惠政策延续执行至2027年12月31日。"
    pq = "纳税人应按规定留存备查资料以备核查。"
    ma = _anchor_for(repo, main_doc.record_id, mq)
    ta = _anchor_for(repo, temporal_doc.record_id, tq)
    pa = _anchor_for(repo, precheck_doc.record_id, pq)
    stmt = "2026年度小型微利企业减按25%计算应纳税所得额、按20%的税率缴纳企业所得税，并须按规定留存备查资料。"
    draft = {
        "question": "虚构小型微利企业所得税优惠适用判断",
        "as_of": "2026-11-15",
        "context": {
            "tax_period": "2026年度",
            "filing_date": "2027-05-15",
            "region": "全国",
            "subject_facts": {"企业名称": "绝密测试主体A", "年应纳税所得额": "绝密数值198万元"},
            "required_authorities": [main_doc.title],
            "missing_inputs": [],
        },
        "limitations": [],
        "claims": [
            {
                "text": stmt,
                "kind": "source_rule",
                "conditions": ["符合小型微利企业条件"],
                "exceptions": ["未按规定留存备查资料除外"],
                "citations": [
                    {
                        "record_id": main_doc.record_id,
                        "evidence_id": main_doc.evidence_id,
                        "quote": mq,
                        "anchor": ma,
                    },
                    {
                        "role": "supplement",
                        "record_id": precheck_doc.record_id,
                        "evidence_id": precheck_doc.evidence_id,
                        "quote": pq,
                        "anchor": pa,
                    },
                ],
                "temporal_basis": [
                    {"kind": "effective_to", "value": "2027-12-31", "citations": [ta]}
                ],
                "checks": [],
            }
        ],
    }
    draft["precheck_input_digest"] = ResearchDraft.model_validate(draft).support_digest()
    draft["claims"][0]["checks"] = [
        {
            "statement": stmt,
            "dimension": "support",
            "status": "supported",
            "reason": "主引支持25%与20%口径",
            "citations": [ma],
        },
        {
            "statement": stmt,
            "dimension": "conditions",
            "status": "supported",
            "reason": "细则支持留存备查要求",
            "citations": [pa],
        },
        {
            "statement": stmt,
            "dimension": "temporal",
            "status": "supported",
            "reason": "延续公告覆盖2026年度",
            "citations": [ta],
        },
        {
            "statement": stmt,
            "dimension": "authority",
            "status": "supported",
            "reason": "指定法源已匹配",
            "citations": [ma],
        },
    ]
    return draft


@pytest.fixture
def research_store(tmp_path):
    root = tmp_path / "store"
    with closing(Repository(root)) as repo:
        tid = repo.create_task(
            TaskRequest(source_ids=["mof"], date_from=date(2026, 1, 1), date_to=date(2026, 12, 31))
        )
        main_doc = _make_doc(
            repo,
            tid,
            url="https://www.mof.gov.cn/p2/main.html",
            title="虚构财政部小微优惠公告",
            document_number="财税〔2023〕10号",
            published_date=date(2023, 3, 26),
            body_text="虚构正文：对小型微利企业减按25%计算应纳税所得额，按20%的税率缴纳企业所得税。",
            attachment_text="虚构主政策附件：补充口径说明。",
        )
        temporal_doc = _make_doc(
            repo,
            tid,
            url="https://www.mof.gov.cn/p2/temporal.html",
            title="虚构小微优惠延续公告",
            document_number="财政部 税务总局公告2023年第12号",
            published_date=date(2023, 8, 2),
            body_text="虚构延续公告：上述小型微利企业所得税优惠政策延续执行至2027年12月31日。",
        )
        precheck_doc = _make_doc(
            repo,
            tid,
            url="https://www.mof.gov.cn/p2/precheck.html",
            title="虚构征管留存备查细则",
            document_number="税总发〔2023〕5号",
            published_date=date(2023, 4, 10),
            body_text="虚构征管细则：纳税人应按规定留存备查资料以备核查。",
        )
        supp_doc = _make_doc(
            repo,
            tid,
            url="https://www.mof.gov.cn/p2/supplement.html",
            title="虚构官方补证解读",
            document_number="税总函〔2026〕88号",
            published_date=date(2026, 10, 10),
            body_text="虚构官方解读：原小微企业优惠适用条件与计算口径保持不变。",
        )
        kb = Knowledge(repo)
        kb.seed()
        kb.reindex()
        draft = _build_checked_draft(repo, main_doc, temporal_doc, precheck_doc)
    return {
        "root": root,
        "task_id": tid,
        "main_doc": main_doc,
        "temporal_doc": temporal_doc,
        "precheck_doc": precheck_doc,
        "supplement_doc": supp_doc,
        "draft": draft,
    }


def _cli(root, argv: list[str]):
    return run(parser().parse_args(["--data-dir", str(root), *argv]))


def _wjson(path, data: dict):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return str(path)


def _reg(draft: dict, **overrides) -> dict:
    return {
        "owner": "张审定",
        "rationale": "已复核三份正式原文，确认采纳。",
        "matter_id": "MATTER-SECRET-01",
        "draft": draft,
        "confirmed": True,
        **overrides,
    }


def _disp(reg_id: str, key: str, rev: int, fp: str, action: str = "no_impact", **extra) -> dict:
    return {
        "registration_id": reg_id,
        "idempotency_key": key,
        "expected_revision": rev,
        "change_fingerprint": fp,
        "action": action,
        "owner": "王复核",
        "reason": "核对后处置说明，含绝密客户B。",
        "confirmed": True,
        **extra,
    }


def _add_ver(root, tid: str, doc: DocumentRecord, suffix: str) -> DocumentRecord:
    with closing(Repository(root)) as repo:
        body = doc.body_text + suffix
        upd = doc.model_copy(
            deep=True,
            update={"record_id": new_id(), "body_text": body, "body_sha256": digest(body.encode())},
        )
        repo.add_document(tid, upd)
        return upd


def test_register_guards_snapshots_duplicates_and_audit_redaction(research_store, tmp_path):
    root, draft = research_store["root"], research_store["draft"]
    before = (root / "database.sqlite3").read_bytes()
    assert (
        _cli(root, ["research", "submit", "--file", _wjson(tmp_path / "d.json", draft)]).data[
            "report_state"
        ]
        == "ai_checked"
    )
    assert (root / "database.sqlite3").read_bytes() == before
    assert _cli(root, ["research", "watch"]).data["total"] == 0

    for bad in (None, False, "true", 1):
        p = _reg(draft)
        p.pop("confirmed") if bad is None else p.__setitem__("confirmed", bad)
        with pytest.raises((ValueError, RegisterError)):
            _cli(root, ["research", "register", "--file", _wjson(tmp_path / f"c-{bad}.json", p)])
    untouched = tmp_path / "untouched"
    with pytest.raises(ValueError):
        _cli(
            untouched,
            [
                "research",
                "register",
                "--file",
                _wjson(tmp_path / "bad.json", _reg(draft, confirmed=False)),
            ],
        )
    assert not untouched.exists()

    nr1 = json.loads(json.dumps(draft))
    nr1["claims"][0]["checks"], nr1["precheck_input_digest"] = [], None
    with pytest.raises(RegisterError) as e1:
        _cli(root, ["research", "register", "--file", _wjson(tmp_path / "nr1.json", _reg(nr1))])
    assert e1.value.code == "DRAFT_NEEDS_REVIEW"

    nr2 = json.loads(json.dumps(draft))
    nr2["limitations"] = ["尚缺汇算清缴资料"]
    nr2["precheck_input_digest"] = ResearchDraft.model_validate(nr2).support_digest()
    with pytest.raises(RegisterError) as e2:
        _cli(root, ["research", "register", "--file", _wjson(tmp_path / "nr2.json", _reg(nr2))])
    assert e2.value.code == "DRAFT_NEEDS_REVIEW"

    rf = _wjson(tmp_path / "r1.json", _reg(draft, registration_id="REG-1"))
    assert _cli(root, ["research", "register", "--file", rf]).status == "REGISTERED"
    with pytest.raises(RegisterError) as d1:
        _cli(root, ["research", "register", "--file", rf])
    assert d1.value.code == "DUPLICATE_REGISTRATION"
    with pytest.raises(RegisterError) as d2:
        _cli(
            root,
            [
                "research",
                "register",
                "--file",
                _wjson(
                    tmp_path / "d2.json", _reg(draft, registration_id="REG-2", rationale="覆盖")
                ),
            ],
        )
    assert d2.value.code == "DUPLICATE_REGISTRATION"

    idem_f = _wjson(
        tmp_path / "idem.json", _reg(draft, matter_id="MATTER-2", idempotency_key="rk2")
    )
    r2 = _cli(root, ["research", "register", "--file", idem_f]).data
    assert _cli(root, ["research", "register", "--file", idem_f]).data["replayed"] is True
    assert (
        _cli(root, ["research", "register", "--file", idem_f]).data["registration_id"]
        == r2["registration_id"]
    )
    with pytest.raises(RegisterError) as ic:
        _cli(
            root,
            [
                "research",
                "register",
                "--file",
                _wjson(
                    tmp_path / "ic.json",
                    _reg(draft, matter_id="MATTER-2", idempotency_key="rk2", rationale="篡改"),
                ),
            ],
        )
    assert ic.value.code == "IDEMPOTENCY_CONFLICT"

    shown = _cli(root, ["research", "show", "--id", "REG-1"]).data
    assert (
        shown["owner"] == "张审定"
        and shown["matter_id"] == "MATTER-SECRET-01"
        and shown["tax_period"] == "2026年度"
    )
    assert shown["draft"]["context"]["subject_facts"]["企业名称"] == "绝密测试主体A"
    assert "# 虚构小型微利企业所得税优惠适用判断" in shown["report_markdown"]
    assert {a["role"] for a in shown["anchors"]} == {"claim_citation", "temporal_basis", "precheck"}

    with closing(Repository(root)) as repo:
        blob = "\n".join(
            r[0]
            for r in repo.db.execute(
                "SELECT details_json FROM audit WHERE event='research_registered'"
            )
        )
        for secret in (
            "绝密测试主体A",
            "绝密数值198万元",
            "虚构小型微利企业所得税优惠适用判断",
            "已复核三份正式原文",
            "MATTER-SECRET-01",
            "张审定",
        ):
            assert secret not in blob
        with pytest.raises(sqlite3.IntegrityError):
            repo.db.execute("UPDATE research_registrations SET matter_key='篡改'")
        with pytest.raises(sqlite3.IntegrityError):
            repo.db.execute("DELETE FROM research_registrations WHERE id='REG-1'")
        doc = repo.get_document(research_store["main_doc"].record_id)
        doc.quality_state = "quarantined"
        repo.db.execute(
            "UPDATE documents SET record_json=?, quality_state='quarantined' WHERE id=?",
            (doc.model_dump_json(), doc.record_id),
        )
        repo.db.commit()
    with pytest.raises(ValueError):
        _cli(
            root,
            [
                "research",
                "register",
                "--file",
                _wjson(tmp_path / "q.json", _reg(draft, matter_id="M3")),
            ],
        )


def test_watch_monitors_all_roles_and_relations_without_swallowing_errors(
    research_store, tmp_path, monkeypatch
):
    root = research_store["root"]
    _cli(
        root,
        [
            "research",
            "register",
            "--file",
            _wjson(tmp_path / "r.json", _reg(research_store["draft"], registration_id="REG-W")),
        ],
    )

    def fake_rel(repo, anchor: Anchor, *, context=None) -> list[str]:
        assert isinstance(anchor, Anchor)
        return (
            ["跨站待核关系：疑似省局口径差异待核"]
            if anchor.record_id == research_store["precheck_doc"].record_id
            else []
        )

    monkeypatch.setattr("ftr.research_register._relation_warnings", fake_rel)
    before = (root / "database.sqlite3").read_bytes()
    w = _cli(root, ["research", "watch"]).data
    assert (root / "database.sqlite3").read_bytes() == before and w["needs_review_count"] == 1
    assert any(
        f["kind"] == "relation_warning" and f["dependency_role"] == "precheck"
        for f in w["items"][0]["findings"]
    )

    monkeypatch.setattr(
        "ftr.research_register._relation_warnings",
        lambda r, a, *, context=None: (_ for _ in ()).throw(RuntimeError("关系库异常")),
    )
    with pytest.raises(RuntimeError, match="关系库异常"):
        _cli(root, ["research", "watch"])

    monkeypatch.undo()
    fake_mod = types.ModuleType("ftr.knowledge.relations")
    seen: list[Anchor] = []
    fake_mod.relation_warnings = lambda r, a, *, context=None: (
        (seen.append(a), ["跨站待核：税务总局新解读"])[1]
        if a.record_id == research_store["main_doc"].record_id
        else []
    )  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ftr.knowledge.relations", fake_mod)
    assert (
        _cli(root, ["research", "watch", "--id", "REG-W"]).data["needs_review_count"] == 1 and seen
    )
    fake_mod.relation_warnings = lambda r, a, *, context=None: "invalid"  # type: ignore[attr-defined]
    with closing(Repository(root, readonly=True)) as repo, pytest.raises(TypeError):
        _relation_warnings(repo, seen[0])
    monkeypatch.delitem(sys.modules, "ftr.knowledge.relations")

    new_t = _add_ver(
        root, research_store["task_id"], research_store["temporal_doc"], "（延长至2028年）"
    )
    with closing(Repository(root)) as repo:
        pdoc = repo.get_document(research_store["precheck_doc"].record_id)
        pdoc.limitations = ["主附件内容尚未解析"]
        repo.db.execute(
            "UPDATE documents SET record_json=? WHERE id=?",
            (pdoc.model_dump_json(), pdoc.record_id),
        )
        ev = repo.get_evidence(research_store["main_doc"].evidence_id)
        repo.db.commit()
    (root / "evidence" / ev.relative_path).unlink()

    fs = _cli(root, ["research", "watch", "--only-needs-review"]).data["items"][0]["findings"]
    assert any(
        f["kind"] == "new_version"
        and f["dependency_role"] == "temporal_basis"
        and f["latest_record_id"] == new_t.record_id
        and f["claim_index"] == 1
        and f["source_part"] == "body"
        and f["start_offset"] < f["end_offset"]
        and f["document_number"] == new_t.document_number
        and "body_text" in f["changed_fields"]
        for f in fs
    )
    assert any(f["kind"] == "source_restricted" and f["dependency_role"] == "precheck" for f in fs)
    assert any(
        f["kind"] == "evidence_missing" and f["dependency_role"] == "claim_citation" for f in fs
    )


def test_dispositions_fingerprint_damage_guard_later_change_and_revised_flow(
    research_store, tmp_path, monkeypatch
):
    root, tid = research_store["root"], research_store["task_id"]
    monkeypatch.setattr(
        "ftr.research_register._relation_warnings", lambda r, a, *, context=None: []
    )
    _cli(
        root,
        [
            "research",
            "register",
            "--file",
            _wjson(tmp_path / "r1.json", _reg(research_store["draft"], registration_id="REG-D1")),
        ],
    )

    with pytest.raises(RegisterError) as e0:
        _cli(
            root,
            [
                "research",
                "dispose",
                "--file",
                _wjson(tmp_path / "d0.json", _disp("REG-D1", "k0", 0, "0" * 64)),
            ],
        )
    assert e0.value.code == "NO_PENDING_CHANGE"

    _add_ver(root, tid, research_store["temporal_doc"], "（v2标点调整）")
    fp1 = _cli(root, ["research", "watch", "--id", "REG-D1"]).data["items"][0]["change_fingerprint"]
    d1_f = _wjson(tmp_path / "d1.json", _disp("REG-D1", "k1", 0, fp1))
    assert _cli(root, ["research", "dispose", "--file", d1_f]).data["seq"] == 1
    assert _cli(root, ["research", "dispose", "--file", d1_f]).data["replayed"] is True
    with pytest.raises(RegisterError) as ic:
        _cli(
            root,
            [
                "research",
                "dispose",
                "--file",
                _wjson(tmp_path / "d1t.json", _disp("REG-D1", "k1", 0, fp1, reason="篡改")),
            ],
        )
    assert ic.value.code == "IDEMPOTENCY_CONFLICT"
    with pytest.raises(RegisterError) as rc:
        _cli(
            root,
            [
                "research",
                "dispose",
                "--file",
                _wjson(tmp_path / "d1c.json", _disp("REG-D1", "k1b", 0, fp1)),
            ],
        )
    assert rc.value.code == "REVISION_CONFLICT"
    assert (
        _cli(root, ["research", "watch", "--id", "REG-D1"]).data["items"][0]["status"]
        == "handled_no_impact"
    )

    _add_ver(root, tid, research_store["temporal_doc"], "（v3实质调整）")
    fp2 = _cli(root, ["research", "watch", "--id", "REG-D1"]).data["items"][0]["change_fingerprint"]
    assert fp2 != fp1
    with pytest.raises(RegisterError) as bf:
        _cli(
            root,
            [
                "research",
                "dispose",
                "--file",
                _wjson(tmp_path / "bf.json", _disp("REG-D1", "k2b", 1, fp1)),
            ],
        )
    assert bf.value.code == "FINGERPRINT_MISMATCH"
    _cli(
        root,
        [
            "research",
            "dispose",
            "--file",
            _wjson(
                tmp_path / "d2.json",
                _disp(
                    "REG-D1",
                    "k2",
                    1,
                    fp2,
                    "supplement",
                    supplement_record_ids=[research_store["supplement_doc"].record_id],
                ),
            ),
        ],
    )
    assert (
        _cli(root, ["research", "watch", "--id", "REG-D1"]).data["items"][0]["needs_review"]
        is False
    )
    _add_ver(root, tid, research_store["supplement_doc"], "（解读作废）")
    ws = _cli(root, ["research", "watch", "--id", "REG-D1"]).data["items"][0]
    assert ws["needs_review"] and any(f["dependency_role"] == "supplement" for f in ws["findings"])

    with closing(Repository(root, readonly=True)) as repo:
        ev = repo.get_evidence(research_store["main_doc"].evidence_id)
    (root / "evidence" / ev.relative_path).write_bytes(b"corrupted")
    fp3 = _cli(root, ["research", "watch", "--id", "REG-D1"]).data["items"][0]["change_fingerprint"]
    with pytest.raises(RegisterError) as dm:
        _cli(
            root,
            [
                "research",
                "dispose",
                "--file",
                _wjson(tmp_path / "dmg.json", _disp("REG-D1", "k3b", 2, fp3)),
            ],
        )
    assert dm.value.code == "EVIDENCE_DAMAGED"
    with pytest.raises(RegisterError) as rm:
        _cli(
            root,
            [
                "research",
                "dispose",
                "--file",
                _wjson(
                    tmp_path / "rm.json",
                    _disp(
                        "REG-D1", "k3m", 2, fp3, "revised", replacement_registration_id="REG-NONE"
                    ),
                ),
            ],
        )
    assert rm.value.code == "REPLACEMENT_INVALID"

    with closing(Repository(root)) as repo:
        fm = _make_doc(
            repo,
            tid,
            url="https://www.mof.gov.cn/p2/main-fresh.html",
            title="虚构财政部小微优惠公告",
            document_number="财税〔2026〕99号",
            published_date=date(2026, 11, 1),
            body_text="虚构重发正文：对小型微利企业减按25%计算应纳税所得额，按20%的税率缴纳企业所得税。",
        )
        ft = _make_doc(
            repo,
            tid,
            url="https://www.mof.gov.cn/p2/temporal-fresh.html",
            title="虚构小微优惠延续公告",
            document_number="财政部 税务总局公告2026年第12号",
            published_date=date(2026, 11, 1),
            body_text="虚构重发延续公告：上述小型微利企业所得税优惠政策延续执行至2027年12月31日。",
        )
        Knowledge(repo).reindex()
        new_draft = _build_checked_draft(repo, fm, ft, research_store["precheck_doc"])
    _cli(
        root,
        [
            "research",
            "register",
            "--file",
            _wjson(
                tmp_path / "r2.json",
                _reg(new_draft, registration_id="REG-D2", supersedes_id="REG-D1"),
            ),
        ],
    )
    rev_f = _wjson(
        tmp_path / "d3.json",
        _disp("REG-D1", "k3", 2, fp3, "revised", replacement_registration_id="REG-D2"),
    )
    _cli(root, ["research", "dispose", "--file", rev_f])
    assert (
        _cli(root, ["research", "watch", "--id", "REG-D1"]).data["items"][0]["status"]
        == "superseded"
    )
    assert _cli(root, ["research", "dispose", "--file", rev_f]).data["replayed"] is True
    with pytest.raises(RegisterError) as se:
        _cli(
            root,
            [
                "research",
                "dispose",
                "--file",
                _wjson(tmp_path / "d4.json", _disp("REG-D1", "k4", 3, fp3)),
            ],
        )
    assert se.value.code == "ALREADY_SUPERSEDED"

    detail = _cli(root, ["research", "show", "--id", "REG-D1"]).data
    assert [d["action"] for d in detail["dispositions"]] == ["no_impact", "supplement", "revised"]
    with closing(Repository(root, readonly=True)) as repo:
        audit_text = "\n".join(
            r[0]
            for r in repo.db.execute(
                "SELECT details_json FROM audit WHERE event='research_disposed'"
            )
        )
        assert "绝密客户B" not in audit_text and "王复核" not in audit_text


def test_readonly_compat_concurrency_atomic_rollback_backup_cli_and_no_web(
    research_store, tmp_path, monkeypatch
):
    from ftr.web.app import create_app

    root = research_store["root"]
    monkeypatch.setattr(
        "ftr.research_register._relation_warnings", lambda r, a, *, context=None: []
    )

    legacy = tmp_path / "legacy"
    with closing(Repository(legacy)) as repo:
        repo.db.execute("DROP TABLE research_dispositions")
        repo.db.execute("DROP TABLE research_registrations")
        repo.db.execute("PRAGMA user_version=6")
        repo.db.commit()
    before_legacy = (legacy / "database.sqlite3").read_bytes()
    assert _cli(legacy, ["research", "watch"]).data["total"] == 0
    assert _cli(legacy, ["research", "list"]).data["total"] == 0
    with pytest.raises(KeyError):
        _cli(legacy, ["research", "show", "--id", "NONE"])
    assert (legacy / "database.sqlite3").read_bytes() == before_legacy

    rf = _wjson(tmp_path / "r.json", _reg(research_store["draft"], registration_id="REG-L1"))
    ok = subprocess.run(
        [
            sys.executable,
            "-m",
            "ftr.cli",
            "--data-dir",
            str(root),
            "research",
            "register",
            "--file",
            rf,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert ok.returncode == 0 and json.loads(ok.stdout)["status"] == "REGISTERED"
    dup = subprocess.run(
        [
            sys.executable,
            "-m",
            "ftr.cli",
            "--data-dir",
            str(root),
            "research",
            "register",
            "--file",
            rf,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert (
        dup.returncode == 2
        and json.loads(dup.stdout)["errors"][0]["code"] == "DUPLICATE_REGISTRATION"
    )

    with data_lock(root):
        assert _cli(root, ["research", "watch"]).data["total"] == 1
        with pytest.raises(RuntimeError, match="数据目录正由另一宿主使用"):
            _cli(
                root,
                [
                    "research",
                    "register",
                    "--file",
                    _wjson(tmp_path / "r2.json", _reg(research_store["draft"], matter_id="M2")),
                ],
            )

    with closing(Repository(root)) as repo:
        monkeypatch.setattr(
            repo, "audit", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("审计失败"))
        )
        with pytest.raises(RuntimeError, match="审计失败"):
            register_research(
                repo, _reg(research_store["draft"], registration_id="REG-RB", matter_id="M-RB")
            )
        assert (
            repo.db.execute("SELECT 1 FROM research_registrations WHERE id='REG-RB'").fetchone()
            is None
        )

    _add_ver(root, research_store["task_id"], research_store["temporal_doc"], "（并发v2）")
    fp = _cli(root, ["research", "watch", "--id", "REG-L1"]).data["items"][0]["change_fingerprint"]
    barrier, results = threading.Barrier(2), []

    def worker(i: int):
        f = _wjson(tmp_path / f"c{i}.json", _disp("REG-L1", f"ck-{i}", 0, fp, owner=f"审定{i}"))
        barrier.wait(timeout=5)
        try:
            _cli(root, ["research", "dispose", "--file", f])
            results.append("ok")
        except Exception:  # noqa: BLE001
            results.append("err")

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=10)
    assert sorted(results) == ["err", "ok"]

    bdir, rdir = tmp_path / "backup", tmp_path / "restored"
    create_backup(root, bdir)
    verify_backup(bdir)
    restore_backup(bdir, rdir)
    assert len(_cli(rdir, ["research", "show", "--id", "REG-L1"]).data["dispositions"]) == 1
    assert not any(
        f"research/{n}" in getattr(r, "path", "")
        for r in create_app(root).routes
        for n in ("register", "watch", "dispose")
    )
