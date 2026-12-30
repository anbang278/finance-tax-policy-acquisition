"""P1-11 Wiki section filtering and P1-12 first-publication closure & empty precheck tests."""

from __future__ import annotations

import json
import os
import socket
import threading
import time
from contextlib import closing

import pytest
from test_knowledge import approve, candidate, result_for
from test_knowledge import kb as kb  # noqa: PLC0414 -- pytest fixture re-export

from ftr.cli import parser, run
from ftr.config import RuntimeSettings, WebSettings
from ftr.evidence import EvidenceStore
from ftr.knowledge.commands import dispatch
from ftr.knowledge.indexing import segments
from ftr.knowledge.models import KnowledgeError
from ftr.knowledge.service import Knowledge
from ftr.models import digest, new_id
from ftr.repository import Repository


def _add_record(k: Knowledge, base, *, url: str, title: str, body: str):
    ev = EvidenceStore(k.root).save(
        f"<html><body>{body}</body></html>".encode(),
        url,
        url,
        "text/html",
    )
    k.repo.save_evidence(ev)
    doc = base.model_copy(
        deep=True,
        update={
            "record_id": new_id(),
            "source_url": url,
            "canonical_url": url,
            "title": title,
            "body_text": body,
            "body_sha256": digest(body.encode()),
            "evidence_id": ev.evidence_id,
            "attachments": [],
        },
    )
    task = k.db.execute("SELECT id FROM tasks LIMIT 1").fetchone()[0]
    k.repo.add_document(task, doc)
    k.reindex()
    return doc


def _anchor_for(k: Knowledge, record):
    seg = segments(k.repo, record)[0]
    anchor = {
        key: seg[key]
        for key in (
            "segment_id",
            "record_id",
            "evidence_id",
            "source_part",
            "text_version_digest",
            "page_number",
        )
    }
    anchor.update(quote=seg["text"], start_offset=0, end_offset=len(seg["text"]))
    return anchor


def _publish_item(
    k: Knowledge,
    record,
    *,
    title: str,
    statement: str,
    regions: list[str] | None = None,
    subjects: list[str] | None = None,
    valid_from: str | None = None,
    valid_to: str | None = None,
    valid_to_kind: str = "unknown",
    applicability_verified: bool = False,
):
    job = k.create_job("extract", "cit-conditions", [record.record_id])
    res = result_for(k, job, title=title)
    content = res["outputs"][0]["content"]
    content["statement"] = statement
    content["citations"] = [_anchor_for(k, record)]
    if regions is not None:
        content["regions"] = regions
    if subjects is not None:
        content["subjects"] = subjects
    ver = k.submit(res)["versions"][0]
    if any((valid_from, valid_to, valid_to_kind != "unknown", applicability_verified)):
        obj = k.object(k.version(ver)["object_id"])
        edited = dict(k.version(ver)["content"])
        edited.update(
            valid_from=valid_from,
            valid_to=valid_to,
            valid_to_kind=valid_to_kind,
            applicability_verified=applicability_verified,
        )
        ver = k.edit(obj["id"], edited, obj["edit_revision"], title=title)["version_id"]
    approve(k, ver)
    return ver


def _publish_page(
    k: Knowledge,
    *,
    title: str,
    sections: list[dict],
    overview: str = "",
    coverage: str = "",
    topic_id: str = "cit-conditions",
):
    knowledge_versions = list(
        dict.fromkeys(vid for sec in sections for vid in sec["knowledge_versions"])
    )
    job = k.create_job("compile", topic_id, [], knowledge_versions=knowledge_versions)
    pkg = k.package(job["id"])
    ver = k.submit(
        {
            "job_id": pkg["job_id"],
            "attempt_id": pkg["attempt_id"],
            "input_digest": pkg["input_digest"],
            "submission_key": "page-" + new_id(),
            "outputs": [
                {
                    "kind": "page",
                    "title": title,
                    "content": {
                        "overview": overview,
                        "coverage": coverage,
                        "sections": sections,
                        "limitations": [],
                    },
                }
            ],
            "executor": {"mode": "host"},
        }
    )["versions"][0]
    approve(k, ver)
    return ver


def _resolve_impact(k: Knowledge, impact_id: str, resolution: str, **extra):
    args = {
        "id": impact_id,
        "topic_id": "cit-conditions",
        "resolution": resolution,
        "reason": "隔离测试人工核查",
        **extra,
    }
    res = dispatch(
        k.repo,
        {"operation": "impact.resolve", "arguments": args},
        RuntimeSettings(data_dir=k.root),
    )
    k.db.commit()
    return res


def _submit_precheck(
    k: Knowledge,
    target_version: str,
    *,
    checks: list[dict],
    findings: list[str] | None = None,
    submission_key: str | None = None,
):
    obj_id = k.version(target_version)["object_id"]
    job = k.create_job(
        "precheck",
        "cit-conditions",
        [],
        target_version=target_version,
        object_id=obj_id,
    )
    pkg = k.package(job["id"])
    payload = {
        "job_id": pkg["job_id"],
        "attempt_id": pkg["attempt_id"],
        "input_digest": pkg["input_digest"],
        "submission_key": submission_key or ("precheck-" + new_id()),
        "outputs": [],
        "findings": findings or [],
        "checks": checks,
    }
    return job["id"], payload, k.submit(payload)


