from __future__ import annotations

import json
from contextlib import closing

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from ftr.knowledge.models import KnowledgeError
from ftr.knowledge.processing import MAX_RESULT_BYTES, put_blob
from ftr.knowledge.service import Knowledge
from ftr.repository import Repository


def install(app, root, authorize):
    @app.exception_handler(KnowledgeError)
    async def knowledge_error(_request, exc):
        return JSONResponse(
            {"error": {"code": exc.code, "message": str(exc)}},
            status_code=404
            if exc.code == "NOT_FOUND"
            else 409
            if exc.code in ("EDIT_CONFLICT", "INPUT_STALE", "IDEMPOTENCY_CONFLICT")
            else 422,
        )

    def query(fn):
        if not (root / "database.sqlite3").exists():
            return {
                "available": False,
                "items": [],
                "message": "尚无资料库；请先在明确范围内采集资料",
            }
        with closing(Repository(root, readonly=True)) as repo:
            k = Knowledge(repo)
            if not k.available():
                return {
                    "available": False,
                    "items": [],
                    "message": "需要显式写入操作升级到资料库 v6，浏览期间保留原版本",
                }
            return fn(k)

    @app.get("/api/knowledge/overview")
    def overview():
        def read(k):
            objects = k.listing("objects")
            for obj in objects:
                candidate = k.db.execute(
                    "SELECT id,title,origin,content_digest,created_at FROM kw_versions WHERE object_id=? ORDER BY rowid DESC LIMIT 1",
                    (obj["id"],),
                ).fetchone()
                current = (
                    k.db.execute(
                        "SELECT id,title,origin,content_digest,created_at FROM kw_versions WHERE id=?",
                        (obj["current_version"],),
                    ).fetchone()
                    if obj["current_version"]
                    else None
                )
                obj["candidate_version"] = candidate["id"] if candidate else None
                obj["candidate_title"] = candidate["title"] if candidate else None
                obj["candidate_origin"] = candidate["origin"] if candidate else None
                obj["candidate_created_at"] = candidate["created_at"] if candidate else None
                obj["candidate_review_state"] = (
                    k.human_review_state(candidate["id"]) if candidate else None
                )
                obj["candidate_dependency_state"] = (
                    k.dependency(candidate["id"]) if candidate else "unknown"
                )
                obj["candidate_usable"] = bool(
                    candidate and obj["kind"] == "item" and k.preview_usable(candidate["id"])
                )
                obj["current_title"] = current["title"] if current else None
                obj["current_review_state"] = (
                    k.human_review_state(current["id"]) if current else None
                )
                obj["dependency_state"] = (
                    k.dependency(obj["current_version"]) if obj["current_version"] else "unknown"
                )
                obj["formally_available"] = k.formally_available(obj)
                obj["candidate_differs_from_current"] = bool(
                    candidate and (not current or candidate["id"] != current["id"])
                )
                obj["candidate_title_differs"] = bool(
                    candidate and current and candidate["title"] != current["title"]
                )
                obj["candidate_content_differs"] = bool(
                    candidate
                    and current
                    and candidate["content_digest"] != current["content_digest"]
                )
            return {
                "available": True,
                **{name: k.listing(name) for name in ("domains", "topics", "jobs", "impacts")},
                "objects": objects,
                "domain_topics": [dict(x) for x in k.db.execute("SELECT * FROM kw_domain_topics")],
                "index": dict(k.db.execute("SELECT key,value FROM kw_meta").fetchall()),
            }

        return query(read)

    @app.get("/api/knowledge/search")
    def search(
        q: str = "",
        kind: str = "all",
        include_limited: bool = False,
        as_of: str | None = None,
        domain: str | None = None,
        topic: str | None = None,
        region: str | None = None,
        subject: str | None = None,
    ):
        return query(
            lambda k: k.search(q, kind, include_limited, as_of, domain, topic, region, subject)
        )

    @app.get("/api/knowledge/materials")
    def materials():
        return query(
            lambda k: {
                "items": [
                    {"id": r.record_id, "title": r.title, "limitations": r.limitations}
                    for r in k.repo.search("")
                    if k.source_state(r.record_id) == "checked"
                ]
            }
        )

    @app.get("/api/knowledge/policies")
    def policies():
        from ftr.policy import policy_groups

        return query(lambda k: {"items": policy_groups(k.repo)})

    @app.post("/api/manage/research/preview")
    async def research_preview(request: Request):
        from ftr.research import ResearchDraft, assess_and_render

        authorize(request)
        raw = bytearray()
        async for part in request.stream():
            raw.extend(part)
            if len(raw) > MAX_RESULT_BYTES:
                raise HTTPException(413, "报告超过4 MiB")
        try:
            draft = ResearchDraft.model_validate_json(bytes(raw))
            return await run_in_threadpool(query, lambda k: assess_and_render(k.repo, draft))
        except (ValueError, KeyError) as exc:
            raise HTTPException(422, "研究报告或引用校验失败，请核对背景、资料版本和锚点") from exc

    @app.get("/api/knowledge/objects/{id}")
    def detail(id: str):
        def read(k: Knowledge):
            data = k.detail(id)
            for ver in data["versions"]:
                ver["review_state"] = k.human_review_state(ver["id"])
                ver["dependency_state"] = k.dependency(ver["id"])
            return data

        return query(read)

    @app.get("/api/knowledge/jobs/{id}")
    def job(id: str):
        return query(lambda k: k.job(id))

    @app.get("/api/knowledge/jobs/{id}/package")
    def package(id: str):
        return query(lambda k: k.package(id))

    @app.get("/api/knowledge/segments/{id}")
    def segment(id: str):
        return query(lambda k: json.loads(k.row("kw_segments", id)["data_json"]))

    @app.get("/api/knowledge/objects/{id}/diff/{version}")
    def difference(id: str, version: str):
        return query(lambda k: k.diff(id, version))

    @app.get("/api/knowledge/objects/{id}/export")
    def export(id: str, version: str | None = None, preview: bool = False):
        result = query(lambda k: k.export(id, version, preview=preview))
        if not isinstance(result, str):
            return result
        return Response(
            result,
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="wiki.md"'},
        )

    @app.post("/api/manage/knowledge/upload")
    async def upload(request: Request):
        authorize(request)
        if request.headers.get("content-type", "").split(";")[0] != "application/json":
            raise HTTPException(415, "仅接受 JSON")
        raw = bytearray()
        async for part in request.stream():
            raw.extend(part)
            if len(raw) > MAX_RESULT_BYTES:
                raise HTTPException(413, "结果超过 4 MiB")
        id = await run_in_threadpool(put_blob, root, bytes(raw))
        return {"blob_id": id, "bytes": len(raw)}
