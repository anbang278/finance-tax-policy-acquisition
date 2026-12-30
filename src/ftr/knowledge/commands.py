"""Fixed, validated operations shared by CLI and the protected command worker."""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from ftr.knowledge.contracts import DomainImport
from ftr.knowledge.models import (
    EditRequest,
    JobRequest,
    KnowledgeError,
    PublishRequest,
    ReviewRequest,
    StrictModel,
)
from ftr.knowledge.processing import read_blob
from ftr.knowledge.service import Knowledge


class Empty(StrictModel):
    pass


class Identity(StrictModel):
    id: str


class Start(Identity):
    executor: Literal["host", "api"] = "host"


class Blob(StrictModel):
    blob_id: str = Field(pattern=r"^[a-f0-9]{64}$")


class Impact(Identity):
    topic_id: str
    resolution: Literal["create_job", "no_impact", "revision_published", "first_published"] = (
        "create_job"
    )
    reason: str = Field(min_length=1)
    version_id: str | None = None


class Batch(StrictModel):
    operations: list[dict] = Field(min_length=1, max_length=100)


ReviewState = Literal["draft", "approved", "rejected", "withdrawn"]


class BatchReviewArguments(ReviewRequest):
    expected_object_id: str | None = None
    expected_current: str | None = None
    expected_revision: int | None = Field(default=None, ge=0, strict=True)
    expected_title: str | None = None
    expected_review_state: ReviewState | None = None
    expected_current_review_state: ReviewState | None = None


class BatchPublishArguments(PublishRequest):
    expected_object_id: str | None = None
    expected_title: str | None = None
    expected_review_state: ReviewState | None = None
    expected_current_review_state: ReviewState | None = None


def _parse_batch_operation(value: dict) -> tuple[str, dict, set[str]]:
    child = Operation.model_validate(value)
    if child.operation not in ("review", "publish"):
        raise KnowledgeError("OPERATION_INVALID", "批量仅支持逐项人工审核或正式启用/发布")
    parsed: BatchReviewArguments | BatchPublishArguments = (
        BatchReviewArguments.model_validate(child.arguments)
        if child.operation == "review"
        else BatchPublishArguments.model_validate(child.arguments)
    )
    return child.operation, parsed.model_dump(mode="json"), set(parsed.model_fields_set)


def _verify_batch_target(k: Knowledge, args: dict, fields_set: set[str]) -> None:
    version = k.version(args["version_id"])
    obj = k.object(version["object_id"])
    if args.get("expected_object_id") is not None and obj["id"] != args["expected_object_id"]:
        raise KnowledgeError("EDIT_CONFLICT", "批量目标对象与版本不匹配，请刷新重新核对")
    latest = k.db.execute(
        "SELECT id FROM kw_versions WHERE object_id=? ORDER BY rowid DESC LIMIT 1",
        (obj["id"],),
    ).fetchone()
    if not latest or latest[0] != version["id"]:
        raise KnowledgeError(
            "EDIT_CONFLICT", "批量目标版本已过期，该对象已有更新候选版本，请刷新重新核对"
        )
    if args.get("expected_title") is not None and version["title"] != args["expected_title"]:
        raise KnowledgeError("EDIT_CONFLICT", "批量目标标题已变化，请刷新重新核对")
    if "expected_current" in fields_set and obj["current_version"] != args["expected_current"]:
        raise KnowledgeError("EDIT_CONFLICT", "对象正式版本已变化，请刷新重新核对")
    if (
        args.get("expected_revision") is not None
        and obj["edit_revision"] != args["expected_revision"]
    ):
        raise KnowledgeError("EDIT_CONFLICT", "对象修订基线已变化，请刷新重新核对")
    if (
        args.get("expected_review_state") is not None
        and k.human_review_state(version["id"]) != args["expected_review_state"]
    ):
        raise KnowledgeError("EDIT_CONFLICT", "批量目标审核状态已变化，请刷新重新核对")
    if "expected_current_review_state" in fields_set and k.human_review_state(
        obj["current_version"]
    ) != args.get("expected_current_review_state"):
        raise KnowledgeError("EDIT_CONFLICT", "对象正式版本审核状态已变化，请刷新重新核对")


