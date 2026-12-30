"""直接研究报告、采纳登记与变更追踪联动回归测试（虚构离线样本）。"""

from __future__ import annotations

from contextlib import closing
from datetime import date
from typing import Any

import pytest
from test_knowledge import kb as kb  # noqa: PLC0414 -- shared pytest fixture
from test_relation_impacts import _anchor, _doc, _item

from ftr.evidence import EvidenceStore
from ftr.knowledge.indexing import encoded, segments
from ftr.knowledge.service import Knowledge
from ftr.models import Attachment, DocumentRecord, DocumentType, TaskRequest, digest, new_id
from ftr.repository import Repository
from ftr.research import ResearchDraft, assess_and_render
from ftr.research_register import (
    RegisterError,
    dispose_registration,
    register_research,
    show_registration,
    watch_registrations,
)
from ftr.runtime import data_lock


def _make_doc(
    repo: Repository,
    task_id: str,
    *,
    url: str,
    title: str,
    body_text: str,
    document_number: str | None = None,
    published_date: date = date(2023, 8, 2),
    content_stage: str = "formal",
    source_status_claim: str | None = None,
    attachments: list[tuple[str, str, str]] | None = None,
) -> DocumentRecord:
    store = EvidenceStore(repo.path.parent)
    ev = store.save(f"<html>{body_text}</html>".encode(), url, url, "text/html")
    repo.save_evidence(ev)
    atts: list[Attachment] = []
    for aurl, label, text in attachments or []:
        aev = store.save(text.encode(), aurl, aurl, "text/plain")
        repo.save_evidence(aev)
        atts.append(
            Attachment(
                url=aurl,
                label=label,
                evidence_id=aev.evidence_id,
                download_state="saved",
                extraction_state="text",
                text=text,
            )
        )
    rec = DocumentRecord(
        source_id="mof",
        source_url=url,
        canonical_url=url,
        title=title,
        listing_title=title,
        listing_date_kind="published_date",
        published_date=published_date,
        issued_date=published_date,
        content_stage=content_stage,
        document_type=DocumentType.POLICY_ANNOUNCEMENT,
        document_number=document_number,
        source_status_claim=source_status_claim,
        body_text=body_text,
        body_sha256=digest(body_text.encode()),
        evidence_id=ev.evidence_id,
        quality_state="validated",
        attachments=atts,
    )
    repo.add_document(task_id, rec)
    return rec


def _anc(
    repo: Repository, rec: DocumentRecord, quote: str | None = None, part: str = "body"
) -> dict:
    for seg in segments(repo, rec):
        if seg["source_part"] != part:
            continue
        q = seg["text"] if quote is None else quote
        if q in seg["text"]:
            start = seg["text"].index(q)
            return {
                **{
                    k: seg[k]
                    for k in (
                        "segment_id",
                        "record_id",
                        "evidence_id",
                        "source_part",
                        "text_version_digest",
                        "page_number",
                    )
                },
                "quote": q,
                "start_offset": start,
                "end_offset": start + len(q),
            }
    raise AssertionError(f"未找到锚点: {rec.record_id}/{part}/{quote!r}")


def _cit(anchor: dict, role: str | None = None) -> dict[str, Any]:
    data: dict[str, Any] = {
        "record_id": anchor["record_id"],
        "evidence_id": anchor["evidence_id"],
        "quote": anchor["quote"],
        "anchor": anchor,
    }
    if role is not None:
        data["role"] = role
    return data


def _checked_draft(
    repo: Repository,
    main_doc: DocumentRecord,
    temporal_doc: DocumentRecord,
    *,
    as_of: str = "2026-11-15",
    tax_period: str = "2026年度",
) -> dict[str, Any]:
    main_a = _anc(repo, main_doc)
    temp_a = _anc(repo, temporal_doc)
    stmt = "2026年度小型微利企业减按25%计算应纳税所得额，按20%的税率缴纳企业所得税。"
    draft: dict[str, Any] = {
        "question": "虚构小微优惠采纳联动核查",
        "as_of": as_of,
        "context": {
            "tax_period": tax_period,
            "filing_date": "2027-05-15",
            "region": "全国",
            "required_authorities": [main_doc.title],
        },
        "claims": [
            {
                "text": stmt,
                "kind": "source_rule",
                "citations": [_cit(main_a)],
                "temporal_basis": [
                    {"kind": "effective_to", "value": "2027-12-31", "citations": [temp_a]}
                ],
                "checks": [],
            }
        ],
    }
    draft["precheck_input_digest"] = ResearchDraft.model_validate(draft).support_digest()
    draft["claims"][0]["checks"] = [
        {
            "statement": stmt,
            "dimension": dim,
            "status": "supported",
            "reason": f"虚构 {dim} 核对通过",
            "citations": [temp_a if dim == "temporal" else main_a],
        }
        for dim in ("support", "conditions", "temporal", "authority")
    ]
    return draft