# ---------------------------------------------------------------------------
# P1-11: Wiki 章节按真正引用知识匹配地区 / 主体 / 日期
# ---------------------------------------------------------------------------


def test_wiki_search_matches_section_by_cited_knowledge_region_subject_and_date(kb):
    k, r = kb
    v_a = _publish_item(
        k,
        r,
        title="虚构甲省小微优惠",
        statement="虚构甲省小微企业减按条件享受优惠。",
        regions=["虚构甲省"],
        subjects=["虚构小微企业"],
        valid_from="2025-01-01",
        valid_to="2026-12-31",
        valid_to_kind="specified",
        applicability_verified=True,
    )
    v_b = _publish_item(
        k,
        r,
        title="虚构乙省旧期优惠",
        statement="虚构乙省高新企业旧期优惠。",
        regions=["虚构乙省"],
        subjects=["虚构高新企业"],
        valid_from="2023-01-01",
        valid_to="2024-12-31",
        valid_to_kind="specified",
        applicability_verified=True,
    )
    v_open = _publish_item(
        k,
        r,
        title="虚构丙省长期小微优惠",
        statement="虚构丙省小微企业无固定终止日期优惠。",
        regions=["虚构丙省"],
        subjects=["虚构小微企业"],
        valid_from="2023-01-01",
        valid_to_kind="open_ended",
        applicability_verified=True,
    )
    page_ver = _publish_page(
        k,
        title="虚构多地区优惠专题",
        sections=[
            {
                "section_id": "sec-a",
                "title": "甲省条件",
                "text": "按条件申请减免。",
                "knowledge_versions": [v_a],
            },
            {
                "section_id": "sec-b",
                "title": "乙省历史规则",
                "text": "历史年度适用规则。",
                "knowledge_versions": [v_b],
            },
            {
                "section_id": "sec-open",
                "title": "丙省长期规则",
                "text": "长期执行条件。",
                "knowledge_versions": [v_open],
            },
        ],
    )
    page_obj = k.version(page_ver)["object_id"]

    by_region = k.search("虚构", kind="page", region="虚构甲省")
    assert [item["id"] for item in by_region["items"]] == [page_obj]
    matched = by_region["items"][0]["matched_sections"]
    assert [sec["section_id"] for sec in matched] == ["sec-a"]
    assert matched[0]["knowledge_versions"] == [v_a]
    assert any("虚构甲省" in reason for reason in matched[0]["reasons"])
    assert any("甲省条件" in reason for reason in by_region["items"][0]["match_reasons"])

    by_subject = k.search("虚构", kind="page", subject="虚构小微企业")
    assert [item["id"] for item in by_subject["items"]] == [page_obj]
    assert [sec["section_id"] for sec in by_subject["items"][0]["matched_sections"]] == [
        "sec-a",
        "sec-open",
    ]

    # 部分章节在 2026-06-01 有效、旧章节已过期时，仅命中有效章节，不能整页被旧章节拖垮。
    by_date = k.search("虚构", kind="page", as_of="2026-06-01")
    assert [item["id"] for item in by_date["items"]] == [page_obj]
    date_sections = by_date["items"][0]["matched_sections"]
    assert [sec["section_id"] for sec in date_sections] == ["sec-a", "sec-open"]
    assert any("未规定终止" in reason for reason in date_sections[1]["reasons"])

    # 三重组合条件在同一证据 v_a 成立
    combined = k.search(
        "虚构",
        kind="page",
        region="虚构甲省",
        subject="虚构小微企业",
        as_of="2026-06-01",
    )
    assert [item["id"] for item in combined["items"]] == [page_obj]
    assert [sec["section_id"] for sec in combined["items"][0]["matched_sections"]] == ["sec-a"]
    combo_reason = combined["items"][0]["matched_sections"][0]["reasons"][0]
    assert (
        "虚构甲省" in combo_reason
        and "虚构小微企业" in combo_reason
        and "2026-06-01" in combo_reason
    )

    # CLI 与 HTTP 路径兼容，且只读不改库
    before = (k.root / "database.sqlite3").read_bytes()
    cli_resp = run(
        parser().parse_args(
            [
                "--data-dir",
                str(k.root),
                "knowledge",
                "search",
                "--kind",
                "page",
                "--region",
                "虚构甲省",
                "--subject",
                "虚构小微企业",
                "--as-of",
                "2026-06-01",
            ]
        )
    )
    assert [item["id"] for item in cli_resp.data["items"]] == [page_obj]
    assert [sec["section_id"] for sec in cli_resp.data["items"][0]["matched_sections"]] == ["sec-a"]
    assert (k.root / "database.sqlite3").read_bytes() == before


