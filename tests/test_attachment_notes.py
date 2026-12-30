"""Fictional-fixture tests for local CLI attachment excerpt notes."""

from __future__ import annotations

import io
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import date
from pathlib import Path

import pytest
from pypdf import PdfWriter

from ftr.attachment_notes import SELF_REPORTED, add_note, confirm_note, list_notes
from ftr.backup import create_backup, restore_backup, verify_backup
from ftr.evidence import EvidenceStore
from ftr.knowledge.models import KnowledgeError
from ftr.knowledge.service import Knowledge
from ftr.models import (
    Attachment,
    DecisionRequest,
    DocumentRecord,
    DocumentType,
    SemanticDecision,
    TaskRequest,
    digest,
    new_id,
)
from ftr.repository import Repository
from ftr.research import Citation, Claim, ResearchDraft, assess_and_render, verified_anchor
from ftr.runtime import data_lock


def _pdf(pages: int = 2) -> bytes:
    w = PdfWriter()
    for _ in range(pages):
        w.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


def _cli(root: Path, *argv: str) -> tuple[int, dict]:
    p = subprocess.run(
        [sys.executable, "-m", "ftr.cli", "--data-dir", str(root), *argv],
        capture_output=True,
        text=True,
        check=False,
    )
    return p.returncode, json.loads(p.stdout)


def _jfile(path: Path, payload: object) -> Path:
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def _save_doc(
    repo: Repository,
    root: Path,
    tid: str,
    url: str,
    specs: list[tuple[str, bytes, str, str, str, str | None]],
    *,
    body: str = "虚构政策正文：按附表执行。",
    quality: str = "validated",
    limits: list[str] | None = None,
    base_id: str | None = None,
) -> tuple[DocumentRecord, list]:
    store = EvidenceStore(root)
    bev = store.save(f"<html><body>{body}</body></html>".encode(), url, url, "text/html")
    repo.save_evidence(bev)
    atts, evs = [], []
    for aurl, raw, media, dl, ex, text in specs:
        eid = None
        if dl == "saved":
            ev = store.save(raw, aurl, aurl, media)
            repo.save_evidence(ev)
            eid = ev.evidence_id
            evs.append(ev)
        atts.append(
            Attachment(
                url=aurl,
                label=Path(aurl).name,
                content_role="supplement",
                download_state=dl,  # type: ignore[arg-type]
                extraction_state=ex,  # type: ignore[arg-type]
                evidence_id=eid,
                text=text,
            )
        )
    rec = DocumentRecord(
        source_id="mof",
        source_url=url,
        canonical_url=url,
        listing_title="虚构标题",
        title="虚构正文与附件",
        document_type=DocumentType.POLICY_FILE,
        listing_date_kind="listing",
        body_text=body,
        body_sha256=digest(body.encode()),
        evidence_id=bev.evidence_id,
        quality_state=quality,  # type: ignore[arg-type]
        limitations=limits or [],
        attachments=atts,
    )
    repo.add_document(tid, rec, base_record_id=base_id)
    return rec, evs


def _add(repo: Repository, rec: DocumentRecord, sha: str, **kw: object) -> dict:
    base: dict[str, object] = {
        "record_id": rec.record_id,
        "evidence_sha256": sha,
        "table_coord": "附表1!A1",
        "clause_scope": "第1条",
        "excerpt": "虚构单条原文",
    }
    return add_note(repo, base | kw)


def _confirm(repo: Repository, note: dict, **kw: object) -> dict:
    base: dict[str, object] = {
        "note_id": note["note_id"],
        "excerpt_digest": note["excerpt_digest"],
        "reviewer": "王复核",
        "original_verified": True,
        "reason": "对照原件核验",
    }
    return confirm_note(repo, base | kw)


def _err(code: str | None, fn, *args, **kw) -> None:
    with pytest.raises(KnowledgeError if code else ValueError) as exc:
        fn(*args, **kw)
    if code:
        assert exc.value.code == code


