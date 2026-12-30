"""P0-04 报告校验完整性测试：共用基线 + 参数化变体，覆盖正反例与旧稿兼容。"""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest
from test_knowledge import kb as kb  # noqa: PLC0414 -- pytest fixture re-export

from ftr.evidence import EvidenceStore
from ftr.knowledge.indexing import fingerprint, segments
from ftr.models import Attachment, DocumentRecord, DocumentType, digest, new_id
from ftr.policy import policy_groups
from ftr.research import ResearchDraft, assess_and_render

BODY = (
    "自2023年1月1日至2027年12月31日，对小型微利企业减按25%计算应纳税所得额，"
    "按20%的税率缴纳企业所得税。\n本公告自2023年1月1日起施行。"
)
RULE_Q = (
    "自2023年1月1日至2027年12月31日，对小型微利企业减按25%计算应纳税所得额，"
    "按20%的税率缴纳企业所得税。"
)
EFF_Q = "本公告自2023年1月1日起施行。"
STMT = "2025年度小型微利企业减按25%计算应纳税所得额，按20%的税率缴纳企业所得税。"


def _doc(k, slug: str, body: str, **kw: Any) -> DocumentRecord:
    task = k.db.execute("SELECT id FROM tasks LIMIT 1").fetchone()[0]
    url = f"https://www.mof.gov.cn/{slug}"
    ev = EvidenceStore(k.root).save(f"<html>{body}</html>".encode(), url, url, "text/html")
    k.repo.save_evidence(ev)
    # Reserve no. 12 for the shared baseline. Distinct documents must not look like
    # conflicting mirrors of that same policy in the integrated report checker.
    serial = (
        12 if body == BODY else 1000 + k.db.execute("SELECT count(*) FROM documents").fetchone()[0]
    )
    data: dict[str, Any] = {
        "record_id": new_id(),
        "source_id": "mof",
        "source_url": url,
        "canonical_url": url,
        "listing_title": kw.get("title", "虚构优惠公告"),
        "title": "虚构优惠公告",
        "document_type": DocumentType.POLICY_ANNOUNCEMENT,
        "content_stage": "formal",
        "listing_date": None,
        "listing_date_kind": "column_date",
        "issued_date": date(2023, 8, 2),
        "published_date": date(2023, 8, 2),
        "document_number": f"财政部 税务总局公告2023年第{serial}号",
        "body_text": body,
        "body_sha256": digest(body.encode()),
        "evidence_id": ev.evidence_id,
        "quality_state": "validated",
    }
    data.update(kw)
    rec = DocumentRecord(**data)
    k.repo.add_document(task, rec)
    k.reindex()
    return rec


def _anc(k, doc: DocumentRecord, quote: str | None = None, part: str = "body") -> dict:
    for s in segments(k.repo, doc):
        if s["source_part"] != part:
            continue
        q = s["text"] if quote is None else quote
        if q in s["text"]:
            i = s["text"].index(q)
            return {
                **{
                    k_: s[k_]
                    for k_ in (
                        "segment_id",
                        "record_id",
                        "evidence_id",
                        "source_part",
                        "text_version_digest",
                        "page_number",
                    )
                },
                "quote": q,
                "start_offset": i,
                "end_offset": i + len(q),
            }
    raise AssertionError(f"无法定位: {quote!r}")


def _cit(a: dict, role: str | None = None) -> dict:
    base = {
        "record_id": a["record_id"],
        "evidence_id": a["evidence_id"],
        "quote": a["quote"],
        "anchor": a,
    }
    return {**base, "role": role} if role else base


def _chks(stmt: str, default: dict, **by_dim: list[dict]) -> list[dict]:
    return [
        {
            "statement": stmt,
            "dimension": d,
            "status": "supported",
            "reason": f"模拟 {d} 通过",
            "citations": by_dim.get(d, [default]),
        }
        for d in ("support", "conditions", "temporal", "authority")
    ]