CONTRACTS = {
    "seed": Empty,
    "batch": Batch,
    "domain.import": DomainImport,
    "index.rebuild": Empty,
    "index.refresh": Identity,
    "job.create": JobRequest,
    "job.start": Start,
    "job.retry": Identity,
    "job.cancel": Identity,
    "job.submit": Blob,
    "object.edit": EditRequest,
    "review": ReviewRequest,
    "publish": PublishRequest,
    "impact.scan": Empty,
    "impact.resolve": Impact,
}


class Operation(StrictModel):
    operation: str
    arguments: dict = Field(default_factory=dict)

    def checked(self):
        if self.operation not in CONTRACTS:
            raise KnowledgeError("OPERATION_INVALID", "操作类型未登记")
        dumped = CONTRACTS[self.operation].model_validate(self.arguments).model_dump(mode="json")
        if self.operation == "batch":
            for value in dumped["operations"]:
                _parse_batch_operation(value)
        return dumped


def dispatch(repo, payload, settings, prepared_index=None):
    op = Operation.model_validate(payload)
    a = op.checked()
    k = Knowledge(repo)
    name = op.operation
    if name == "batch":
        results = []
        for index, value in enumerate(a["operations"]):
            op_name, child_args, fields_set = _parse_batch_operation(value)
            sp = "batch_" + str(index)
            repo.db.execute("SAVEPOINT " + sp)
            try:
                _verify_batch_target(k, child_args, fields_set)
                if op_name == "review":
                    result = k.review(
                        child_args["version_id"],
                        child_args["decision"],
                        child_args["reason"],
                        actor="human",
                    )
                else:
                    result = k.publish(
                        child_args["version_id"],
                        child_args["expected_revision"],
                        child_args["expected_current"],
                    )
                repo.db.execute("RELEASE " + sp)
                results.append({"index": index, "status": "APPLIED", "result": result})
            except ValueError as exc:
                repo.db.execute("ROLLBACK TO " + sp)
                repo.db.execute("RELEASE " + sp)
                results.append(
                    {
                        "index": index,
                        "status": "FAILED",
                        "code": getattr(exc, "code", "INVALID"),
                        "message": str(exc),
                    }
                )
        return {"results": results}
    if name == "seed":
        return k.seed()
    if name == "domain.import":
        return k.import_domains(a)
    if name == "index.rebuild":
        return k.reindex(prepared_index)
    if name == "index.refresh":
        from ftr.knowledge.indexing import fingerprint
        from ftr.models import DecisionRequest, DocumentRecord, digest

        value = prepared_index
        if not value:
            raise KnowledgeError("INDEX_REQUIRED", "请通过 CLI 或后台队列准备重解析")
        original = repo.get_document(value["original_id"])
        latest = repo.db.execute(
            "SELECT id FROM documents WHERE source_id=? AND canonical_url=? ORDER BY source_version DESC,extraction_version DESC LIMIT 1",
            (original.source_id, original.canonical_url),
        ).fetchone()[0]
        if (
            latest != value["original_id"]
            or fingerprint(original.model_dump(mode="json")) != value["fingerprint"]
        ):
            raise KnowledgeError("INPUT_STALE", "原资料已变化；请重新准备")
        record = DocumentRecord.model_validate(value["record"])
        task = repo.db.execute(
            "SELECT task_id FROM documents WHERE id=?", (value["original_id"],)
        ).fetchone()[0]
        rid, _ = repo.add_document(task, record, base_record_id=value["original_id"])
        raw = repo.db.execute("SELECT record_json FROM documents WHERE id=?", (rid,)).fetchone()[0]
        repo.add_decision(
            DecisionRequest(
                task_id=task,
                record_id=rid,
                input_digest=digest(raw.encode()),
                excerpt=record.body_text[:1500],
                evidence_id=record.evidence_id,
            )
        )
        return {"record_id": rid, "quality_state": "collected", "needs_review": True}
    if name == "job.create":
        return k.create_job(a.pop("job_type"), a.pop("topic_id"), a.pop("records"), **a)
    if name == "job.start":
        return k.start(a["id"], a["executor"], settings.processing.model_dump(mode="json"))
    if name == "job.retry":
        return k.retry(a["id"])
    if name == "job.cancel":
        return k.cancel(a["id"])
    if name == "job.submit":
        value = read_blob(k.root, a["blob_id"])
        result = k.submit(value)
        attempt = value["attempt_id"]
        import json
        import re

        if re.fullmatch("[a-f0-9]{32}", attempt):
            receipt = k.root / "processing_receipts" / (attempt + ".json")
            if receipt.is_file() and not receipt.is_symlink() and not receipt.parent.is_symlink():
                data = json.loads(receipt.read_text(encoding="utf-8"))
                if data["blob_id"] == a["blob_id"]:
                    repo.db.execute(
                        "UPDATE kw_attempts SET usage_json=? WHERE id=?",
                        (json.dumps(data.get("usage")), attempt),
                    )
        return result
    if name == "object.edit":
        return k.edit(a["object_id"], a["content"], a["expected_revision"], title=a["title"])
    if name == "review":
        return k.review(a["version_id"], a["decision"], a["reason"], actor="human")
    if name == "publish":
        return k.publish(a["version_id"], a["expected_revision"], a["expected_current"])
    if name == "impact.scan":
        return k.scan()
    if name == "impact.resolve":
        import json

        from ftr.knowledge.indexing import content_anchors
        from ftr.knowledge.service import now

        impact = k.row("kw_impacts", a["id"])
        data = json.loads(impact["data_json"])
        if impact["state"] not in ("pending", "claimed"):
            if impact["state"] == "resolved":
                if a["resolution"] == "first_published":
                    if data.get("resolution") != "first_published":
                        raise KnowledgeError("RESOLUTION_INVALID", "该变化并非首次启用闭环")
                    recorded_version = data.get("version_id") or impact["version_id"]
                    if a["version_id"] and a["version_id"] != recorded_version:
                        raise KnowledgeError(
                            "IDEMPOTENCY_CONFLICT", "该新资料变化已由其他正式版本完成首次启用确认"
                        )
                    return {
                        "state": "resolved",
                        "resolution": "first_published",
                        "impact_id": a["id"],
                        "job_id": data.get("job_id"),
                        "object_id": data.get("object_id"),
                        "version_id": recorded_version,
                    }
                if a["resolution"] == "no_impact":
                    raise KnowledgeError(
                        "RESOLUTION_INVALID", "该变化已完成正式启用或修订闭环，不能改为无影响"
                    )
                if (
                    a["resolution"] == "revision_published"
                    and data.get("resolution") == "first_published"
                ):
                    raise KnowledgeError(
                        "RESOLUTION_INVALID", "该变化已完成首次启用闭环，不能按修订关闭"
                    )
            elif impact["state"] == "dismissed" and a["resolution"] in (
                "first_published",
                "revision_published",
            ):
                raise KnowledgeError(
                    "RESOLUTION_INVALID", "该变化已记录为无影响，不能确认启用或修订"
                )
            return {"state": impact["state"]}
        if impact["state"] == "claimed" and a["resolution"] == "create_job":
            return {"state": impact["state"]}
        if a["resolution"] == "first_published":
            if impact["reason"] != "unclaimed_material" or impact["version_id"] is not None:
                raise KnowledgeError("RESOLUTION_INVALID", "仅未认领的新资料变化支持首次启用确认")
            job_id = data.get("job_id")
            if impact["state"] != "claimed" or not job_id:
                raise KnowledgeError(
                    "RESOLUTION_INVALID", "新资料须先认领建立加工任务，不能直接确认首次启用"
                )
            try:
                claimed_job = k.job(job_id)
            except KnowledgeError as exc:
                raise KnowledgeError("RESOLUTION_INVALID", "本次认领的加工任务不存在") from exc
            if claimed_job["job_type"] != "extract" or claimed_job["package"].get("baseline"):
                raise KnowledgeError("RESOLUTION_INVALID", "本次认领任务不是新资料首次提取任务")
            if claimed_job["state"] != "completed":
                raise KnowledgeError("RESOLUTION_INVALID", "本次认领任务尚未完成，不能确认首次启用")
            frozen_records = set(claimed_job["package"]["request"].get("records", []))
            frozen_sources = {s["record_id"] for s in claimed_job["package"].get("sources", [])}
            if (
                impact["source_id"] not in frozen_records
                or impact["source_id"] not in frozen_sources
            ):
                raise KnowledgeError("RESOLUTION_INVALID", "本次认领任务输入不包含该新资料来源")
            accepted_sub = repo.db.execute(
                "SELECT result_json FROM kw_submissions WHERE job_id=? AND attempt_id=? AND accepted=1 ORDER BY id DESC LIMIT 1",
                (job_id, claimed_job["attempt_id"]),
            ).fetchone()
            produced = (claimed_job.get("result") or {}).get("versions") or []
            if not accepted_sub or not produced:
                raise KnowledgeError("RESOLUTION_INVALID", "本次认领任务尚无已接受的产出版本")
            accepted_versions = json.loads(accepted_sub[0]).get("versions") or []
            if not all(vid in accepted_versions for vid in produced):
                raise KnowledgeError("RESOLUTION_INVALID", "本次认领任务产出版本与已接受提交不一致")
            if not repo.db.execute(
                "SELECT 1 FROM documents WHERE id=?", (impact["source_id"],)
            ).fetchone():
                raise KnowledgeError("RESOLUTION_INVALID", "新资料来源不存在")
            if k.source_state(impact["source_id"]) != "checked":
                raise KnowledgeError("RESOLUTION_INVALID", "新资料来源当前不可用或已发生变化")
            published_candidates = []
            seen_objects = set()
            for vid in produced:
                prod_v = k.version(vid)
                obj = k.object(prod_v["object_id"])
                if obj["kind"] != "item" or obj["id"] in seen_objects:
                    continue
                seen_objects.add(obj["id"])
                current = obj["current_version"]
                if not current:
                    continue
                prod_rowid = repo.db.execute(
                    "SELECT rowid FROM kw_versions WHERE id=?", (vid,)
                ).fetchone()[0]
                cur_rowid = repo.db.execute(
                    "SELECT rowid FROM kw_versions WHERE id=?", (current,)
                ).fetchone()[0]
                has_pub = repo.db.execute(
                    "SELECT 1 FROM kw_publications WHERE object_id=? AND version_id=?",
                    (obj["id"], current),
                ).fetchone()
                if cur_rowid >= prod_rowid and has_pub:
                    published_candidates.append((obj, current))
            if a["version_id"]:
                published_candidates = [
                    pair for pair in published_candidates if pair[1] == a["version_id"]
                ]
                if not published_candidates:
                    raise KnowledgeError(
                        "RESOLUTION_INVALID", "指定版本不属于本次认领任务产出的当前正式版本"
                    )
            if not published_candidates:
                raise KnowledgeError("RESOLUTION_INVALID", "本次认领任务产出的知识尚未正式启用")
            verified = []
            failure_reason = "需要可用且已通过人工正式审核的启用版本"
            for obj, current in published_candidates:
                cur_v = k.version(current)
                human_review = repo.db.execute(
                    "SELECT decision, content_digest, dependency_digest FROM kw_reviews WHERE version_id=? AND actor='human' ORDER BY rowid DESC LIMIT 1",
                    (current,),
                ).fetchone()
                if not human_review or human_review[0] != "approved":
                    failure_reason = "当前启用版本未通过有效的人工正式审核"
                    continue
                if human_review[1] != cur_v["content_digest"] or human_review[2] != k.dep_digest(
                    current
                ):
                    failure_reason = "当前启用版本的人工审核摘要或依赖已变化"
                    continue
                if k.dependency(current) != "checked":
                    failure_reason = "当前启用版本的依赖受限或待核查"
                    continue
                has_dep = repo.db.execute(
                    "SELECT 1 FROM kw_dependencies WHERE version_id=? AND kind='record' AND target_id=?",
                    (current, impact["source_id"]),
                ).fetchone()
                anchor_records = {
                    anchor["record_id"] for anchor in content_anchors(cur_v["content"])
                }
                if not has_dep or impact["source_id"] not in anchor_records:
                    failure_reason = "当前启用版本尚未引用本次新资料来源"
                    continue
                verified.append((obj["id"], current))
            if not verified:
                raise KnowledgeError("RESOLUTION_INVALID", failure_reason)
            resolved_object_id, resolved_version = verified[0]
            published_versions = [vid for _, vid in verified]
            data.update(
                resolution="first_published",
                reason=a["reason"],
                job_id=job_id,
                object_id=resolved_object_id,
                version_id=resolved_version,
                published_versions=published_versions,
                resolved_at=now(),
            )
            repo.db.execute(
                "UPDATE kw_impacts SET state='resolved',version_id=?,data_json=? WHERE id=?",
                (resolved_version, json.dumps(data, ensure_ascii=False), a["id"]),
            )
            repo.audit(
                None,
                "impact_first_published_resolved",
                {
                    "impact_id": a["id"],
                    "source_id": impact["source_id"],
                    "job_id": job_id,
                    "object_id": resolved_object_id,
                    "version_id": resolved_version,
                    "published_versions": published_versions,
                    "reason": a["reason"],
                },
            )
            return {
                "state": "resolved",
                "resolution": "first_published",
                "impact_id": a["id"],
                "job_id": job_id,
                "object_id": resolved_object_id,
                "version_id": resolved_version,
            }
        if a["resolution"] == "revision_published":
            if not impact["version_id"]:
                raise KnowledgeError("RESOLUTION_INVALID", "此变化尚未关联已修订对象")
            previous = k.version(impact["version_id"])
            current = k.object(previous["object_id"])["current_version"]
            if (
                not current
                or current == previous["id"]
                or not k.approved(current)
                or k.dependency(current) != "checked"
            ):
                raise KnowledgeError("RESOLUTION_INVALID", "需要可用且已审核发布的新版本")
            source_is_record = repo.db.execute(
                "SELECT 1 FROM documents WHERE id=?", (impact["source_id"],)
            ).fetchone()
            if source_is_record:
                sources = {
                    row[0]
                    for row in repo.db.execute(
                        "WITH RECURSIVE linked(id) AS (SELECT ? UNION SELECT d.target_id FROM kw_dependencies d JOIN linked ON d.version_id=linked.id WHERE d.kind='knowledge') "
                        "SELECT target_id FROM kw_dependencies WHERE kind='record' AND version_id IN (SELECT id FROM linked)",
                        (current,),
                    )
                }
                if impact["source_id"] not in sources:
                    raise KnowledgeError("RESOLUTION_INVALID", "新版本尚未引用本次变化来源")
            repo.db.execute("UPDATE kw_impacts SET state='resolved' WHERE id=?", (a["id"],))
            repo.audit(
                None,
                "impact_revision_resolved",
                {"impact_id": a["id"], "version_id": current, "reason": a["reason"]},
            )
            return {"state": "resolved", "version_id": current}
        if (
            a["resolution"] == "no_impact"
            and impact["reason"] == "unclaimed_material"
            and impact["state"] == "claimed"
        ):
            claimed_job_id = data.get("job_id")
            if claimed_job_id:
                claimed_job = k.job(claimed_job_id)
                if claimed_job["state"] in (
                    "queued",
                    "api_queued",
                    "awaiting_result",
                    "running",
                    "uncertain",
                ):
                    raise KnowledgeError(
                        "RESOLUTION_INVALID",
                        "本次认领任务尚未结束，不能以无影响关闭；请完成首次启用或先取消任务",
                    )
                produced = (claimed_job.get("result") or {}).get("versions") or []
                for vid in produced:
                    obj = k.object(k.version(vid)["object_id"])
                    if obj["current_version"]:
                        raise KnowledgeError(
                            "RESOLUTION_INVALID",
                            "本次认领任务已产出正式启用知识，请使用 first_published 确认首次启用，不能以无影响替代",
                        )
                    check_versions = [vid]
                    if obj["draft_head"] and obj["draft_head"] not in check_versions:
                        check_versions.append(obj["draft_head"])
                    for check_vid in check_versions:
                        review_row = repo.db.execute(
                            "SELECT decision FROM kw_reviews WHERE version_id=? AND actor='human' ORDER BY rowid DESC LIMIT 1",
                            (check_vid,),
                        ).fetchone()
                        if not review_row or review_row[0] not in ("rejected", "withdrawn"):
                            raise KnowledgeError(
                                "RESOLUTION_INVALID",
                                "本次认领任务已产出待审核或已审核知识，不能直接用无影响替代；请完成首次启用或先人工退回候选",
                            )
        job = None
        if a["resolution"] == "create_job":
            if impact["version_id"]:
                v = k.version(impact["version_id"])
                o = k.object(v["object_id"])
                if o["kind"] == "page":
                    versions = []
                    for s in v["content"]["sections"]:
                        for vid in s["knowledge_versions"]:
                            current = k.object(k.version(vid)["object_id"])["current_version"]
                            if current and current not in versions:
                                versions.append(current)
                    job = k.create_job(
                        "revise", a["topic_id"], [], knowledge_versions=versions, object_id=o["id"]
                    )
                else:
                    refs = [
                        d[0]
                        for d in repo.db.execute(
                            "SELECT target_id FROM kw_dependencies WHERE version_id=? AND kind='record'",
                            (v["id"],),
                        )
                    ]
                    latest = [
                        repo.db.execute(
                            "SELECT id FROM documents WHERE source_id=? AND canonical_url=? ORDER BY source_version DESC,extraction_version DESC LIMIT 1",
                            (repo.get_document(r).source_id, repo.get_document(r).canonical_url),
                        ).fetchone()[0]
                        for r in refs
                    ]
                    if impact["reason"] == "legal_relation_candidate":
                        latest.append(impact["source_id"])
                    latest = list(dict.fromkeys(latest))
                    job = k.create_job("extract", a["topic_id"], latest, object_id=o["id"])
            else:
                job = k.create_job("extract", a["topic_id"], [impact["source_id"]])

        data["reason"] = a["reason"]
        if job:
            data["job_id"] = job["id"]
        else:
            data.setdefault("job_id", None)
        repo.db.execute(
            "UPDATE kw_impacts SET state=?,data_json=? WHERE id=?",
            ("claimed" if job else "dismissed", json.dumps(data, ensure_ascii=False), a["id"]),
        )
        return {"impact_id": a["id"], "job": job}
    raise KnowledgeError("OPERATION_INVALID", "未知操作")