@pytest.fixture
def env(tmp_path: Path):
    """Exercise the same v8 writer that creates the tables on a fresh install."""
    root = tmp_path / "data"
    with closing(Repository(root)) as repo:
        tid = repo.create_task(
            TaskRequest(source_ids=["mof"], date_from=date(2026, 1, 1), date_to=date(2026, 12, 31))
        )
        rec, evs = _save_doc(
            repo,
            root,
            tid,
            "https://www.mof.gov.cn/p1",
            [
                (
                    "https://www.mof.gov.cn/t.doc",
                    b"doc-v1",
                    "application/msword",
                    "saved",
                    "unsupported",
                    None,
                ),
                (
                    "https://www.mof.gov.cn/s.pdf",
                    _pdf(2),
                    "application/pdf",
                    "saved",
                    "scanned",
                    None,
                ),
                (
                    "https://www.mof.gov.cn/ok.txt",
                    "可读".encode(),
                    "text/plain",
                    "saved",
                    "text",
                    "可读",
                ),
                (
                    "https://www.mof.gov.cn/m.xls",
                    b"",
                    "application/vnd.ms-excel",
                    "failed",
                    "pending",
                    None,
                ),
            ],
        )
        Knowledge(repo).seed()
        Knowledge(repo).reindex()
    return {
        "root": root,
        "tmp": tmp_path,
        "tid": tid,
        "rec": rec,
        "doc": evs[0],
        "pdf": evs[1],
        "txt": evs[2],
    }


def test_cli_lifecycle_boundaries_self_reported_and_audit(env):
    root, tmp, rec, doc_ev = env["root"], env["tmp"], env["rec"], env["doc"]
    with closing(Repository(root, readonly=True)) as ro:
        before_doc = dict(
            ro.db.execute("SELECT * FROM documents WHERE id=?", (rec.record_id,)).fetchone()
        )
        before_dec = ro.db.execute("SELECT COUNT(*) FROM decisions").fetchone()[0]

    add_f = _jfile(
        tmp / "add.json",
        {
            "record_id": rec.record_id,
            "evidence_sha256": doc_ev.sha256,
            "table_coord": "附表1!B2:D2",
            "clause_scope": "第2行",
            "excerpt": "虚构摘录UNIQUE_98765：研发限额100万元。",
            "reason": "旧Word阻断研究",
        },
    )
    code, added = _cli(root, "research", "note-add", "--file", str(add_f))
    assert code == 0 and added["data"]["review_status"] == "unconfirmed"
    note = added["data"]

    cfm_f = _jfile(
        tmp / "cfm.json",
        {
            "note_id": note["note_id"],
            "excerpt_digest": note["excerpt_digest"],
            "reviewer": "复核员张某_13800138000",
            "decision": "confirmed",
            "original_verified": True,
            "reason": "已逐字核验原件",
            "expected_review_count": 0,
        },
    )
    code, cfm = _cli(root, "research", "note-confirm", "--file", str(cfm_f))
    assert code == 0 and cfm["data"]["reviewer_attestation"] == SELF_REPORTED

    code, listed = _cli(root, "research", "notes", "--record-id", rec.record_id)
    assert code == 0 and listed["data"]["boundaries"]["reviewer_attestation"] == SELF_REPORTED
    assert "本机自报" in listed["data"]["boundaries"]["notice"]
    assert listed["data"]["notes"][0]["effective_status"] == "confirmed_current"
    assert listed["data"]["notes"][0]["original_verification"]["ok"] is True

    # 不改资料/决策/知识状态，不自动进入检索或正式报告引用；审计不含原文与个人明文。
    with closing(Repository(root)) as repo:
        assert (
            dict(repo.db.execute("SELECT * FROM documents WHERE id=?", (rec.record_id,)).fetchone())
            == before_doc
        )
        assert repo.db.execute("SELECT COUNT(*) FROM decisions").fetchone()[0] == before_dec
        assert repo.search("UNIQUE_98765", include_limited=True) == []
        kb = Knowledge(repo)
        kb.reindex()
        assert kb.source_state(rec.record_id) == "blocked"
        assert kb.search("UNIQUE_98765", include_limited=True)["items"] == []
        cite = Citation(record_id=rec.record_id, evidence_id=rec.evidence_id, quote=rec.body_text)
        with pytest.raises(ValueError, match="受限|变化"):
            verified_anchor(repo, cite)
        draft = ResearchDraft(
            question="限额",
            as_of="2026-12-30",
            claims=[Claim(text="100万", kind="source_rule", citations=[cite])],
        )
        with pytest.raises(ValueError, match="受限|变化"):
            assess_and_render(repo, draft)
        audits = repo.db.execute(
            "SELECT event, details_json FROM audit WHERE event LIKE 'attachment_note_%'"
        ).fetchall()
        assert {r["event"] for r in audits} == {"attachment_note_added", "attachment_note_reviewed"}
        blob = "\n".join(r["details_json"] for r in audits)
        assert all(
            s not in blob for s in ("UNIQUE_98765", "100万元", "张某", "13800138000", "逐字核验")
        )
        assert note["excerpt_digest"] in blob and SELF_REPORTED in blob