def _run(
    k,
    stmt: str,
    primary: dict,
    *,
    as_of: str = "2025-06-01",
    review_mode: str = "as_of",
    kind: str = "source_rule",
    citations: list[dict] | None = None,
    tb: list[dict] | None = None,
    checks: list[dict] | None = None,
    ctx: dict[str, Any] | None = None,
) -> dict[str, Any]:
    draft = ResearchDraft.model_validate(
        {
            "question": "虚构核验",
            "as_of": as_of,
            "review_mode": review_mode,
            "context": {"tax_period": "2025"} if ctx is None else ctx,
            "claims": [
                {
                    "text": stmt,
                    "kind": kind,
                    "citations": [_cit(primary)] if citations is None else citations,
                    "temporal_basis": [] if tb is None else tb,
                    "checks": _chks(stmt, primary) if checks is None else checks,
                }
            ],
        }
    )
    if any(c.checks for c in draft.claims):
        draft.precheck_input_digest = draft.support_digest()
    return assess_and_render(k.repo, draft)


def _base(k, slug: str, **doc_kw: Any):
    rec = _doc(k, slug, BODY, **doc_kw)
    ar, ae = _anc(k, rec, RULE_Q), _anc(k, rec, EFF_Q)
    tb = [
        {"kind": "effective_from", "value": "2023-01-01", "citations": [ae]},
        {"kind": "effective_to", "value": "2027-12-31", "citations": [ar]},
    ]
    return rec, ar, ae, tb


def _codes(res: dict[str, Any]) -> set[str]:
    return {i["code"] for i in res["claim_checks"][0]["issues"]}


@pytest.mark.parametrize("stage", ["formal", "unknown"])
def test_valid_policy_and_unknown_stage_not_draft(kb, stage):
    k, _ = kb
    rec, ar, ae, tb = _base(k, f"ok-{stage}", content_stage=stage)
    assert rec.document_number is not None
    res = _run(
        k,
        STMT,
        ar,
        tb=tb,
        checks=_chks(STMT, ar, temporal=[ae, ar]),
        ctx={"tax_period": "2025", "required_authorities": [rec.document_number]},
    )
    assert res["report_state"] == "ai_checked"
    assert res["claim_checks"][0]["check_coverage"]["supported_count"] == 4
    assert res["verification_boundaries"] and "人工" in res["markdown"]


def test_cross_document_extension_and_synthesis_allowed(kb):
    k, _ = kb
    d_base = _doc(k, "x-base", "对小型微利企业减按25%计算应纳税所得额，按20%的税率缴纳企业所得税。")
    d_ext = _doc(
        k,
        "x-ext",
        "现行小型微利企业所得税优惠政策继续执行至2027年12月31日。",
        document_number="财政部 税务总局公告2024年第18号",
        issued_date=date(2024, 6, 1),
        published_date=date(2024, 6, 1),
    )
    d_law = _doc(
        k,
        "x-law",
        "符合条件的小型微利企业，减按20%的税率征收企业所得税。",
        title="中华人民共和国企业所得税法",
        document_type=DocumentType.POLICY_FILE,
        document_number=None,
        issued_date=date(2018, 12, 29),
        published_date=date(2018, 12, 29),
    )
    ab, ae, al = _anc(k, d_base), _anc(k, d_ext), _anc(k, d_law)
    stmt = "2025年度小型微利企业实际企业所得税税负为5%。"
    res = _run(
        k,
        stmt,
        ab,
        kind="synthesis",
        citations=[_cit(ab, "primary"), _cit(al, "authority")],
        tb=[{"kind": "effective_to", "value": "2027-12-31", "citations": [ae]}],
        checks=_chks(stmt, ab, conditions=[ab, al], temporal=[ae], authority=[al]),
        ctx={"tax_period": "2025", "required_authorities": ["中华人民共和国企业所得税法"]},
    )
    assert res["report_state"] == "ai_checked"