def _register_payload(draft: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    return {
        "owner": "复核人甲",
        "rationale": "已逐条核对虚构原文与期限依据。",
        "matter_id": "MATTER-INT-01",
        "draft": draft,
        "confirmed": True,
        **overrides,
    }


def _add_version(
    repo: Repository, task_id: str, doc: DocumentRecord, suffix: str
) -> DocumentRecord:
    body = doc.body_text + suffix
    updated = doc.model_copy(
        deep=True,
        update={"record_id": new_id(), "body_text": body, "body_sha256": digest(body.encode())},
    )
    repo.add_document(task_id, updated)
    return updated


@pytest.fixture
def integration_store(tmp_path):
    root = tmp_path / "store"
    with closing(Repository(root)) as repo:
        task_id = repo.create_task(
            TaskRequest(source_ids=["mof"], date_from=date(2026, 1, 1), date_to=date(2026, 12, 31))
        )
        main_doc = _make_doc(
            repo,
            task_id,
            url="https://www.mof.gov.cn/int/main.html",
            title="虚构小微主政策公告",
            document_number="财税〔2023〕901号",
            body_text="对小型微利企业减按25%计算应纳税所得额，按20%的税率缴纳企业所得税。",
            attachments=[
                (
                    "https://www.mof.gov.cn/int/main-att.txt",
                    "附件1：执行口径附表",
                    "第1项 本附表列明虚构申报口径说明。",
                )
            ],
        )
        temporal_doc = _make_doc(
            repo,
            task_id,
            url="https://www.mof.gov.cn/int/temporal.html",
            title="虚构小微延续公告",
            document_number="财政部 税务总局公告2023年第902号",
            body_text="上述小型微利企业所得税优惠政策延续执行至2027年12月31日。",
        )
        supplement_doc = _make_doc(
            repo,
            task_id,
            url="https://www.mof.gov.cn/int/supplement.html",
            title="虚构补证说明公告",
            document_number="税总函〔2026〕903号",
            body_text="关于虚构小微政策执行的口径未发生变化。",
        )
        kb = Knowledge(repo)
        kb.seed()
        kb.reindex()
        draft = _checked_draft(repo, main_doc, temporal_doc)
    return {
        "root": root,
        "task_id": task_id,
        "main_doc": main_doc,
        "temporal_doc": temporal_doc,
        "supplement_doc": supplement_doc,
        "draft": draft,
    }


def test_evidence_damage_cannot_be_cleared_by_supplement_and_requires_valid_revised(
    integration_store,
):
    root = integration_store["root"]
    main_doc = integration_store["main_doc"]
    supp_doc = integration_store["supplement_doc"]

    with data_lock(root), closing(Repository(root)) as repo:
        register_research(
            repo, _register_payload(integration_store["draft"], registration_id="REG-DMG")
        )
        # 删除主文档附件原件（即使报告正文仅引用了 body）
        att_ev = repo.get_evidence(main_doc.attachments[0].evidence_id)
        (root / "evidence" / att_ev.relative_path).unlink()

        w = watch_registrations(repo, registration_id="REG-DMG")["items"][0]
        assert w["needs_review"] is True
        assert w["evidence_damaged"] is True
        assert any(f["kind"] == "evidence_missing" for f in w["findings"])

        # 反例 1：证据丢失时，no_impact 与 supplement 均禁止清除提醒
        with pytest.raises(RegisterError) as err_no:
            dispose_registration(
                repo,
                {
                    "registration_id": "REG-DMG",
                    "idempotency_key": "dmg-no-impact",
                    "expected_revision": 0,
                    "change_fingerprint": w["change_fingerprint"],
                    "action": "no_impact",
                    "owner": "复核人乙",
                    "reason": "试图用无影响忽略附件原件丢失",
                    "confirmed": True,
                },
            )
        assert err_no.value.code == "EVIDENCE_DAMAGED"

        with pytest.raises(RegisterError) as err_supp:
            dispose_registration(
                repo,
                {
                    "registration_id": "REG-DMG",
                    "idempotency_key": "dmg-supplement",
                    "expected_revision": 0,
                    "change_fingerprint": w["change_fingerprint"],
                    "action": "supplement",
                    "owner": "复核人乙",
                    "reason": "试图用补证绕过原件丢失门禁",
                    "supplement_record_ids": [supp_doc.record_id],
                    "confirmed": True,
                },
            )
        assert err_supp.value.code == "EVIDENCE_DAMAGED"
        assert watch_registrations(repo, only_needs_review=True)["needs_review_ids"] == ["REG-DMG"]

        # 纵深防御：即使历史库里已写入针对同一损坏指纹的旧 supplement 处置，watch 仍必须保持待核
        repo.db.execute(
            "INSERT INTO research_dispositions VALUES(?,?,?,?,?,?,?,?,?)",
            (
                new_id(),
                "REG-DMG",
                1,
                "legacy-supp",
                "supplement",
                w["change_fingerprint"],
                None,
                encoded(
                    {
                        "request_digest": "0" * 64,
                        "owner": "历史遗留",
                        "reason": "旧记录",
                        "findings": w["findings"],
                        "supplement": {},
                    }
                ),
                "2026-11-16T00:00:00+00:00",
            ),
        )
        repo.db.commit()
        legacy_w = watch_registrations(repo, registration_id="REG-DMG")["items"][0]
        assert legacy_w["needs_review"] is True
        assert legacy_w["evidence_damaged"] is True
        assert legacy_w["status"] == "needs_review"


def test_supplement_works_for_non_damage_change_but_blocks_when_supplement_evidence_lost(
    integration_store,
):
    root = integration_store["root"]
    task_id = integration_store["task_id"]
    temporal_doc = integration_store["temporal_doc"]
    supp_doc = integration_store["supplement_doc"]

    with data_lock(root), closing(Repository(root)) as repo:
        supp_doc_2 = _make_doc(
            repo,
            task_id,
            url="https://www.mof.gov.cn/int/supplement2.html",
            title="虚构第二补证公告",
            document_number="税总函〔2026〕904号",
            body_text="第二份虚构补证说明口径保持一致。",
        )
        Knowledge(repo).reindex()
        register_research(
            repo, _register_payload(integration_store["draft"], registration_id="REG-SUP")
        )
        # 非损坏的新版本变更允许 supplement 处置
        _add_version(repo, task_id, temporal_doc, "（排版修订）")
        w1 = watch_registrations(repo, registration_id="REG-SUP")["items"][0]
        assert w1["needs_review"] is True and w1["evidence_damaged"] is False
        dispose_registration(
            repo,
            {
                "registration_id": "REG-SUP",
                "idempotency_key": "sup-1",
                "expected_revision": 0,
                "change_fingerprint": w1["change_fingerprint"],
                "action": "supplement",
                "owner": "复核人乙",
                "reason": "补充说明口径未变",
                "supplement_record_ids": [supp_doc.record_id],
                "confirmed": True,
            },
        )
        assert (
            watch_registrations(repo, registration_id="REG-SUP")["items"][0]["needs_review"]
            is False
        )

        # 随后补证原件本身损坏：禁止再用另一份 supplement 清除
        supp_ev = repo.get_evidence(supp_doc.evidence_id)
        (root / "evidence" / supp_ev.relative_path).write_bytes(b"corrupted-supplement")
        w2 = watch_registrations(repo, registration_id="REG-SUP")["items"][0]
        assert w2["needs_review"] is True and w2["evidence_damaged"] is True
        with pytest.raises(RegisterError) as err:
            dispose_registration(
                repo,
                {
                    "registration_id": "REG-SUP",
                    "idempotency_key": "sup-2",
                    "expected_revision": 1,
                    "change_fingerprint": w2["change_fingerprint"],
                    "action": "supplement",
                    "owner": "复核人乙",
                    "reason": "试图再补一份忽略损坏补证",
                    "supplement_record_ids": [supp_doc_2.record_id],
                    "confirmed": True,
                },
            )
        assert err.value.code == "EVIDENCE_DAMAGED"


def test_revised_rejects_stale_unrelated_or_superseded_replacement_and_accepts_bound_revision(
    integration_store,
):
    root = integration_store["root"]
    task_id = integration_store["task_id"]

    with data_lock(root), closing(Repository(root)) as repo:
        other_main = _make_doc(
            repo,
            task_id,
            url="https://www.mof.gov.cn/int/other-main.html",
            title="虚构另一事项公告",
            document_number="财税〔2024〕811号",
            body_text="对小型微利企业减按25%计算应纳税所得额，按20%的税率缴纳企业所得税。",
        )
        other_temp = _make_doc(
            repo,
            task_id,
            url="https://www.mof.gov.cn/int/other-temp.html",
            title="虚构另一事项延续公告",
            document_number="财政部 税务总局公告2024年第812号",
            body_text="上述小型微利企业所得税优惠政策延续执行至2027年12月31日。",
        )
        v2_main = _make_doc(
            repo,
            task_id,
            url="https://www.mof.gov.cn/int/v2-main.html",
            title="虚构第二版小微公告",
            document_number="财税〔2025〕821号",
            body_text="对小型微利企业减按25%计算应纳税所得额，按20%的税率缴纳企业所得税。",
        )
        v2_temp = _make_doc(
            repo,
            task_id,
            url="https://www.mof.gov.cn/int/v2-temp.html",
            title="虚构第二版延续公告",
            document_number="财政部 税务总局公告2025年第822号",
            body_text="上述小型微利企业所得税优惠政策延续执行至2027年12月31日。",
        )
        Knowledge(repo).reindex()

        d_other = _checked_draft(repo, other_main, other_temp)
        d_v2 = _checked_draft(repo, v2_main, v2_temp)

        # 先登记旧版 REG-1、无关事项 REG-OTHER、以及替代 REG-1 的新版 REG-2
        register_research(
            repo, _register_payload(integration_store["draft"], registration_id="REG-1")
        )
        register_research(
            repo,
            _register_payload(d_other, registration_id="REG-OTHER", matter_id="MATTER-OTHER"),
        )
        with pytest.raises(RegisterError) as wrong_matter:
            register_research(
                repo,
                _register_payload(
                    d_v2,
                    registration_id="REG-WRONG",
                    supersedes_id="REG-1",
                    matter_id="MATTER-OTHER",
                ),
            )
        assert wrong_matter.value.code == "MATTER_MISMATCH"
        register_research(
            repo,
            _register_payload(d_v2, registration_id="REG-2", supersedes_id="REG-1"),
        )

        # REG-2 的依赖发生变更
        _add_version(repo, task_id, v2_temp, "（实质变更）")
        w2 = watch_registrations(repo, registration_id="REG-2")["items"][0]
        assert w2["needs_review"] is True

        # 反例 1：禁止拿被 REG-2 替代的过期旧版 REG-1 反过来 revised 替代 REG-2
        with pytest.raises(RegisterError) as err_back:
            dispose_registration(
                repo,
                {
                    "registration_id": "REG-2",
                    "idempotency_key": "rev-back",
                    "expected_revision": 0,
                    "change_fingerprint": w2["change_fingerprint"],
                    "action": "revised",
                    "owner": "复核人乙",
                    "reason": "试图用旧版倒退替代",
                    "replacement_registration_id": "REG-1",
                    "confirmed": True,
                },
            )
        assert err_back.value.code == "REPLACEMENT_INVALID"

        # 反例 2：禁止拿未声明 supersedes_id='REG-2' 的无关旧登记 REG-OTHER 替代 REG-2
        with pytest.raises(RegisterError) as err_unrel:
            dispose_registration(
                repo,
                {
                    "registration_id": "REG-2",
                    "idempotency_key": "rev-unrelated",
                    "expected_revision": 0,
                    "change_fingerprint": w2["change_fingerprint"],
                    "action": "revised",
                    "owner": "复核人乙",
                    "reason": "试图用无关登记顶替",
                    "replacement_registration_id": "REG-OTHER",
                    "confirmed": True,
                },
            )
        assert err_unrel.value.code == "REPLACEMENT_INVALID"
        assert (
            watch_registrations(repo, registration_id="REG-2")["items"][0]["needs_review"] is True
        )

        # 正例：基于完好资料登记显式 supersedes_id='REG-2' 的 REG-3 后，revised 正常闭环并支持幂等重放
        v3_temp = _make_doc(
            repo,
            task_id,
            url="https://www.mof.gov.cn/int/v3-temp.html",
            title="虚构第三版延续公告",
            document_number="财政部 税务总局公告2026年第832号",
            body_text="上述小型微利企业所得税优惠政策延续执行至2027年12月31日。",
        )
        Knowledge(repo).reindex()
        d_v3 = _checked_draft(repo, v2_main, v3_temp)
        register_research(
            repo,
            _register_payload(d_v3, registration_id="REG-3", supersedes_id="REG-2"),
        )
        rev_req = {
            "registration_id": "REG-2",
            "idempotency_key": "rev-ok",
            "expected_revision": 0,
            "change_fingerprint": w2["change_fingerprint"],
            "action": "revised",
            "owner": "复核人乙",
            "reason": "已完成基于新规的修订登记 REG-3",
            "replacement_registration_id": "REG-3",
            "confirmed": True,
        }
        r1 = dispose_registration(repo, rev_req)
        assert r1["replayed"] is False
        assert show_registration(repo, "REG-2")["watch"]["status"] == "superseded"
        assert dispose_registration(repo, rev_req)["replayed"] is True


def test_supplement_record_id_monitors_attachment_relations_and_missing_attachment_evidence(kb):
    k, base = kb
    main = _doc(
        k,
        base,
        url="https://www.mof.gov.cn/sup-rel/main",
        body="对小型微利企业减按25%计算应纳税所得额，按20%的税率缴纳企业所得税。",
        title="虚构主政策",
        number="财税〔2025〕701号",
    )
    temp = _doc(
        k,
        base,
        url="https://www.mof.gov.cn/sup-rel/temp",
        body="上述小型微利企业所得税优惠政策延续执行至2027年12月31日。",
        title="虚构延续公告",
        number="财税〔2025〕702号",
    )
    supp_bad = _doc(
        k,
        base,
        url="https://www.mof.gov.cn/sup-rel/supp-bad",
        body="第十条 本公告正文自发布之日起施行。",
        title="虚构带待核附件补证",
        number="财税〔2025〕703号",
        attachments=[
            (
                "https://www.mof.gov.cn/sup-rel/supp-bad-att.txt",
                "附件1：项目目录",
                "第66项 本项为虚构专用设备目录口径。",
            )
        ],
    )
    supp_clean = _doc(
        k,
        base,
        url="https://www.mof.gov.cn/sup-rel/supp-clean",
        body="第十条 本公告正文自发布之日起施行。",
        title="虚构初始健康带附件补证",
        number="财税〔2025〕704号",
        attachments=[
            (
                "https://www.mof.gov.cn/sup-rel/supp-clean-att.txt",
                "附件1：项目目录",
                "第66项 本项为虚构初始健康目录口径。",
            )
        ],
    )
    # 针对 supp_bad 的附件目录第66项建立未决部分废止关系
    repeal_1 = _doc(
        k,
        base,
        url="https://www.mof.gov.cn/sup-rel/repeal-1",
        body="附件目录第66项废止执行。",
        title="虚构局部废止公告一",
        number="财税〔2026〕705号",
    )
    r1_anc = _anchor(k, repeal_1)
    _item(
        k,
        repeal_1,
        title="局部废止候选一",
        stmt=repeal_1.body_text,
        anc=r1_anc,
        extra=[supp_bad.record_id],
        publish=False,
        rels=[
            {
                "kind": "partially_repeals",
                "target_record_id": supp_bad.record_id,
                "scope": "附件目录第66项",
                "citations": [r1_anc.model_dump(mode="json")],
            }
        ],
    )

    draft = _checked_draft(k.repo, main, temp)
    with data_lock(k.root):
        register_research(k.repo, _register_payload(draft, registration_id="REG-ATT-SUP"))
        task_id = k.db.execute("SELECT id FROM tasks LIMIT 1").fetchone()[0]
        _add_version(k.repo, task_id, temp, "（细微调整）")
        w = watch_registrations(k.repo, registration_id="REG-ATT-SUP")["items"][0]
        assert w["needs_review"] is True

        # 反例：按 record_id 补证时，不能因只检查正文首段而放行附件存在未决关系的资料
        with pytest.raises(RegisterError) as bad_supp:
            dispose_registration(
                k.repo,
                {
                    "registration_id": "REG-ATT-SUP",
                    "idempotency_key": "att-sup-bad",
                    "expected_revision": 0,
                    "change_fingerprint": w["change_fingerprint"],
                    "action": "supplement",
                    "owner": "复核人丙",
                    "reason": "试图引入附件带未决废止关系的补证",
                    "supplement_record_ids": [supp_bad.record_id],
                    "confirmed": True,
                },
            )
        assert bad_supp.value.code == "SUPPLEMENT_INVALID"

        # 正例：先用健康带附件补证完成处置 -> 再给该补证的附件目录第66项新增未决关系 -> watch 必须捕获
        dispose_registration(
            k.repo,
            {
                "registration_id": "REG-ATT-SUP",
                "idempotency_key": "att-sup-ok",
                "expected_revision": 0,
                "change_fingerprint": w["change_fingerprint"],
                "action": "supplement",
                "owner": "复核人丙",
                "reason": "补证健康资料",
                "supplement_record_ids": [supp_clean.record_id],
                "confirmed": True,
            },
        )
        assert (
            watch_registrations(k.repo, registration_id="REG-ATT-SUP")["items"][0]["needs_review"]
            is False
        )

        repeal_2 = _doc(
            k,
            base,
            url="https://www.mof.gov.cn/sup-rel/repeal-2",
            body="附件目录第66项停止适用。",
            title="虚构局部废止公告二",
            number="财税〔2026〕706号",
        )
        r2_anc = _anchor(k, repeal_2)
        _item(
            k,
            repeal_2,
            title="局部废止候选二",
            stmt=repeal_2.body_text,
            anc=r2_anc,
            extra=[supp_clean.record_id],
            publish=False,
            rels=[
                {
                    "kind": "partially_repeals",
                    "target_record_id": supp_clean.record_id,
                    "scope": "附件目录第66项",
                    "citations": [r2_anc.model_dump(mode="json")],
                }
            ],
        )
        w_after = watch_registrations(k.repo, registration_id="REG-ATT-SUP")["items"][0]
        assert w_after["needs_review"] is True
        assert any(
            f["kind"] == "relation_warning"
            and f["dependency_role"] == "supplement"
            and f["record_id"] == supp_clean.record_id
            for f in w_after["findings"]
        )

        # 反例：已保存附件若丢失 evidence_id 引用，assess_and_render 拒绝且 watch 报证据丢失
        broken_att = main.model_copy(
            deep=True,
            update={
                "attachments": [
                    Attachment(
                        url="https://www.mof.gov.cn/sup-rel/missing-eid.txt",
                        label="缺失证据引用附件",
                        download_state="saved",
                        extraction_state="text",
                        evidence_id=None,
                        text="残缺附件文本",
                    )
                ]
            },
        )
        k.db.execute(
            "UPDATE documents SET record_json=? WHERE id=?",
            (broken_att.model_dump_json(), main.record_id),
        )
        k.db.commit()
        with pytest.raises(ValueError, match="受限|附件|证据"):
            assess_and_render(k.repo, ResearchDraft.model_validate(draft))
        w_missing_eid = watch_registrations(k.repo, registration_id="REG-ATT-SUP")["items"][0]
        assert w_missing_eid["needs_review"] is True
        assert w_missing_eid["evidence_damaged"] is True
        assert any(
            f["kind"] == "evidence_missing" and f["record_id"] == main.record_id
            for f in w_missing_eid["findings"]
        )


def test_deterministic_ai_checked_guards_temporal_precheck_draft_and_repealed_basis(kb):
    k, _ = kb
    task_id = k.db.execute("SELECT id FROM tasks LIMIT 1").fetchone()[0]
    rule_doc = _make_doc(
        k.repo,
        task_id,
        url="https://www.mof.gov.cn/guard/rule",
        title="虚构无期限正文公告",
        document_number="财税〔2023〕601号",
        body_text="对小型微利企业减按25%计算应纳税所得额，按20%的税率缴纳企业所得税。",
    )
    expired_doc = _make_doc(
        k.repo,
        task_id,
        url="https://www.mof.gov.cn/guard/expired",
        title="虚构已过期期限公告",
        document_number="财税〔2023〕602号",
        body_text="上述小型微利企业所得税优惠政策自2023年1月1日至2024年12月31日执行。",
    )
    draft_ext = _make_doc(
        k.repo,
        task_id,
        url="https://www.mof.gov.cn/guard/draft-ext",
        title="关于延续优惠政策的通知（征求意见稿）",
        document_number=None,
        content_stage="draft",
        body_text="拟将小型微利企业所得税优惠政策延续执行至2027年12月31日，纳税人须留存备查资料。",
    )
    repealed_ext = _make_doc(
        k.repo,
        task_id,
        url="https://www.mof.gov.cn/guard/repealed-ext",
        title="虚构已全文废止的延续公告",
        document_number="财税〔2023〕603号",
        source_status_claim="全文废止",
        body_text="上述小型微利企业所得税优惠政策延续执行至2027年12月31日。",
    )
    valid_ext = _make_doc(
        k.repo,
        task_id,
        url="https://www.mof.gov.cn/guard/valid-ext",
        title="虚构正式有效延续公告",
        document_number="财税〔2024〕604号",
        body_text="上述小型微利企业所得税优惠政策继续执行至2027年12月31日。",
    )
    k.reindex()

    a_rule = _anc(k.repo, rule_doc)
    a_exp = _anc(k.repo, expired_doc)
    a_draft = _anc(k.repo, draft_ext)
    a_rep = _anc(k.repo, repealed_ext)
    a_ok = _anc(k.repo, valid_ext)
    stmt = "2025年度小型微利企业减按25%计算应纳税所得额，按20%的税率缴纳企业所得税。"

    def _build(
        *,
        citations: list[dict[str, Any]],
        temporal_basis: list[dict[str, Any]],
        check_overrides: dict[str, list[dict[str, Any]]],
    ) -> ResearchDraft:
        raw: dict[str, Any] = {
            "question": "虚构确定性检查边界",
            "as_of": "2025-06-01",
            "context": {"tax_period": "2025年度"},
            "claims": [
                {
                    "text": stmt,
                    "kind": "source_rule",
                    "citations": citations,
                    "temporal_basis": temporal_basis,
                    "checks": [],
                }
            ],
        }
        raw["precheck_input_digest"] = ResearchDraft.model_validate(raw).support_digest()
        raw["claims"][0]["checks"] = [
            {
                "statement": stmt,
                "dimension": dim,
                "status": "supported",
                "reason": f"虚构 {dim} 核对",
                "citations": check_overrides.get(dim, [a_rule]),
            }
            for dim in ("support", "conditions", "temporal", "authority")
        ]
        return ResearchDraft.model_validate(raw)

    # 反例 1：省略 temporal_basis，把已过期期间放在 role='temporal' 与 temporal 预审 -> 不得 ai_checked，禁止登记
    d_exp_role = _build(
        citations=[_cit(a_rule, "primary"), _cit(a_exp, "temporal")],
        temporal_basis=[],
        check_overrides={"temporal": [a_exp]},
    )
    res1 = assess_and_render(k.repo, d_exp_role)
    assert res1["report_state"] == "needs_review"
    assert any(i["code"] == "TEMPORAL_CONFLICT" for i in res1["claim_checks"][0]["issues"])
    with data_lock(k.root), pytest.raises(RegisterError) as reg_err1:
        register_research(k.repo, _register_payload(d_exp_role.model_dump(mode="json")))
    assert reg_err1.value.code == "DRAFT_NEEDS_REVIEW"

    # 反例 2：即使 role='supplement'，把已过期期间仅放在 temporal 预审 -> 同样不得 ai_checked
    d_exp_chk = _build(
        citations=[_cit(a_rule, "primary"), _cit(a_exp, "supplement")],
        temporal_basis=[],
        check_overrides={"temporal": [a_exp]},
    )
    res2 = assess_and_render(k.repo, d_exp_chk)
    assert res2["report_state"] == "needs_review"
    assert any(i["code"] == "TEMPORAL_CONFLICT" for i in res2["claim_checks"][0]["issues"])

    # 反例 3：正式规则借 role='context' 引入征求意见稿，并拿草案充当 temporal / conditions 预审依据 -> 不得 ai_checked
    d_draft_temp = _build(
        citations=[_cit(a_rule, "primary"), _cit(a_draft, "context")],
        temporal_basis=[],
        check_overrides={"temporal": [a_draft]},
    )
    res3 = assess_and_render(k.repo, d_draft_temp)
    assert res3["report_state"] == "needs_review"
    assert any(i["code"] == "PRECHECK_ROLE_MISMATCH" for i in res3["claim_checks"][0]["issues"])

    d_draft_cond = _build(
        citations=[_cit(a_rule, "primary"), _cit(a_ok, "temporal"), _cit(a_draft, "context")],
        temporal_basis=[{"kind": "effective_to", "value": "2027-12-31", "citations": [a_ok]}],
        check_overrides={"conditions": [a_draft], "temporal": [a_ok]},
    )
    res4 = assess_and_render(k.repo, d_draft_cond)
    assert res4["report_state"] == "needs_review"
    assert any(i["code"] == "PRECHECK_ROLE_MISMATCH" for i in res4["claim_checks"][0]["issues"])

    d_draft_role = _build(
        citations=[_cit(a_rule, "primary"), _cit(a_ok, "supplement"), _cit(a_draft, "temporal")],
        temporal_basis=[],
        check_overrides={"temporal": [a_ok]},
    )
    res5 = assess_and_render(k.repo, d_draft_role)
    assert res5["report_state"] == "needs_review"
    assert any(i["code"] == "CITATION_ROLE_MISMATCH" for i in res5["claim_checks"][0]["issues"])

    # 反例 4：延续公告作为 temporal_basis 但 source_status_claim='全文废止' -> 明确冲突，不得 ai_checked 或登记
    d_rep_tb = _build(
        citations=[_cit(a_rule, "primary")],
        temporal_basis=[{"kind": "effective_to", "value": "2027-12-31", "citations": [a_rep]}],
        check_overrides={"temporal": [a_rep]},
    )
    res6 = assess_and_render(k.repo, d_rep_tb)
    assert res6["report_state"] == "needs_review"
    assert any(i["code"] == "SOURCE_STATUS_CONFLICT" for i in res6["claim_checks"][0]["issues"])
    with data_lock(k.root), pytest.raises(RegisterError) as reg_err6:
        register_research(k.repo, _register_payload(d_rep_tb.model_dump(mode="json")))
    assert reg_err6.value.code == "DRAFT_NEEDS_REVIEW"

    # 正例：正式延续公告作 role='temporal' + temporal 预审，草案仅作 context 背景参考 -> ai_checked 且可正常采纳与监控
    d_good = _build(
        citations=[_cit(a_rule, "primary"), _cit(a_ok, "temporal"), _cit(a_draft, "context")],
        temporal_basis=[],
        check_overrides={"temporal": [a_ok]},
    )
    res_ok = assess_and_render(k.repo, d_good)
    assert res_ok["report_state"] == "ai_checked", res_ok["reasons"]
    with data_lock(k.root):
        reg = register_research(
            k.repo,
            _register_payload(
                d_good.model_dump(mode="json"),
                registration_id="REG-GOOD-GUARD",
                matter_id="MATTER-GOOD",
            ),
        )
    w_ok = watch_registrations(k.repo, registration_id=reg["registration_id"])["items"][0]
    assert w_ok["status"] == "clear" and w_ok["needs_review"] is False