@pytest.mark.parametrize(
    ("patch", "code"),
    [
        ({"evidence_sha256": "__BODY__"}, "EVIDENCE_MISMATCH"),
        ({"evidence_sha256": "0" * 64}, "EVIDENCE_MISMATCH"),
        ({"evidence_sha256": "__TXT__"}, "ATTACHMENT_NOT_ELIGIBLE"),
        ({"evidence_sha256": "__PDF__", "page_number": 3, "table_coord": None}, "OUT_OF_RANGE"),
        ({"expected_note_count": 2}, "STALE_REVISION"),
        ({"page_number": None, "table_coord": None}, None),
        ({"page_number": 0, "table_coord": None}, None),
        ({"excerpt": "字" * 4001}, None),
        ({"table_coord": "A1\nB2"}, None),
        ({"unknown": 1}, None),
    ],
)
def test_add_validation_and_bounds(env, patch, code):
    rec = env["rec"]
    repl = {"__BODY__": rec.evidence_id, "__TXT__": env["txt"].sha256, "__PDF__": env["pdf"].sha256}
    kw = {k: (repl.get(v, v) if isinstance(v, str) else v) for k, v in patch.items()}
    sha = str(kw.pop("evidence_sha256", env["doc"].sha256))
    with closing(Repository(env["root"])) as repo:
        _err(code, _add, repo, rec, sha, **kw)


def test_confirm_history_supersede_and_tamper(env):
    root, rec, sha = env["root"], env["rec"], env["doc"].sha256
    with closing(Repository(root)) as repo:
        n1 = _add(
            repo, rec, sha, table_coord="附表1!C4", clause_scope="税率栏", excerpt="虚构：15%。"
        )
        _err("DIGEST_MISMATCH", _confirm, repo, n1, excerpt_digest="0" * 64)
        _err(None, _confirm, repo, n1, original_verified=False)
        _err("INVALID_STATE", _confirm, repo, n1, decision="revoked", original_verified=False)

        assert _confirm(repo, n1, expected_review_count=0)["round"] == 1
        _err(
            "STALE_REVISION",
            _confirm,
            repo,
            n1,
            decision="revoked",
            original_verified=False,
            expected_review_count=0,
        )
        _err("INVALID_STATE", _confirm, repo, n1)
        assert (
            _confirm(
                repo, n1, decision="revoked", original_verified=False, expected_review_count=1
            )["round"]
            == 2
        )
        assert _confirm(repo, n1, reviewer="赵复核", expected_review_count=2)["round"] == 3

        _err(None, _add, repo, rec, sha, supersedes_note_id=n1["note_id"])
        n2 = _add(
            repo,
            rec,
            sha,
            excerpt="修正（含注脚）",
            supersedes_note_id=n1["note_id"],
            reason="补全注脚",
        )
        _err("INVALID_STATE", _confirm, repo, n1, decision="revoked", original_verified=False)
        _confirm(repo, n2, decision="rejected", reason="抄录有误")
        _err("INVALID_STATE", _confirm, repo, n2)

        n3 = _add(repo, rec, sha, page_number=1, table_coord=None, excerpt="原始文本")
        repo.db.execute("UPDATE attachment_notes SET excerpt='篡改' WHERE id=?", (n3["note_id"],))
        repo.db.commit()
        _err("DIGEST_MISMATCH", _confirm, repo, n3)

        by_id = {x["note_id"]: x for x in list_notes(repo, rec.record_id)["notes"]}
        assert [r["round"] for r in by_id[n1["note_id"]]["reviews"]] == [1, 2, 3]
        assert (
            by_id[n1["note_id"]]["effective_status"],
            by_id[n2["note_id"]]["effective_status"],
            by_id[n3["note_id"]]["effective_status"],
        ) == ("superseded", "rejected", "stale")