def test_explicit_repeal_status_and_mixed_precheck_conflicts(kb):
    k, _ = kb
    # 原始反例：无日期废止正文 vs 永远继续施行（四维全 supported 不可覆盖）
    rep_raw = _doc(
        k,
        "rep-raw",
        "虚构新规废止原规则。",
        issued_date=date(2026, 10, 2),
        published_date=date(2026, 10, 2),
    )
    res_raw = _run(k, "原规则永远继续施行。", _anc(k, rep_raw), as_of="2026-12-20", ctx={})
    assert res_raw["report_state"] == "needs_review"
    assert "EXPLICIT_REPEAL_CONFLICT" in _codes(res_raw)

    rep = _doc(
        k,
        "rep",
        "自2026年1月1日起，虚构新规废止原规则。",
        issued_date=date(2025, 12, 1),
        published_date=date(2025, 12, 1),
    )
    ar = _anc(k, rep)
    assert _run(k, "原规则永远继续施行。", ar, as_of="2026-06-01", ctx={})["claim_checks"][0][
        "conflicts"
    ]
    assert (
        _run(
            k,
            "虚构新规自2026年1月1日起废止原规则。",
            ar,
            as_of="2026-06-01",
            ctx={"tax_period": "2026"},
            tb=[{"kind": "effective_from", "value": "2026-01-01", "citations": [ar]}],
        )["report_state"]
        == "ai_checked"
    )

    rpl = _doc(
        k,
        "rpl",
        "自2025年1月1日起，小型微利企业减按25%计算应纳税所得额，原2020年旧公告同时废止。",
        issued_date=date(2024, 12, 20),
        published_date=date(2024, 12, 20),
    )
    arp = _anc(k, rpl)
    assert (
        _run(
            k,
            "2025年度小型微利企业继续适用减按25%政策。",
            arp,
            tb=[{"kind": "effective_from", "value": "2025-01-01", "citations": [arp]}],
        )["report_state"]
        == "ai_checked"
    )

    _, am, ame, tbm = _base(k, "meta-rep", source_status_claim="全文废止")
    assert "SOURCE_STATUS_CONFLICT" in _codes(
        _run(k, STMT, am, tb=tbm, checks=_chks(STMT, am, temporal=[ame, am]))
    )

    _, ao, aoe, tbo = _base(k, "mix-chk")
    bad_chks = _chks(STMT, ao, temporal=[aoe, ao]) + [
        {
            "statement": STMT,
            "dimension": "support",
            "status": "contradicted",
            "reason": "独立复核冲突",
            "citations": [ao],
        }
    ]
    res_mix = _run(k, STMT, ao, tb=tbo, checks=bad_chks)
    assert res_mix["report_state"] == "needs_review" and res_mix["claim_checks"][0]["conflicts"]
    assert res_mix["claim_checks"][0]["check_coverage"]["supported_count"] == 3
    assert all(g["comparison"] != "different_text" for g in policy_groups(k.repo))


@pytest.mark.parametrize(
    "slug,ctx,stmt,mode",
    [
        ("early", {"tax_period": "2022"}, STMT, "std"),
        ("late", {"tax_period": "2028"}, STMT, "std"),
        ("span", {"tax_period": "2023-01-01至2028-06-30"}, STMT, "std"),
        ("file", {"tax_period": "2025", "filing_date": "2024-12-01"}, STMT, "std"),
        (
            "filewin",
            {"tax_period": "2024", "filing_date": "2025-07-01"},
            "2024年度汇算清缴在规定申报期内办理。",
            "filewin",
        ),
        (
            "claimyr",
            {"tax_period": "2025"},
            "依据财政部 税务总局公告2023年第12号，2028年度小型微利企业减按25%计算应纳税所得额，按20%的税率缴纳企业所得税。",
            "std",
        ),
        ("invert", {"tax_period": "2025"}, STMT, "invert"),
        ("hidden", {"tax_period": "2025"}, STMT, "hidden"),
    ],
)
def test_temporal_conflicts_override_four_supported(kb, slug, ctx, stmt, mode):
    k, _ = kb
    if mode == "hidden":
        rec = _doc(
            k,
            f"t-{slug}",
            "自2023年1月1日至2024年12月31日，对小型微利企业减按25%计算应纳税所得额，按20%的税率缴纳企业所得税。",
        )
        ar = _anc(k, rec)
        res = _run(
            k,
            stmt,
            ar,
            tb=[{"kind": "effective_from", "value": "2023-01-01", "citations": [ar]}],
            ctx=ctx,
        )
    elif mode == "filewin":
        rec = _doc(
            k,
            f"t-{slug}",
            "自2024年1月1日至2026年12月31日执行，汇算清缴申报期为2025年1月1日至2025年5月31日。",
        )
        ar = _anc(k, rec)
        res = _run(
            k,
            stmt,
            ar,
            as_of="2025-07-01",
            tb=[{"kind": "filing_period", "value": "2025-01-01至2025-05-31", "citations": [ar]}],
            ctx=ctx,
        )
    else:
        _, ar, ae, tb = _base(k, f"t-{slug}")
        if mode == "invert":
            tb = [
                {"kind": "effective_from", "value": "2027-12-31", "citations": [ar]},
                {"kind": "effective_to", "value": "2023-01-01", "citations": [ae]},
            ]
        res = _run(k, stmt, ar, tb=tb, checks=_chks(stmt, ar, temporal=[ae, ar]), ctx=ctx)
    assert res["report_state"] == "needs_review" and res["claim_checks"][0]["conflicts"]


