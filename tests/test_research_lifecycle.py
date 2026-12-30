"""A shared source change must have the same effect in preview, watch and new approvals."""

import json

import pytest
from test_knowledge import kb as kb  # noqa: PLC0414 - shared pytest fixture
from test_relation_impacts import _anchor, _doc, _item

from ftr.research import ResearchDraft, assess_and_render
from ftr.research_gaps import evaluate_research_gaps, search_with_diagnostics
from ftr.research_register import (
    RegisterError,
    dispose_registration,
    register_research,
    show_registration,
    watch_registrations,
)
from ftr.runtime import data_lock


def _draft(anchor):
    quote = anchor.quote
    claim = {
        "text": quote,
        "kind": "source_rule",
        "citations": [
            {
                "record_id": anchor.record_id,
                "evidence_id": anchor.evidence_id,
                "quote": quote,
                "anchor": anchor,
            }
        ],
        "checks": [
            {
                "statement": quote,
                "status": "supported",
                "reason": "虚构离线回传",
                "citations": [anchor],
                "dimension": dim,
            }
            for dim in ("support", "conditions", "temporal", "authority")
        ],
    }
    draft = ResearchDraft.model_validate(
        {"question": "核对指定条款的原文", "as_of": "2026-12-01", "claims": [claim]}
    )
    draft.precheck_input_digest = draft.support_digest()
    return draft