def record_rejection(repo, payload, error):
    """Persist rejected identities after the enclosing command transaction rolls back."""
    from ftr.knowledge.indexing import encoded
    from ftr.knowledge.models import ProcessingResult
    from ftr.knowledge.service import now

    if payload.get("operation") != "job.submit":
        return
    try:
        raw = read_blob(repo.path.parent, payload["arguments"]["blob_id"])
        value = ProcessingResult.model_validate(raw)
    except (ValueError, KeyError, OSError):
        return
    if not repo.db.execute("SELECT 1 FROM kw_jobs WHERE id=?", (value.job_id,)).fetchone():
        return
    from ftr.knowledge.service import result_digests

    digest = result_digests(value)[0]
    repo.db.execute(
        "INSERT OR IGNORE INTO kw_submissions(job_id,attempt_id,submission_key,result_digest,accepted,result_json,created_at) VALUES(?,?,?,?,0,?,?)",
        (
            value.job_id,
            value.attempt_id,
            value.submission_key,
            digest,
            encoded(
                {
                    "code": getattr(error, "code", "INVALID_RESULT"),
                    "message": "回传校验失败；修正后使用新提交键",
                }
            ),
            now(),
        ),
    )
    if getattr(error, "code", None) in ("EDIT_CONFLICT", "INPUT_STALE"):
        repo.db.execute(
            "UPDATE kw_jobs SET state='stale' WHERE id=? AND attempt_id=? AND state NOT IN ('completed','cancelled')",
            (value.job_id, value.attempt_id),
        )