@pytest.mark.parametrize(
    "slug,dkw,post,kind",
    [
        (
            "pub",
            {"published_date": date(2026, 10, 2), "issued_date": date(2026, 10, 2)},
            True,
            "发布日期",
        ),
        (
            "colpub",
            {
                "published_date": None,
                "issued_date": None,
                "listing_date": date(2026, 10, 2),
                "listing_date_kind": "column_publication_date",
            },
            True,
            "栏目发布日期",
        ),
        ("issued", {"published_date": None, "issued_date": date(2026, 10, 2)}, True, "成文日期"),
        (
            "coldate",
            {
                "published_date": None,
                "issued_date": None,
                "listing_date": date(2026, 10, 2),
                "listing_date_kind": "column_date",
            },
            False,
            None,
        ),
        (
            "unkdate",
            {
                "published_date": None,
                "issued_date": None,
                "listing_date": date(2026, 10, 2),
                "listing_date_kind": "unknown",
            },
            False,
            None,
        ),
    ],
)
def test_as_of_date_semantics_and_retrospective(kb, slug, dkw, post, kind):
    k, _ = kb
    rec, ar, ae, tb = _base(k, f"d-{slug}", **dkw)
    r_asof = _run(k, STMT, ar, tb=tb, checks=_chks(STMT, ar, temporal=[ae, ar]))
    if post:
        assert (
            r_asof["report_state"] == "needs_review"
            and r_asof["post_cutoff_materials"][0]["date_kind"] == kind
        )
        r_retro = _run(
            k,
            STMT,
            ar,
            review_mode="retrospective",
            tb=tb,
            checks=_chks(STMT, ar, temporal=[ae, ar]),
        )
        assert (
            r_retro["report_state"] == "ai_checked"
            and r_retro["post_cutoff_materials"][0]["record_id"] == rec.record_id
        )
        assert "后来公开材料" in r_retro["markdown"]
    else:
        assert r_asof["report_state"] == "ai_checked" and r_asof["post_cutoff_materials"] == []


@pytest.mark.parametrize(
    "slug,dkw,kind,state,code",
    [
        (
            "draft",
            {"content_stage": "draft", "title": "测试政策（征求意见稿）"},
            "source_rule",
            "needs_review",
            "DRAFT_ONLY_SUPPORT",
        ),
        (
            "msg",
            {"document_type": DocumentType.RELEASE_MESSAGE},
            "source_rule",
            "needs_review",
            "NON_FORMAL_PRIMARY_SOURCE",
        ),
        (
            "interp-rule",
            {"document_type": DocumentType.OFFICIAL_INTERPRETATION},
            "source_rule",
            "needs_review",
            "EXPLANATION_ONLY_FOR_FORMAL_RULE",
        ),
        (
            "interp-ok",
            {"document_type": DocumentType.OFFICIAL_INTERPRETATION},
            "official_explanation",
            "ai_checked",
            None,
        ),
    ],
)
def test_stage_and_document_type_roles(kb, slug, dkw, kind, state, code):
    k, _ = kb
    _, ar, ae, tb = _base(k, f"r-{slug}", **dkw)
    res = _run(k, STMT, ar, kind=kind, tb=tb, checks=_chks(STMT, ar, temporal=[ae, ar]))
    assert res["report_state"] == state
    if code:
        assert code in _codes(res)