def test_first_change_reaches_adopted_mirror_but_spares_separate_article(kb):
    k, base = kb
    body = "第十条 本条自发布之日起施行，经办人应留存核查资料。"
    statement = "第66项 本项自发布之日起施行，专用设备在办理时提交清单。"
    docs = [
        _doc(
            k,
            base,
            url=origin + "/old",
            source_id=source_id,
            body=body,
            attachments=[(origin + "/catalog.txt", "附件1：项目目录", statement)],
        )
        for source_id, origin in (
            ("mof", "https://www.mof.gov.cn"),
            ("chinatax", "https://fgk.chinatax.gov.cn"),
        )
    ]
    original, mirror = docs
    item = _draft(_anchor(k, original, part="attachment"))
    article = _draft(_anchor(k, original))
    payload = {"owner": "经办甲", "confirmed": True, "rationale": "人工核查虚构依据", "draft": item}
    for candidate in (item, article):
        report = assess_and_render(k.repo, candidate)
        assert report["report_state"] == "ai_checked", report["reasons"]
    with data_lock(k.root):
        reg = register_research(k.repo, payload)
        unrelated = register_research(k.repo, {**payload, "draft": article})
    rid = reg["registration_id"]
    snapshot = show_registration(k.repo, rid)
    assert watch_registrations(k.repo)["needs_review_ids"] == []

    path = k.root / "requirements.json"
    path.write_text(
        json.dumps(
            {
                "question": "正文及附件可否用于研究",
                "requirements": [
                    {
                        "requirement_id": "cross-source",
                        "document_number": original.document_number,
                        "clauses": [
                            {"target_part": "body", "clause": "第十条"},
                            {"target_part": "attachment", "clause": "附件目录第66项"},
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    assert evaluate_research_gaps(k.root, path)["summary"]["ready_for_research"] is True

    def change(n):
        rule = _doc(
            k,
            base,
            url=f"https://www.mof.gov.cn/rule-{n}",
            body=f"附件目录第66项办理时间另行规定，虚构变更{n}。",
            number=f"财政部 税务总局公告2026年第{30000 + n}号",
        )
        anchor = _anchor(k, rule)
        _item(
            k,
            rule,
            title=f"核查提示{n}",
            stmt=rule.body_text,
            anc=anchor,
            extra=[mirror.record_id],
            publish=False,
            rels=[
                {
                    "kind": "partially_repeals",
                    "target_record_id": mirror.record_id,
                    "scope": "附件目录第66项",
                    "citations": [anchor.model_dump(mode="json")],
                }
            ],
        )
        k.scan()

    change(1)
    gaps = evaluate_research_gaps(k.root, path)
    assert gaps["summary"]["ready_for_research"] is False
    first, second = gaps["items"][0]["clauses"]
    assert first["citable"] and not second["citable"]
    assert second["readable"] and "66" in " ".join(second["citable_reasons"])
    assert gaps["collection_preview"]["official_urls"] == []
    search = search_with_diagnostics(k.root, "经办人应留存核查资料")
    assert search["diagnostics"]["returned_count"] == 2
    assert search["diagnostics"]["citable_count"] == 0
    result = assess_and_render(k.repo, item)
    assert result["report_state"] == "needs_review"
    assert any(
        issue["code"] == "unresolved_relation" for issue in result["claim_checks"][0]["issues"]
    )
    assert "66" in result["markdown"]
    assert assess_and_render(k.repo, article)["report_state"] == "ai_checked"
    statements = []
    k.db.set_trace_callback(statements.append)
    try:
        assert watch_registrations(k.repo)["needs_review_ids"] == [rid]
    finally:
        k.db.set_trace_callback(None)
    # Both registrations have four precheck dimensions. Resolve the active changes
    # just once in this read, then rebuild after a write.
    assert sum("FROM kw_versions WHERE content_json LIKE" in sql for sql in statements) == 1
    assert show_registration(k.repo, unrelated["registration_id"])["watch"]["needs_review"] is False
    current = show_registration(k.repo, rid)
    assert current["report_markdown"] == snapshot["report_markdown"]
    assert current["watch"]["detail_argv"] == ["research", "show", "--id", rid]
    assert current["watch"]["next_step"]
    assert any(
        f["claim_index"] == 1 and f["source_part"] == "attachment" and "66" in f["message"]
        for f in current["watch"]["findings"]
        if f["kind"] == "relation_warning"
    )
    with data_lock(k.root):
        with pytest.raises(RegisterError):
            register_research(k.repo, {**payload, "matter_id": "new"})
        dispose_registration(
            k.repo,
            {
                "registration_id": rid,
                "expected_revision": 0,
                "idempotency_key": "decision-1",
                "change_fingerprint": current["watch"]["change_fingerprint"],
                "action": "no_impact",
                "reason": "已人工核对该批次与此项变更无关",
                "owner": "复核乙",
                "confirmed": True,
            },
        )
    assert not watch_registrations(k.repo)["needs_review_ids"]
    assert assess_and_render(k.repo, item)["report_state"] == "needs_review"
    change(2)
    replay = show_registration(k.repo, rid)
    assert replay["watch"]["needs_review"]
    assert replay["watch"]["change_fingerprint"] != current["watch"]["change_fingerprint"]
    assert replay["report_markdown"] == snapshot["report_markdown"]
    assert len(replay["dispositions"]) == 1


def test_unrelated_attachment_cannot_satisfy_a_named_catalog_requirement(kb):
    k, base = kb
    record = _doc(
        k,
        base,
        "https://www.mof.gov.cn/other",
        "第一条 仅使用指定目录。",
        attachments=[("https://www.mof.gov.cn/other.txt", "申报表", "第66项 其他说明。")],
    )
    path = k.root / "catalog.json"
    path.write_text(
        json.dumps(
            {
                "question": "目录第66项是否已取得",
                "requirements": [
                    {
                        "requirement_id": "catalog",
                        "document_number": record.document_number,
                        "clauses": [
                            {
                                "clause": "第66项",
                                "attachment_label_hint": "项目目录",
                                "target_part": "attachment",
                            }
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    gaps = evaluate_research_gaps(k.root, path)
    clause = gaps["items"][0]["clauses"][0]
    assert not clause["citable"] and clause["clause_status"] == "attachment_missing"
    assert not gaps["summary"]["ready_for_research"]


def test_offline_research_schema_and_packaged_example(tmp_path, monkeypatch):
    from pathlib import Path

    from ftr.cli import parser, run

    monkeypatch.setenv("FTR_UPDATE_CHECK__ENABLED", "false")
    absent = tmp_path / "empty"

    def cli(*args):
        return run(parser().parse_args(["--data-dir", str(absent), *args])).data

    schema = cli("schema")
    for key, field in (
        ("research_draft", "review_mode"),
        ("research_gaps", "requirements"),
        ("research_register", "confirmed"),
        ("research_dispose", "change_fingerprint"),
        ("research_note_add", "evidence_sha256"),
        ("research_note_confirm", "excerpt_digest"),
    ):
        assert field in schema[key]["properties"]
    example = Path(__file__).resolve().parents[1] / "docs/guides/examples/cit-gaps.json"
    result = cli("research", "gaps", "--file", str(example))
    assert result["summary"]["ready_for_research"] is False
    assert result["summary"]["collection_candidate_count"] == 2
    assert result["summary"]["relation_check_count"] == 1
    assert not absent.exists()