def test_version_drift_evidence_tamper_symlink_and_reject(env):
    root, tmp, tid, v1, doc_ev = env["root"], env["tmp"], env["tid"], env["rec"], env["doc"]
    with closing(Repository(root)) as repo:
        n1 = _add(repo, v1, doc_ev.sha256, excerpt="v1摘录")
        v1_ext2 = v1.model_copy(deep=True)
        v1_ext2.record_id = new_id()
        v1_ext2.attachments[0].extraction_state, v1_ext2.attachments[0].text = "text", "重解析全文"
        repo.add_document(tid, v1_ext2, base_record_id=v1.record_id)
        _err("STALE_VERSION", _add, repo, v1, doc_ev.sha256)
        _err("STALE_VERSION", _confirm, repo, n1)
        v1_view = list_notes(repo, v1.record_id)
        assert not v1_view["record"]["is_latest_version"] and any(
            "已完整解析" in r for r in v1_view["notes"][0]["stale_reasons"]
        )

        v2, v2_evs = _save_doc(
            repo,
            root,
            tid,
            v1.source_url,
            [
                (
                    "https://www.mof.gov.cn/t.doc",
                    b"doc-v2",
                    "application/msword",
                    "saved",
                    "unsupported",
                    None,
                )
            ],
            body="修订正文",
            quality="collected",
        )
        n2 = _add(
            repo,
            v2,
            v2_evs[0].sha256,
            excerpt="v2摘录",
            supersedes_note_id=n1["note_id"],
            reason="随v2更新",
        )

        ev_file = root / "evidence" / v2_evs[0].relative_path
        orig = ev_file.read_bytes()
        ev_file.write_bytes(b"corrupted")
        assert list_notes(repo, v2.record_id)["notes"][-1]["original_verification"]["ok"] is False
        _err("EVIDENCE_INVALID", _confirm, repo, n2)
        outside = tmp / "outside.bin"
        outside.write_bytes(orig)
        ev_file.unlink()
        ev_file.symlink_to(outside)
        assert list_notes(repo, v2.record_id)["attachments"][0]["eligible_for_note"] is False
        ev_file.unlink()
        ev_file.write_bytes(orig)

        raw = repo.db.execute(
            "SELECT record_json FROM documents WHERE id=?", (v2.record_id,)
        ).fetchone()[0]
        dreq = DecisionRequest(
            task_id=tid,
            record_id=v2.record_id,
            input_digest=digest(raw.encode()),
            excerpt=v2.body_text,
            evidence_id=v2.evidence_id,
        )
        repo.add_decision(dreq)
        repo.submit_decision(
            SemanticDecision(
                decision_id=dreq.decision_id,
                input_digest=dreq.input_digest,
                result="REJECT",
                reasons=["非目标"],
                evidence_ids=[v2.evidence_id],
            )
        )
        _err("STALE_VERSION", _confirm, repo, n2)
        assert list_notes(repo, v2.record_id)["notes"][-1]["effective_status"] == "stale"