def test_role_binding_supplement_and_pub_effective_positive(kb):
    k, _ = kb
    with pytest.raises(ValueError):
        ResearchDraft.model_validate(
            {"question": "x", "as_of": "2025-01-01", "review_mode": "bad", "claims": []}
        )

    _, ar, ae, tb = _base(k, "bind-main")
    other = _doc(
        k,
        "bind-other",
        "自2024年1月1日起，进出口关税按附表执行。",
        title="关税调整公告",
        document_number="财政部公告2024年第88号",
    )
    ao = _anc(k, other)

    assert "NO_PRIMARY_CITATION" in _codes(
        _run(
            k,
            STMT,
            ar,
            citations=[_cit(ar, "context")],
            tb=tb,
            checks=_chks(STMT, ar, temporal=[ae, ar]),
        )
    )
    assert "PROCEDURAL_ONLY_CITATION" in _codes(
        _run(k, STMT, ae, tb=tb, checks=_chks(STMT, ae, temporal=[ae]))
    )
    assert "TEMPORAL_CITATION_UNBOUND" in _codes(
        _run(
            k,
            STMT,
            ar,
            tb=[{"kind": "effective_from", "value": "2024-01-01", "citations": [ao]}],
            checks=_chks(STMT, ar, temporal=[ao]),
        )
    )
    assert "PRECHECK_IDENTITY_MISMATCH" in _codes(
        _run(k, STMT, ar, tb=tb, checks=_chks(STMT, ar, support=[ao], temporal=[ae, ar]))
    )
    assert "PRECHECK_ROLE_MISMATCH" in _codes(
        _run(k, STMT, ar, tb=tb, checks=_chks(STMT, ar, support=[ae], temporal=[ae, ar]))
    )

    nt = _doc(k, "no-time", "符合条件的主体可以申请优惠。")
    ant = _anc(k, nt)
    assert {"TEMPORAL_CITATION_ROLE_MISMATCH", "PRECHECK_ROLE_MISMATCH"} <= _codes(
        _run(
            k,
            "符合条件的主体可以申请优惠。",
            ant,
            tb=[{"kind": "effective_from", "value": "2024-01-01", "citations": [ant]}],
        )
    )

    # 补充附件单独支撑正式规则拦截
    ev = EvidenceStore(k.root).save(
        b"sup", "https://www.mof.gov.cn/sup.txt", "https://www.mof.gov.cn/sup.txt", "text/plain"
    )
    k.repo.save_evidence(ev)
    sup_doc = _doc(
        k,
        "sup-doc",
        "自2025年1月1日起执行。",
        attachments=[
            Attachment(
                url=ev.source_url,
                label="样表",
                content_role="supplement",
                download_state="saved",
                extraction_state="text",
                evidence_id=ev.evidence_id,
                text="自2025年1月1日起，按附表填报。",
            )
        ],
    )
    asup = _anc(k, sup_doc, part="attachment")
    assert "SUPPLEMENT_ATTACHMENT_ONLY" in _codes(
        _run(
            k,
            "按附表填报。",
            asup,
            tb=[{"kind": "effective_from", "value": "2025-01-01", "citations": [asup]}],
        )
    )

    # 正例：自发布之日起施行 + published_date 匹配；草案仅作 context 不阻断，且各文件文号互不复用
    pdoc = _doc(
        k,
        "pub-eff",
        "第一条 高新技术企业减按15%的税率征收企业所得税。\n第二条 本公告自发布之日起施行。",
        issued_date=date(2024, 3, 15),
        published_date=date(2024, 3, 15),
    )
    bg = _doc(
        k,
        "bg-draft",
        "起草说明：拟延续优惠。",
        title="起草说明（征求意见稿）",
        document_number=None,
        content_stage="draft",
    )
    apr, ape, abg = (
        _anc(k, pdoc, "高新技术企业减按15%的税率征收企业所得税。"),
        _anc(k, pdoc, "本公告自发布之日起施行。"),
        _anc(k, bg),
    )
    assert all(g["comparison"] != "different_text" for g in policy_groups(k.repo))
    assert (
        _run(
            k,
            "高新技术企业减按15%的税率征收企业所得税。",
            apr,
            citations=[_cit(apr, "primary"), _cit(abg, "context")],
            tb=[{"kind": "effective_from", "value": "2024-03-15", "citations": [ape]}],
            checks=_chks("高新技术企业减按15%的税率征收企业所得税。", apr, temporal=[ape]),
        )["report_state"]
        == "ai_checked"
    )


def test_coverage_zero_quantity_period_and_truncation(kb):
    k, _ = kb
    empty = assess_and_render(k.repo, ResearchDraft(question="空稿", as_of="2025-06-01", claims=[]))
    assert empty["report_state"] == "needs_review" and empty["coverage"]["total_checks"] == 0

    _, ar, _, tb = _base(k, "cov")
    assert (
        _run(k, STMT, ar, tb=tb, checks=[])["claim_checks"][0]["check_coverage"]["covered_count"]
        == 0
    )
    dup = [
        {
            "statement": STMT,
            "dimension": "support",
            "status": "supported",
            "reason": "重复",
            "citations": [ar],
        }
    ] * 4
    assert (
        _run(k, STMT, ar, tb=tb, checks=dup)["claim_checks"][0]["check_coverage"]["covered_count"]
        == 1
    )

    plain = _doc(k, "qty", "符合条件的主体可以申请。")
    ap = _anc(k, plain)
    assert {"QUANTITY_MISSING_PERIOD", "MISSING_KEY_QUANTITY_BASIS"} <= _codes(
        _run(k, "扣除限额为500万元。", ap, ctx={})
    )