def test_wiki_search_rejects_cross_section_cross_item_and_uncited_text_mentions(kb):
    k, r = kb
    v_region_only = _publish_item(
        k,
        r,
        title="甲省2025条款",
        statement="仅甲省在2025年适用。",
        regions=["虚构甲省"],
        subjects=["其他主体"],
        valid_from="2025-01-01",
        valid_to="2025-12-31",
        valid_to_kind="specified",
        applicability_verified=True,
    )
    v_subject_only = _publish_item(
        k,
        r,
        title="甲企业2026条款",
        statement="仅其他地区甲企业在2026年适用。",
        regions=["其他地区"],
        subjects=["虚构甲企业"],
        valid_from="2026-01-01",
        valid_to="2026-12-31",
        valid_to_kind="specified",
        applicability_verified=True,
    )
    v_untagged = _publish_item(
        k,
        r,
        title="无地区主体标签条款",
        statement="通用核对条款。",
        regions=[],
        subjects=[],
        valid_from="2025-01-01",
        valid_to="2026-12-31",
        valid_to_kind="specified",
        applicability_verified=False,
    )
    page_ver = _publish_page(
        k,
        title="综合优惠汇总",
        sections=[
            {
                "section_id": "sec-mixed",
                "title": "混合引用节",
                "text": "同时引用两条不同口径知识的小微说明。",
                "knowledge_versions": [v_region_only, v_subject_only],
            },
            {
                "section_id": "sec-text-only",
                "title": "虚构戊省虚构戊企业专栏",
                "text": "正文提及虚构戊省与虚构戊企业研发加计，但引用知识未标注该地区主体。",
                "knowledge_versions": [v_untagged],
            },
            {
                "section_id": "sec-rd",
                "title": "研发加计专节",
                "text": "研发加计扣除仅对应另一主体的2026年规则。",
                "knowledge_versions": [v_subject_only],
            },
        ],
    )
    page_obj = k.version(page_ver)["object_id"]

    # 反例 1：同章节内两条不同知识分别满足 region 和 subject，不得拼凑命中
    assert not k.search("", kind="page", region="虚构甲省", subject="虚构甲企业")["items"]
    # 反例 2：同章节内 region 与 as_of 分布在不同知识上，不得拼凑命中
    assert not k.search("", kind="page", region="虚构甲省", as_of="2026-06-01")["items"]
    assert not k.search("", kind="page", subject="虚构甲企业", as_of="2025-06-01")["items"]
    # 正例对照：同一证据 v_region_only 同时满足 region 与 as_of=2025-06-01，且只列出 v_region_only
    same_ev = k.search("", kind="page", region="虚构甲省", as_of="2025-06-01")["items"]
    assert [item["id"] for item in same_ev] == [page_obj]
    assert same_ev[0]["matched_sections"][0]["knowledge_versions"] == [v_region_only]

    # 反例 3：仅正文/标题提及地区或主体，但引用知识无标签，不得命中
    assert not k.search("虚构戊省", kind="page", region="虚构戊省")["items"]
    assert not k.search("虚构戊企业", kind="page", subject="虚构戊企业")["items"]

    # 反例 4：未人工核验日期不得匹配 as_of
    assert not k.search("无地区主体标签", kind="page", as_of="2026-06-01")["items"]

    # 反例 5：检索词“研发”与地区“虚构甲省”不在同一章节/证据成立，不得跨章节拼凑
    assert not k.search("研发", kind="page", region="虚构甲省")["items"]
    # 正例对照：“研发”与“虚构甲企业”在 sec-rd 同一章节成立
    rd_hit = k.search("研发", kind="page", subject="虚构甲企业")["items"]
    assert [item["id"] for item in rd_hit] == [page_obj]
    assert [sec["section_id"] for sec in rd_hit[0]["matched_sections"]] == ["sec-rd"]


def test_wiki_search_respects_limited_gate_and_frozen_version_snapshot(kb):
    k, r = kb
    v1 = _publish_item(
        k,
        r,
        title="旧版地区知识",
        statement="旧版适用甲省。",
        regions=["虚构旧省"],
        subjects=["虚构企业"],
    )
    page_ver = _publish_page(
        k,
        title="旧版引用专题",
        sections=[
            {
                "section_id": "sec-old",
                "title": "旧版章节",
                "text": "引用旧版知识。",
                "knowledge_versions": [v1],
            }
        ],
    )
    page_obj = k.version(page_ver)["object_id"]

    # 知识对象发布新版本并添加新地区，但 Wiki 页面未修订仍冻结引用 v1
    item_obj = k.object(k.version(v1)["object_id"])
    new_content = dict(k.version(v1)["content"])
    new_content["regions"] = ["虚构新省"]
    v2 = k.edit(item_obj["id"], new_content, item_obj["edit_revision"], title="新版地区知识")[
        "version_id"
    ]
    approve(k, v2)

    assert k.dependency(page_ver) == "needs_review"
    # 默认检索不泄漏受限页面
    assert not k.search("旧版", kind="page", region="虚构旧省")["items"]
    # 包含受限时仍按页面真正冻结引用的 v1 匹配，不读取未引用的 v2 标签
    assert not k.search("旧版", kind="page", region="虚构新省", include_limited=True)["items"]
    limited = k.search("旧版", kind="page", region="虚构旧省", include_limited=True)["items"]
    assert [item["id"] for item in limited] == [page_obj]
    assert limited[0]["dependency_state"] == "needs_review"
    assert [sec["section_id"] for sec in limited[0]["matched_sections"]] == ["sec-old"]