def test_no_lazy_schema_readonly_lock_backup_and_v8_compat(tmp_path: Path):
    root = tmp_path / "v7_only"
    with closing(Repository(root)) as repo:
        tid = repo.create_task(
            TaskRequest(source_ids=["mof"], date_from=date(2026, 1, 1), date_to=date(2026, 12, 31))
        )
        rec, evs = _save_doc(
            repo,
            root,
            tid,
            "https://www.mof.gov.cn/u1",
            [
                (
                    "https://www.mof.gov.cn/w.pdf",
                    _pdf(2),
                    "application/pdf",
                    "saved",
                    "text",
                    "部分文字",
                ),
                (
                    "https://www.mof.gov.cn/d1.doc",
                    b"same",
                    "application/msword",
                    "saved",
                    "unsupported",
                    None,
                ),
                (
                    "https://www.mof.gov.cn/d2.doc",
                    b"same",
                    "application/msword",
                    "saved",
                    "unsupported",
                    None,
                ),
            ],
            limits=["PDF 解析产生警告，内容完整性待复核"],
        )
        repo.db.execute("DROP TABLE attachment_note_reviews")
        repo.db.execute("DROP TABLE attachment_notes")
        repo.db.execute("PRAGMA user_version=7")
        repo.db.commit()

    # 只读查询不迁移，缺少资料库时不创建空库。
    db_file = root / "database.sqlite3"
    before = digest(db_file.read_bytes())
    code, ro = _cli(root, "research", "notes", "--record-id", rec.record_id)
    assert (
        code == 0
        and ro["data"]["storage_initialized"] is False
        and digest(db_file.read_bytes()) == before
    )

    req = _jfile(
        tmp_path / "req.json",
        {
            "record_id": rec.record_id,
            "evidence_sha256": evs[0].sha256,
            "page_number": 2,
            "clause_scope": "第2页",
            "excerpt": "PDF警告补录",
        },
    )
    with closing(Repository(root, readonly=True)) as ro_repo:
        _err("SCHEMA_REQUIRED", add_note, ro_repo, json.loads(req.read_text(encoding="utf-8")))
        assert (
            ro_repo.db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='attachment_notes'"
            ).fetchone()
            is None
        )
    assert (
        _cli(tmp_path / "missing", "research", "note-add", "--file", str(req))[0] == 2
        and not (tmp_path / "missing").exists()
    )

    # 显式写入才由 Repository 备份并迁移，另测同 SHA 消歧、锁竞争与备份恢复。
    code, result = _cli(root, "research", "note-add", "--file", str(req))
    assert code == 0 and result["data"]["page_number"] == 2
    assert len(list(tmp_path.glob("v7_only-migration-*"))) == 1
    with closing(Repository(root)) as repo:
        assert repo.db.execute("PRAGMA user_version").fetchone()[0] == 8
        _err("EVIDENCE_MISMATCH", _add, repo, rec, evs[1].sha256)
        assert (
            _add(repo, rec, evs[1].sha256, attachment_url="https://www.mof.gov.cn/d2.doc")[
                "attachment_url"
            ]
            == "https://www.mof.gov.cn/d2.doc"
        )
        with pytest.raises(sqlite3.IntegrityError):
            repo.db.execute(
                "INSERT INTO attachment_notes VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (new_id(), "bad", "m", "a", "e", None, None, "s", "x", "d", None, None, "t"),
            )
        repo.db.commit()

    with data_lock(root):
        code_w, res_w = _cli(root, "research", "note-add", "--file", str(req))
        assert code_w == 5 and res_w["errors"][0]["code"] == "DATA_LOCKED"
        assert _cli(root, "research", "notes", "--record-id", rec.record_id)[0] == 0

    code, res = _cli(root, "research", "note-add", "--file", str(_jfile(tmp_path / "arr.json", [])))
    assert code == 2 and res["errors"][0]["code"] == "INVALID_INPUT"

    bak, restored = tmp_path / "bak", tmp_path / "restored"
    create_backup(root, bak)
    assert verify_backup(bak)["verified"] is True
    restore_backup(bak, restored)
    with closing(Repository(restored, readonly=True)) as ro_repo:
        assert len(list_notes(ro_repo, rec.record_id)["notes"]) == 2