@pytest.mark.parametrize(
    "slug,body,q,code",
    [
        (
            "short",
            "自2025年1月1日起，按照本公告规定，符合条件的主体可以申请优惠。",
            "按照",
            "TRUNCATED_CITATION",
        ),
        (
            "mid",
            "自2025年1月1日起，按照本公告规定，符合条件的主体可以申请优惠。",
            "按照本公告",
            "TRUNCATED_CITATION",
        ),
        (
            "bracket",
            "自2025年1月1日起，按照《企业所得税法实施条例》规定执行。",
            "按照《企业所得税",
            "TRUNCATED_CITATION",
        ),
        (
            "neg",
            "自2025年1月1日起，发票不全时不得申请税收优惠。",
            "申请税收优惠。",
            "TRUNCATED_NEGATION_DROPPED",
        ),
    ],
)
def test_truncation_guards(kb, slug, body, q, code):
    k, _ = kb
    rec = _doc(k, f"tr-{slug}", body)
    ab, af = _anc(k, rec, q), _anc(k, rec)
    res = _run(
        k,
        "符合条件的主体可以申请税收优惠。",
        ab,
        tb=[{"kind": "effective_from", "value": "2025-01-01", "citations": [af]}],
        checks=_chks("符合条件的主体可以申请税收优惠。", ab, temporal=[af]),
    )
    assert res["report_state"] == "needs_review" and code in _codes(res)


def test_enterprise_fact_separation_and_legacy_digest_compatibility(kb):
    k, _ = kb
    _, ar, ae, tb = _base(k, "facts-legacy")
    chks = _chks(STMT, ar, temporal=[ae, ar])

    # 显式企业事实缺失 vs 政策无缺口
    rf = _run(
        k,
        STMT,
        ar,
        tb=tb,
        checks=chks,
        ctx={"tax_period": "2025", "missing_enterprise_facts": ["缺从业人数"]},
    )
    assert (
        rf["report_state"] == "needs_review"
        and rf["policy_gaps"] == []
        and rf["enterprise_fact_gaps"] == ["缺从业人数"]
    )
    # 企业适用类无 subject_facts -> 归入企业事实缺失
    rb = _run(k, STMT, ar, kind="business_suggestion", tb=tb, checks=chks)
    assert (
        rb["report_state"] == "needs_review"
        and rb["enterprise_fact_gaps"]
        and rb["claim_checks"][0]["claim_role"] == "enterprise_assessment"
    )
    # 旧稿 missing_inputs 不做词表猜测
    ro = _run(
        k,
        STMT,
        ar,
        tb=tb,
        checks=chks,
        ctx={"tax_period": "2025", "missing_inputs": ["未核实申报表"]},
    )
    assert ro["report_state"] == "needs_review" and "未核实申报表" in ro["other_limitations"]

    # 旧稿旧摘要兼容（v0.1.3 结构哈希逐字节一致）
    legacy = {
        "question": "旧稿",
        "as_of": "2025-06-01",
        "claims": [
            {
                "text": STMT,
                "citations": [_cit(ar)],
                "kind": "source_rule",
                "conditions": [],
                "exceptions": [],
                "temporal_basis": tb,
            }
        ],
        "limitations": [],
        "context": {
            "tax_period": "2025",
            "filing_date": None,
            "region": None,
            "subject_facts": {},
            "required_authorities": [],
            "missing_inputs": [],
        },
    }
    dig = fingerprint(legacy)
    draft = ResearchDraft.model_validate(
        {
            **legacy,
            "claims": [{**legacy["claims"][0], "checks": chks}],
            "precheck_input_digest": dig,
        }
    )
    assert draft.support_digest() == dig
    assert assess_and_render(k.repo, draft)["report_state"] == "ai_checked"
    retro = draft.model_copy(update={"review_mode": "retrospective"})
    assert retro.support_digest() != dig
    with pytest.raises(ValueError, match="摘要不一致"):
        assess_and_render(k.repo, retro)