# ---------------------------------------------------------------------------
# P1-12: 首次启用闭环（first_published）
# ---------------------------------------------------------------------------


def test_first_published_closure_audit_and_idempotency(kb, tmp_path):
    k, _ = kb
    k.scan()
    impact = next(i for i in k.listing("impacts") if i["reason"] == "unclaimed_material")
    assert impact["state"] == "pending"

    claimed = _resolve_impact(k, impact["id"], "create_job")
    job = claimed["job"]
    assert k.row("kw_impacts", impact["id"])["state"] == "claimed"

    ver = k.submit(result_for(k, job, title="新资料首次启用知识"))["versions"][0]
    approve(k, ver)
    obj_id = k.version(ver)["object_id"]
    k.scan()
    assert k.detail(obj_id)["formally_available"]
    assert k.row("kw_impacts", impact["id"])["state"] == "claimed"

    # 不能用 revision_published 或 no_impact 替代
    with pytest.raises(KnowledgeError):
        _resolve_impact(k, impact["id"], "revision_published")
    with pytest.raises(KnowledgeError):
        _resolve_impact(k, impact["id"], "no_impact")
    assert k.row("kw_impacts", impact["id"])["state"] == "claimed"

    # 通过 CLI 显式 first_published 关闭并记录审计
    res_file = tmp_path / "first_published.json"
    res_file.write_text(
        json.dumps(
            {
                "id": impact["id"],
                "topic_id": "cit-conditions",
                "resolution": "first_published",
                "reason": "新资料提取并经人工审核正式启用",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    cli_out = run(
        parser().parse_args(
            ["--data-dir", str(k.root), "knowledge", "impact", "resolve", "--file", str(res_file)]
        )
    )
    first_result = cli_out.data
    assert first_result["state"] == "resolved"
    assert first_result["resolution"] == "first_published"
    assert first_result["version_id"] == ver
    assert first_result["job_id"] == job["id"]
    assert first_result["object_id"] == obj_id

    row = k.row("kw_impacts", impact["id"])
    assert row["state"] == "resolved"
    assert row["version_id"] == ver

    audits = k.db.execute(
        "SELECT details_json FROM audit WHERE event='impact_first_published_resolved'"
    ).fetchall()
    assert len(audits) == 1
    audit_payload = json.loads(audits[0][0])
    assert audit_payload["impact_id"] == impact["id"]
    assert audit_payload["job_id"] == job["id"]
    assert audit_payload["version_id"] == ver
    assert audit_payload["source_id"] == impact["source_id"]

    # 重复幂等：相同调用返回同样结果且不重复写审计
    second_result = _resolve_impact(k, impact["id"], "first_published")
    assert second_result == first_result
    assert (
        k.db.execute(
            "SELECT COUNT(*) FROM audit WHERE event='impact_first_published_resolved'"
        ).fetchone()[0]
        == 1
    )

    # 已完成后传不同 version_id 冲突，传 no_impact 拒绝
    with pytest.raises(KnowledgeError) as conflict_exc:
        _resolve_impact(k, impact["id"], "first_published", version_id="other-version")
    assert conflict_exc.value.code == "IDEMPOTENCY_CONFLICT"
    with pytest.raises(KnowledgeError):
        _resolve_impact(k, impact["id"], "no_impact")


def test_first_published_supports_human_edited_version_of_claimed_object(kb):
    k, r = kb
    k.scan()
    impact = next(i for i in k.listing("impacts") if i["reason"] == "unclaimed_material")
    job = _resolve_impact(k, impact["id"], "create_job")["job"]
    # 兼容同一认领 job 的显式 retry 新尝试
    retried = k.retry(job["id"])
    assert retried["id"] == job["id"] and retried["attempt_id"] != job["attempt_id"]
    ai_ver = k.submit(result_for(k, retried, title="AI 候选"))["versions"][0]
    obj_id = k.version(ai_ver)["object_id"]
    edited_content = dict(k.version(ai_ver)["content"])
    edited_content.update(
        valid_from="2026-01-01",
        valid_to="2026-12-31",
        valid_to_kind="specified",
        applicability_verified=True,
    )
    human_ver = k.edit(obj_id, edited_content, 0, title="人工完善后正式知识")["version_id"]
    # 即使原 AI 候选被退回，只要同一对象还有未退回人工草稿，也不能用 no_impact 替代
    k.review(ai_ver, "rejected", "改用人工修订草稿", actor="human")
    with pytest.raises(KnowledgeError):
        _resolve_impact(k, impact["id"], "no_impact")
    approve(k, human_ver)

    closed = _resolve_impact(k, impact["id"], "first_published")
    assert closed["state"] == "resolved"
    assert closed["version_id"] == human_ver
    assert k.row("kw_impacts", impact["id"])["version_id"] == human_ver
    assert k.search("人工完善后正式知识", kind="item", as_of="2026-06-01")["items"]
    assert r.record_id in {
        row[0]
        for row in k.db.execute(
            "SELECT target_id FROM kw_dependencies WHERE version_id=? AND kind='record'",
            (human_ver,),
        )
    }


def test_first_published_guards_against_invalid_closure_and_no_impact_substitute(kb):
    k, r = kb
    extra = _add_record(
        k,
        r,
        url="https://www.mof.gov.cn/extra-source",
        title="虚构辅助资料",
        body="虚构辅助资料：提供额外核对内容。",
    )
    k.scan()
    impact = next(
        i
        for i in k.listing("impacts")
        if i["reason"] == "unclaimed_material" and i["source_id"] == r.record_id
    )

    # 反例 1：尚未认领不能直接 first_published
    with pytest.raises(KnowledgeError):
        _resolve_impact(k, impact["id"], "first_published")

    # 反例 2：即使有无关 job 提前启用了同来源知识，未认领或非本次认领 job 都不能顶替
    unrelated_ver = candidate(k, r)
    approve(k, unrelated_ver)
    with pytest.raises(KnowledgeError):
        _resolve_impact(k, impact["id"], "first_published")

    job = _resolve_impact(k, impact["id"], "create_job")["job"]
    # 反例 3：认领 job 未完成时，不能 first_published，也不能用 no_impact 误关闭
    with pytest.raises(KnowledgeError):
        _resolve_impact(k, impact["id"], "first_published")
    with pytest.raises(KnowledgeError):
        _resolve_impact(k, impact["id"], "no_impact")
    # 显式传入无关 job 的正式版本也被拒绝
    with pytest.raises(KnowledgeError):
        _resolve_impact(k, impact["id"], "first_published", version_id=unrelated_ver)

    # 提交产出但尚未人工审核启用
    ver = k.submit(result_for(k, job, title="待审候选"))["versions"][0]
    obj_id = k.version(ver)["object_id"]
    with pytest.raises(KnowledgeError):
        _resolve_impact(k, impact["id"], "first_published")
    # 已有待审产出也不能用 no_impact 替代
    with pytest.raises(KnowledgeError):
        _resolve_impact(k, impact["id"], "no_impact")

    # 仅 AI 预审不能算正式审核
    k.review(ver, "precheck", "AI 预审记录", actor="ai")
    with pytest.raises(KnowledgeError):
        _resolve_impact(k, impact["id"], "first_published")

    # 仅人工审核通过但未 publish 启用
    k.review(ver, "approved", "人工核对通过", actor="human")
    with pytest.raises(KnowledgeError):
        _resolve_impact(k, impact["id"], "first_published")

    # 反例 4：人工编辑移除原资料引用、只引用另一份资料后启用 -> 必须拒绝
    swapped = dict(k.version(ver)["content"])
    swapped["citations"] = [_anchor_for(k, extra)]
    swapped_ver = k.edit(obj_id, swapped, 0, title="替换来源版本")["version_id"]
    approve(k, swapped_ver)
    with pytest.raises(KnowledgeError, match="来源"):
        _resolve_impact(k, impact["id"], "first_published")

    # 恢复对原资料的引用并启用，但随后撤回审核 -> 必须拒绝
    restored = dict(k.version(ver)["content"])
    restored_ver = k.edit(
        obj_id,
        restored,
        k.object(obj_id)["edit_revision"],
        title="恢复原来源版本",
    )["version_id"]
    approve(k, restored_ver)
    k.review(restored_ver, "withdrawn", "临时撤回核对", actor="human")
    with pytest.raises(KnowledgeError):
        _resolve_impact(k, impact["id"], "first_published")

    # 重新人工审核通过但来源资料失效（质量改为 rejected）-> 必须拒绝
    k.review(restored_ver, "approved", "重新人工核对通过", actor="human")
    k.db.execute(
        "UPDATE documents SET quality_state='rejected',record_json=json_set(record_json,'$.quality_state','rejected') WHERE id=?",
        (r.record_id,),
    )
    k.db.commit()
    with pytest.raises(KnowledgeError):
        _resolve_impact(k, impact["id"], "first_published")

    # 恢复来源质量后，正常 first_published 通过
    k.db.execute(
        "UPDATE documents SET quality_state='validated',record_json=json_set(record_json,'$.quality_state','validated') WHERE id=?",
        (r.record_id,),
    )
    k.db.commit()
    closed = _resolve_impact(k, impact["id"], "first_published")
    assert closed["state"] == "resolved"
    assert closed["version_id"] == restored_ver

    # 反例 5：未认领的无关新资料可标记 no_impact，但一旦 dismissed 后不能再 first_published
    extra_impact = next(
        i
        for i in k.listing("impacts")
        if i["reason"] == "unclaimed_material" and i["source_id"] == extra.record_id
    )
    _resolve_impact(k, extra_impact["id"], "no_impact")
    assert k.row("kw_impacts", extra_impact["id"])["state"] == "dismissed"
    with pytest.raises(KnowledgeError):
        _resolve_impact(k, extra_impact["id"], "first_published")

    # 反例 6：已有对象的 source_changed 不能使用 first_published
    changed = r.model_copy(
        deep=True,
        update={"record_id": new_id(), "body_text": "原资料内容发生变化。"},
    )
    task = k.db.execute("SELECT id FROM tasks LIMIT 1").fetchone()[0]
    k.repo.add_document(task, changed)
    k.scan()
    src_impact = next(
        i
        for i in k.listing("impacts")
        if i["reason"] == "source_changed" and i["state"] == "pending"
    )
    with pytest.raises(KnowledgeError):
        _resolve_impact(k, src_impact["id"], "first_published")


def test_claimed_unclaimed_material_can_dismiss_only_after_cancel_or_reject(kb):
    k, r = kb
    k.scan()
    impact = next(i for i in k.listing("impacts") if i["reason"] == "unclaimed_material")
    job = _resolve_impact(k, impact["id"], "create_job")["job"]
    ver = k.submit(result_for(k, job, title="后发现无关的候选"))["versions"][0]
    with pytest.raises(KnowledgeError):
        _resolve_impact(k, impact["id"], "no_impact")
    k.review(ver, "rejected", "经人工核实该资料不属于本专题", actor="human")
    _resolve_impact(k, impact["id"], "no_impact")
    assert k.row("kw_impacts", impact["id"])["state"] == "dismissed"

    # 取消认领任务后：即使另有无关任务启用了同一资料，也不能借本次认领任务闭环；但无产出时允许 no_impact
    extra = _add_record(
        k,
        r,
        url="https://www.mof.gov.cn/cancelled-claim",
        title="虚构取消认领资料",
        body="虚构取消认领正文：用于验证取消任务后不可误用无关任务闭环。",
    )
    k.scan()
    extra_impact = next(
        i
        for i in k.listing("impacts")
        if i["reason"] == "unclaimed_material" and i["source_id"] == extra.record_id
    )
    cancelled_job = _resolve_impact(k, extra_impact["id"], "create_job")["job"]
    k.cancel(cancelled_job["id"])
    other_ver = candidate(k, extra)
    approve(k, other_ver)
    with pytest.raises(KnowledgeError):
        _resolve_impact(k, extra_impact["id"], "first_published")
    with pytest.raises(KnowledgeError):
        _resolve_impact(k, extra_impact["id"], "first_published", version_id=other_ver)
    _resolve_impact(k, extra_impact["id"], "no_impact")
    assert k.row("kw_impacts", extra_impact["id"])["state"] == "dismissed"


# ---------------------------------------------------------------------------
# P1-12: 空预审与覆盖率统计
# ---------------------------------------------------------------------------


def test_empty_precheck_reports_zero_coverage_and_never_supported(kb):
    k, r = kb
    item_ver = candidate(k, r)
    job_id, payload, submitted = _submit_precheck(k, item_ver, checks=[], findings=[])

    # 空预审即使任务运行完成，也必须明确检查覆盖 0，绝不能显示为支持
    job = k.job(job_id)
    assert job["state"] == "completed"
    precheck = submitted["precheck"]
    assert precheck["status"] == "uncovered"
    assert precheck["supported"] is False
    assert precheck["checked_count"] == 0
    assert precheck["covered_statements"] == 0
    assert precheck["fully_covered_statements"] == 0
    assert precheck["total_statements"] == 1
    assert "检查覆盖 0" in precheck["summary"]
    assert "不能视为支持" in precheck["summary"]
    assert job["result"]["precheck"] == precheck

    # 审核记录必须明确写出检查覆盖 0，不能写误导性的“未报告问题”
    review = next(rev for rev in k.listing("reviews") if rev["version_id"] == item_ver)
    assert review["actor"] == "ai"
    assert review["decision"] == "precheck"
    assert "检查覆盖 0" in review["reason"]
    assert "不能视为支持" in review["reason"]
    assert "未报告问题" not in review["reason"]
    assert not k.approved(item_ver)

    # 重复提交幂等
    assert k.submit(payload) == submitted

    # 仅回传 findings、无 checks 的兼容路径：同样检查覆盖 0、非支持，并保留原 findings
    _, _, findings_only = _submit_precheck(k, item_ver, checks=[], findings=["请人工确认例外条款"])
    assert findings_only["precheck"]["status"] == "uncovered"
    assert findings_only["precheck"]["supported"] is False
    assert findings_only["precheck"]["checked_count"] == 0
    latest_review = next(rev for rev in k.listing("reviews") if rev["version_id"] == item_ver)
    assert "检查覆盖 0" in latest_review["reason"]
    assert "请人工确认例外条款" in latest_review["reason"]

    # 部分维度 supported 不能显示为支持
    anchor = _anchor_for(k, r)
    stmt = k.version(item_ver)["content"]["statement"]
    _, _, partial = _submit_precheck(
        k,
        item_ver,
        checks=[
            {
                "statement": stmt,
                "dimension": "support",
                "status": "supported",
                "reason": "仅检查支持维度",
                "citations": [anchor],
            }
        ],
    )
    assert partial["precheck"]["status"] == "partial"
    assert partial["precheck"]["supported"] is False
    assert partial["precheck"]["covered_statements"] == 1
    assert partial["precheck"]["fully_covered_statements"] == 0

    # 四维齐全且全 supported 且无 findings 时才为 AI 预审覆盖支持（仍不代替人工审核）
    full_checks = [
        {
            "statement": stmt,
            "dimension": dim,
            "status": "supported",
            "reason": f"{dim} 维度核对支持",
            "citations": [anchor],
        }
        for dim in ("support", "conditions", "temporal", "authority")
    ]
    _, _, full = _submit_precheck(k, item_ver, checks=full_checks)
    assert full["precheck"]["status"] == "supported"
    assert full["precheck"]["supported"] is True
    assert full["precheck"]["fully_covered_statements"] == 1
    assert not k.approved(item_ver)

    # 四维齐备但仍附带 findings，或存在 insufficient / contradicted，均不得标记为 supported
    _, _, with_findings = _submit_precheck(
        k, item_ver, checks=full_checks, findings=["存在需人工核实的适用边界"]
    )
    assert with_findings["precheck"]["status"] == "needs_review"
    assert with_findings["precheck"]["supported"] is False

    insuff_checks = [
        {**chk, "status": "insufficient", "citations": []}
        if chk["dimension"] == "temporal"
        else chk
        for chk in full_checks
    ]
    _, _, insuff = _submit_precheck(k, item_ver, checks=insuff_checks)
    assert insuff["precheck"]["status"] == "insufficient"
    assert insuff["precheck"]["supported"] is False

    contra_checks = [
        {**chk, "status": "contradicted"} if chk["dimension"] == "conditions" else chk
        for chk in full_checks
    ]
    _, _, contra = _submit_precheck(k, item_ver, checks=contra_checks)
    assert contra["precheck"]["status"] == "contradicted"
    assert contra["precheck"]["supported"] is False

    # 页面多章节空预审统计全部章节分母
    approve(k, item_ver)
    page_ver = _publish_page(
        k,
        title="多章节预审测试",
        sections=[
            {
                "section_id": "s1",
                "title": "章节一",
                "text": "陈述一。",
                "knowledge_versions": [item_ver],
            },
            {
                "section_id": "s2",
                "title": "章节二",
                "text": "陈述二。",
                "knowledge_versions": [item_ver],
            },
        ],
    )
    _, _, page_empty = _submit_precheck(k, page_ver, checks=[], findings=[])
    assert page_empty["precheck"]["status"] == "uncovered"
    assert page_empty["precheck"]["supported"] is False
    assert page_empty["precheck"]["total_statements"] == 2
    assert page_empty["precheck"]["covered_statements"] == 0


def test_legacy_completed_empty_precheck_without_summary_field_is_computed_readonly(kb):
    k, r = kb
    item_ver = candidate(k, r)
    job_id, _, _ = _submit_precheck(k, item_ver, checks=[], findings=[])
    # 模拟升级前旧库中无 precheck 字段的 result_json
    legacy_result = {
        "job_id": job_id,
        "versions": [],
        "findings": [],
        "checks": [],
    }
    k.db.execute(
        "UPDATE kw_jobs SET result_json=? WHERE id=?",
        (json.dumps(legacy_result, ensure_ascii=False), job_id),
    )
    k.db.commit()

    before = (k.root / "database.sqlite3").read_bytes()
    with closing(Repository(k.root, readonly=True)) as ro_repo:
        ro_k = Knowledge(ro_repo)
        loaded_job = ro_k.job(job_id)
        assert loaded_job["result"]["precheck"]["status"] == "uncovered"
        assert loaded_job["result"]["precheck"]["supported"] is False
        assert loaded_job["result"]["precheck"]["checked_count"] == 0
        assert loaded_job["result"]["precheck"]["total_statements"] == 1
        listed = next(j for j in ro_k.listing("jobs") if j["id"] == job_id)
        assert listed["result"]["precheck"]["status"] == "uncovered"
    assert (k.root / "database.sqlite3").read_bytes() == before


# ---------------------------------------------------------------------------
# 浏览器端到端验证：章节结果展示 / 影响区首次启用操作 / 空预审覆盖展示
# ---------------------------------------------------------------------------


@pytest.mark.skipif(os.environ.get("FTR_WEB_BROWSER") != "1", reason="需要完整 Chromium 模式")
@pytest.mark.parametrize("width", [1440, 390])
def test_browser_wiki_section_filter_first_published_and_empty_precheck(kb, width):
    import uvicorn
    from playwright.sync_api import expect, sync_playwright

    from ftr.web.app import create_app
    from ftr.web.management import ManagementSession
    from ftr.worker import stop_owned

    k, r = kb
    # 1. 新资料先 scan 留下 unclaimed_material，并走认领 -> 提取 -> 审核 -> 启用，待界面点首次启用
    extra = _add_record(
        k,
        r,
        url="https://www.mof.gov.cn/browser-first-publish",
        title="虚构浏览器首次启用资料",
        body="虚构浏览器首次启用正文：满足条件适用甲省优惠。",
    )
    k.scan()
    impact = next(
        i
        for i in k.listing("impacts")
        if i["reason"] == "unclaimed_material" and i["source_id"] == extra.record_id
    )
    claim_job = _resolve_impact(k, impact["id"], "create_job")["job"]
    extracted_res = result_for(k, claim_job, title="虚构甲省浏览器知识")
    extracted_res["outputs"][0]["content"].update(
        regions=["虚构甲省"],
        subjects=["虚构浏览器企业"],
        citations=[_anchor_for(k, extra)],
    )
    extracted_ver = k.submit(extracted_res)["versions"][0]
    approve(k, extracted_ver)

    # 2. 发布多章节 Wiki 页面用于浏览器章节筛选与命中理由展示
    other_ver = _publish_item(
        k,
        r,
        title="虚构乙省知识",
        statement="仅乙省适用。",
        regions=["虚构乙省"],
        subjects=["虚构乙企业"],
    )
    page_ver = _publish_page(
        k,
        title="虚构浏览器地区专题",
        sections=[
            {
                "section_id": "sec-jia",
                "title": "甲省适用规则",
                "text": "仅甲省浏览器企业满足条件时适用。",
                "knowledge_versions": [extracted_ver],
            },
            {
                "section_id": "sec-yi",
                "title": "乙省适用规则",
                "text": "仅乙省企业适用。",
                "knowledge_versions": [other_ver],
            },
        ],
    )
    page_obj = k.version(page_ver)["object_id"]

    # 3. 提交一个空预审任务用于浏览器覆盖 0 展示
    empty_job_id, _, _ = _submit_precheck(k, extracted_ver, checks=[], findings=[])

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    settings = RuntimeSettings(
        data_dir=k.root, web=WebSettings(port=port), update_check={"enabled": False}
    )
    session = ManagementSession()
    token = session.issue()
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(k.root, management_session=session, runtime_settings=settings),
            host="127.0.0.1",
            port=port,
            log_level="error",
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    def wait(fn):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            value = fn()
            if value:
                return value
            time.sleep(0.05)
        pytest.fail("后台流程未完成")

    try:
        wait(lambda: server.started)
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": width, "height": 1000})
            errors = []
            page.on("pageerror", lambda err: errors.append(str(err)))
            page.goto(f"http://127.0.0.1:{port}/#manage-token=" + token)
            expect(page.locator("#management-mode")).to_contain_text("本机管理")
            page.get_by_role("link", name="知识与 Wiki", exact=True).click()
            expect(page.locator("#wiki-mode")).to_contain_text("本机管理")

            # A. Wiki 章节地区/主体筛选展示匹配章节与命中理由
            page.locator('#wiki-search [name="q"]').fill("虚构")
            page.locator('#wiki-search [name="kind"]').select_option("page")
            page.locator('#wiki-search [name="region"]').fill("虚构甲省")
            page.locator('#wiki-search [name="subject"]').fill("虚构浏览器企业")
            page.get_by_role("button", name="搜索", exact=True).click()
            expect(page.locator(f'#wiki-list [data-object="{page_obj}"]')).to_be_visible()
            expect(page.locator("#wiki-list")).to_contain_text("甲省适用规则")
            expect(page.locator("#wiki-list")).to_contain_text("虚构甲省")
            expect(page.locator("#wiki-list")).not_to_contain_text("乙省适用规则")

            # B. 空预审任务列表与详情显示检查覆盖 0，不显示为支持
            page.get_by_role("button", name="加工任务", exact=True).click()
            expect(page.locator("#wiki-list")).to_contain_text("检查覆盖 0")
            page.locator(f'[data-job="{empty_job_id}"]').click()
            expect(page.locator('[data-precheck-status="uncovered"]')).to_be_visible()
            expect(page.locator("#wiki-detail")).to_contain_text("检查覆盖 0")
            expect(page.locator("#wiki-detail")).to_contain_text("不能视为支持")

            # C. 待处理变化区：新资料显式“确认首次启用”闭环
            page.get_by_role("button", name="待处理变化", exact=True).click()
            page.locator(f'[data-impact="{impact["id"]}"]').click()
            expect(page.locator(f'[data-first-published="{impact["id"]}"]')).to_be_visible()
            page.locator("#wiki-impact-reason").fill("浏览器核实新资料首次启用完成")
            page.locator(f'[data-first-published="{impact["id"]}"]').click()
            wait(lambda: k.row("kw_impacts", impact["id"])["state"] == "resolved")
            assert k.row("kw_impacts", impact["id"])["version_id"] == extracted_ver

            assert not errors
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            browser.close()
    finally:
        stop_owned(k.root)
        server.should_exit = True
        thread.join(5)
