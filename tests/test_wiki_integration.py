"""Second-round cross-review integration tests for Wiki batch review, state consistency, and preview/export."""

from __future__ import annotations

import hashlib
import os
import socket
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from test_knowledge import approve, candidate, result_for
from test_knowledge import kb as kb  # noqa: PLC0414 -- pytest fixture re-export

from ftr.config import RuntimeSettings, WebSettings, load_settings
from ftr.knowledge.commands import Operation, dispatch
from ftr.knowledge.models import KnowledgeError
from ftr.management import Command, enqueue, process_commands
from ftr.models import new_id
from ftr.web.app import create_app


def _compile_page(
    k,
    item_version: str,
    *,
    title: str = "企业所得税优惠专题",
    output_mode: str = "candidate",
    publish: bool = False,
) -> str:
    job = k.create_job(
        "compile",
        "cit-conditions",
        [],
        knowledge_versions=[item_version],
        output_mode=output_mode,
    )
    package = k.package(job["id"])
    payload = {
        "job_id": job["id"],
        "attempt_id": package["attempt_id"],
        "input_digest": package["input_digest"],
        "submission_key": "page-" + new_id(),
        "outputs": [
            {
                "kind": "page",
                "title": title,
                "content": {
                    "sections": [
                        {
                            "section_id": "conditions",
                            "title": "适用条件",
                            "text": "按已核对条件执行。",
                            "knowledge_versions": [item_version],
                            "human_maintained": False,
                        }
                    ],
                    "limitations": ["虚构测试内容"],
                },
            }
        ],
        "executor": {"mode": "host"},
    }
    page_version = k.submit(payload)["versions"][0]
    if publish:
        approve(k, page_version)
    return page_version


def _add_revised_candidate(
    k, record, object_id: str, *, title: str, statement: str | None = None
) -> str:
    job = k.create_job("extract", "cit-conditions", [record.record_id], object_id=object_id)
    payload = result_for(k, job, title=title, object_id=object_id)
    payload["submission_key"] = "rev-" + new_id()
    if statement is not None:
        payload["outputs"][0]["content"]["statement"] = statement
    return k.submit(payload)["versions"][0]


def test_batch_review_rejects_concurrent_withdrawal_rejection_and_preserves_legacy_compat(kb):
    k, record = kb
    settings = RuntimeSettings(data_dir=k.root)

    # 1) 候选被并行退回/撤审后，携带旧审核快照的批量通过必须被拒绝，不能静默覆盖
    v1 = candidate(k, record)
    approve(k, v1)
    obj_id = k.version(v1)["object_id"]
    v2 = _add_revised_candidate(k, record, obj_id, title="第二版候选标题")
    obj = k.object(obj_id)

    # 模拟用户勾选 v2 时状态为 draft，在提交前被另一审核员人工退回
    k.review(v2, "rejected", "核对发现条件缺漏，先退回")
    stale_after_reject = dispatch(
        k.repo,
        {
            "operation": "batch",
            "arguments": {
                "operations": [
                    {
                        "operation": "review",
                        "arguments": {
                            "version_id": v2,
                            "decision": "approved",
                            "reason": "按旧页面状态批量通过",
                            "confirmed": True,
                            "expected_object_id": obj_id,
                            "expected_current": obj["current_version"],
                            "expected_revision": obj["edit_revision"],
                            "expected_title": "第二版候选标题",
                            "expected_review_state": "draft",
                            "expected_current_review_state": "approved",
                        },
                    }
                ]
            },
        },
        settings,
    )
    assert stale_after_reject["results"][0]["status"] == "FAILED"
    assert stale_after_reject["results"][0]["code"] == "EDIT_CONFLICT"
    assert not k.approved(v2)

    # 2) 候选未变但对象当前正式版被并行撤审后，旧快照批量审核同样必须拒绝
    v3 = _add_revised_candidate(k, record, obj_id, title="第三版候选标题")
    k.review(v1, "withdrawn", "正式版审核已撤回")
    stale_after_current_withdrawn = dispatch(
        k.repo,
        {
            "operation": "batch",
            "arguments": {
                "operations": [
                    {
                        "operation": "review",
                        "arguments": {
                            "version_id": v3,
                            "decision": "approved",
                            "reason": "旧快照以为正式版仍有效",
                            "confirmed": True,
                            "expected_object_id": obj_id,
                            "expected_current": v1,
                            "expected_revision": obj["edit_revision"],
                            "expected_title": "第三版候选标题",
                            "expected_review_state": "draft",
                            "expected_current_review_state": "approved",
                        },
                    }
                ]
            },
        },
        settings,
    )
    assert stale_after_current_withdrawn["results"][0]["status"] == "FAILED"
    assert stale_after_current_withdrawn["results"][0]["code"] == "EDIT_CONFLICT"
    assert not k.approved(v3)

    # 3) 刷新核对最新审核基线（正式版已撤回、目标候选为 draft）后显式确认提交，允许通过
    refreshed_ok = dispatch(
        k.repo,
        {
            "operation": "batch",
            "arguments": {
                "operations": [
                    {
                        "operation": "review",
                        "arguments": {
                            "version_id": v3,
                            "decision": "approved",
                            "reason": "已确认正式版撤回状态并重新核对第三版候选",
                            "confirmed": True,
                            "expected_object_id": obj_id,
                            "expected_current": v1,
                            "expected_revision": obj["edit_revision"],
                            "expected_title": "第三版候选标题",
                            "expected_review_state": "draft",
                            "expected_current_review_state": "withdrawn",
                        },
                    }
                ]
            },
        },
        settings,
    )
    assert refreshed_ok["results"][0]["status"] == "APPLIED"
    assert k.approved(v3)

    # 4) 通过真实持久命令队列执行同样在回放期拦截过期审核快照
    k.review(v3, "withdrawn", "撤回第三版候选审核")
    queued_cmd = Command(
        id=new_id(),
        action="knowledge.apply",
        payload={
            "operation": "batch",
            "arguments": {
                "operations": [
                    {
                        "operation": "review",
                        "arguments": {
                            "version_id": v3,
                            "decision": "approved",
                            "reason": "排队前曾为 approved 的过期快照",
                            "confirmed": True,
                            "expected_object_id": obj_id,
                            "expected_current": v1,
                            "expected_revision": obj["edit_revision"],
                            "expected_title": "第三版候选标题",
                            "expected_review_state": "approved",
                            "expected_current_review_state": "withdrawn",
                        },
                    }
                ]
            },
        },
    )
    enqueue(k.root, queued_cmd)
    outcome = process_commands(settings)[-1]
    assert outcome["results"][0]["status"] == "FAILED"
    assert outcome["results"][0]["code"] == "EDIT_CONFLICT"
    assert not k.approved(v3)

    # 5) 兼容旧格式：不传 expected_review_state / expected_current_review_state 仍可正常处理；未知字段仍拒绝
    legacy_v = candidate(k, record)
    legacy_obj = k.object(k.version(legacy_v)["object_id"])
    legacy_res = dispatch(
        k.repo,
        {
            "operation": "batch",
            "arguments": {
                "operations": [
                    {
                        "operation": "review",
                        "arguments": {
                            "version_id": legacy_v,
                            "decision": "approved",
                            "reason": "兼容不带新字段的旧批量调用",
                            "confirmed": True,
                        },
                    },
                    {
                        "operation": "publish",
                        "arguments": {
                            "version_id": legacy_v,
                            "expected_revision": legacy_obj["edit_revision"],
                            "expected_current": legacy_obj["current_version"],
                            "confirmed": True,
                        },
                    },
                ]
            },
        },
        settings,
    )
    assert [r["status"] for r in legacy_res["results"]] == ["APPLIED", "APPLIED"]
    with pytest.raises(ValueError):
        Operation.model_validate(
            {
                "operation": "batch",
                "arguments": {
                    "operations": [
                        {
                            "operation": "review",
                            "arguments": {
                                "version_id": legacy_v,
                                "decision": "approved",
                                "reason": "非法状态值",
                                "confirmed": True,
                                "expected_review_state": "not_a_state",
                            },
                        }
                    ]
                },
            }
        ).checked()


def test_export_and_preview_consistency_across_formal_withdrawn_and_rejected_states(kb):
    k, record = kb
    item_v1 = candidate(k, record)
    approve(k, item_v1)
    item_obj_id = k.version(item_v1)["object_id"]
    page_v1 = _compile_page(k, item_v1, title="正式专题页面", publish=True)
    page_obj_id = k.version(page_v1)["object_id"]

    # 未发布有效候选知识与候选预览专题
    preview_item_v = candidate(k, record)
    preview_item_obj = k.version(preview_item_v)["object_id"]
    preview_page_v = _compile_page(
        k, preview_item_v, title="候选预览专题", output_mode="preview", publish=False
    )
    preview_page_obj = k.version(preview_page_v)["object_id"]

    settings = load_settings(overrides={"data_dir": k.root, "update_check": {"enabled": False}})
    db_path = k.root / "database.sqlite3"

    with TestClient(
        create_app(k.root, runtime_settings=settings), base_url="http://127.0.0.1"
    ) as client:
        before_hash = hashlib.sha256(db_path.read_bytes()).hexdigest()

        # 1) 正式可用状态：默认正式导出和指定正式版本导出均应为正式“版本导出”，不是“候选预览”
        formal_item_md = client.get(f"/api/knowledge/objects/{item_obj_id}/export")
        assert formal_item_md.status_code == 200
        assert "版本导出" in formal_item_md.text
        assert "候选预览" not in formal_item_md.text

        formal_page_md = client.get(
            f"/api/knowledge/objects/{page_obj_id}/export?version={page_v1}"
        )
        assert formal_page_md.status_code == 200
        assert "版本导出" in formal_page_md.text
        assert "候选预览" not in formal_page_md.text

        # 2) 有效候选预览：preview=true 返回候选预览导出
        preview_item_md = client.get(
            f"/api/knowledge/objects/{preview_item_obj}/export?version={preview_item_v}&preview=true"
        )
        assert preview_item_md.status_code == 200
        assert "候选预览" in preview_item_md.text

        preview_page_md = client.get(
            f"/api/knowledge/objects/{preview_page_obj}/export?version={preview_page_v}&preview=true"
        )
        assert preview_page_md.status_code == 200
        assert "候选预览" in preview_page_md.text

        after_hash = hashlib.sha256(db_path.read_bytes()).hexdigest()
        assert before_hash == after_hash

    # 3) 撤回正式版审核后：默认正式导出必须一致拒绝；指定已发布版本快照仍可按非预览方式导出留档
    k.review(item_v1, "withdrawn", "撤回正式知识审核以验证导出门禁一致性")
    k.review(preview_item_v, "rejected", "退回候选知识")
    k.review(preview_page_v, "rejected", "退回候选预览专题")

    with TestClient(
        create_app(k.root, runtime_settings=settings), base_url="http://127.0.0.1"
    ) as client:
        before_hash = hashlib.sha256(db_path.read_bytes()).hexdigest()

        # 已撤审 item 和因此依赖受限的 page，无参正式导出均须拒绝
        res_item_formal = client.get(f"/api/knowledge/objects/{item_obj_id}/export")
        assert res_item_formal.status_code == 422
        assert res_item_formal.json()["error"]["code"] == "FORMAL_UNAVAILABLE"

        res_page_formal = client.get(f"/api/knowledge/objects/{page_obj_id}/export")
        assert res_page_formal.status_code == 422
        assert res_page_formal.json()["error"]["code"] == "FORMAL_UNAVAILABLE"

        # 明确指定历史已发布版本（preview=false）仍可导出留档并诚实标注核验/依赖状态
        res_page_snapshot = client.get(
            f"/api/knowledge/objects/{page_obj_id}/export?version={page_v1}"
        )
        assert res_page_snapshot.status_code == 200
        assert "依赖：blocked" in res_page_snapshot.text
        assert "候选预览" not in res_page_snapshot.text

        # 已退回/撤审的 item 与 page 不得继续作为候选预览导出
        res_rejected_item_preview = client.get(
            f"/api/knowledge/objects/{preview_item_obj}/export?version={preview_item_v}&preview=true"
        )
        assert res_rejected_item_preview.status_code == 422
        assert res_rejected_item_preview.json()["error"]["code"] in (
            "PREVIEW_UNAVAILABLE",
            "DEPENDENCY_INVALID",
        )

        res_rejected_page_preview = client.get(
            f"/api/knowledge/objects/{preview_page_obj}/export?version={preview_page_v}&preview=true"
        )
        assert res_rejected_page_preview.status_code == 422

        res_withdrawn_item_preview = client.get(
            f"/api/knowledge/objects/{item_obj_id}/export?version={item_v1}&preview=true"
        )
        assert res_withdrawn_item_preview.status_code == 422

        # 详情接口同步提供各版本状态，与 overview 保持一致
        item_detail = client.get(f"/api/knowledge/objects/{item_obj_id}").json()
        assert item_detail["formally_available"] is False
        assert item_detail["review_state"] == "withdrawn"
        v1_meta = next(v for v in item_detail["versions"] if v["id"] == item_v1)
        assert v1_meta["review_state"] == "withdrawn"
        assert v1_meta["dependency_state"] == "checked"

        after_hash = hashlib.sha256(db_path.read_bytes()).hexdigest()
        assert before_hash == after_hash


def test_wiki_export_shared_with_cli_rejects_unpublished_and_withdrawn(kb):
    k, record = kb
    v1 = candidate(k, record)
    oid = k.version(v1)["object_id"]
    with pytest.raises(KnowledgeError) as draft:
        k.export(oid, v1)
    assert draft.value.code == "NOT_PUBLISHED"
    assert "候选预览" in k.export(oid, v1, preview=True)
    approve(k, v1)
    assert "版本导出" in k.export(oid)
    k.review(v1, "withdrawn", "撤审后只允许历史快照")
    assert not k.detail(oid)["preview_available"]
    with pytest.raises(KnowledgeError) as withdrawn:
        k.export(oid)
    assert withdrawn.value.code == "FORMAL_UNAVAILABLE"
    with pytest.raises(KnowledgeError) as unavailable:
        k.export(oid, v1, preview=True)
    assert unavailable.value.code == "PREVIEW_UNAVAILABLE"
    assert "历史快照" in k.export(oid, v1)


def test_wiki_detail_uses_latest_candidate_when_an_older_human_draft_exists(kb):
    k, record = kb
    first = candidate(k, record)
    oid = k.version(first)["object_id"]
    older = k.edit(oid, k.version(first)["content"], 0, title="旧人工草稿")["version_id"]
    k.review(older, "rejected", "退回旧稿")
    newest = _add_revised_candidate(k, record, oid, title="最新待核版本")
    detail = k.detail(oid)
    assert detail["draft_head"] == older
    assert detail["versions"][0]["id"] == newest
    assert detail["review_state"] == "draft" and detail["preview_available"]


def test_source_change_blocks_item_preview_export(kb):
    k, record = kb
    cand_v = candidate(k, record)
    cand_obj = k.version(cand_v)["object_id"]

    # 来源政策出现新版本后，该候选依赖变为 needs_review，候选预览导出必须一致拒绝
    changed = record.model_copy(
        update={
            "record_id": "new-source-version",
            "body_text": "修改后的虚构政策正文。",
            "evidence_id": record.evidence_id,
        }
    )
    task_id = k.repo.db.execute("SELECT task_id FROM documents LIMIT 1").fetchone()[0]
    k.repo.add_document(task_id, changed)
    assert k.dependency(cand_v) == "needs_review"
    assert k.preview_usable(cand_v) is False

    settings = load_settings(overrides={"data_dir": k.root, "update_check": {"enabled": False}})
    with TestClient(
        create_app(k.root, runtime_settings=settings), base_url="http://127.0.0.1"
    ) as client:
        res = client.get(f"/api/knowledge/objects/{cand_obj}/export?version={cand_v}&preview=true")
        assert res.status_code == 422
        assert res.json()["error"]["code"] == "DEPENDENCY_INVALID"


@pytest.mark.skipif(os.environ.get("FTR_WEB_BROWSER") != "1", reason="需要完整 Chromium 模式")
@pytest.mark.parametrize("width", [1440, 390])
def test_browser_batch_withdrawal_filter_refresh_and_export_consistency(kb, width):
    import uvicorn
    from playwright.sync_api import expect, sync_playwright

    from ftr.web.management import ManagementSession
    from ftr.worker import stop_owned

    k, record = kb
    initial = candidate(k, record)
    approve(k, initial)
    item_obj_id = k.version(initial)["object_id"]
    page_v1 = _compile_page(k, initial, title="正式企业所得税专题", publish=True)
    page_obj_id = k.version(page_v1)["object_id"]
    revised = _add_revised_candidate(
        k,
        record,
        item_obj_id,
        title="第二版虚构候选标题",
        statement="第二版虚构候选陈述",
    )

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

    def wait_until(fn, *, timeout: float = 10.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = fn()
            if value:
                return value
            time.sleep(0.05)
        pytest.fail("等待后台操作完成超时")

    try:
        wait_until(lambda: server.started)
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": width, "height": 960})
            page.set_default_timeout(5000)
            errors: list[str] = []
            page.on("pageerror", lambda error: errors.append(str(error)))

            page.goto(f"http://127.0.0.1:{port}/#manage-token=" + token)
            expect(page.locator("#management-mode")).to_contain_text("本机管理")
            page.get_by_role("link", name="知识与 Wiki", exact=True).click()
            expect(page.locator("#wiki-mode")).to_contain_text("本机管理")

            # 1) 正式版导出链接不带 preview=true，导出内容不含“候选预览”；未发布候选带 preview=true
            page.locator('[data-tab="items"]').click()
            page.locator(f'#wiki-list [data-object="{item_obj_id}"]').click()
            formal_export_link = page.locator(f'#wiki-detail a[href*="/export?version={initial}"]')
            expect(formal_export_link).to_have_count(1)
            formal_href = formal_export_link.get_attribute("href")
            assert formal_href and "preview" not in parse_qs(urlsplit(formal_href).query)
            with page.expect_download() as dl:
                formal_export_link.click()
            formal_text = Path(dl.value.path()).read_text(encoding="utf-8")
            assert "版本导出" in formal_text
            assert "候选预览" not in formal_text

            cand_export_link = page.locator(f'#wiki-detail a[href*="/export?version={revised}"]')
            expect(cand_export_link).to_have_count(1)
            cand_href = cand_export_link.get_attribute("href")
            assert cand_href and parse_qs(urlsplit(cand_href).query).get("preview") == ["true"]
            with page.expect_download() as dl:
                cand_export_link.click()
            assert "候选预览" in Path(dl.value.path()).read_text(encoding="utf-8")

            # 2) 筛选（搜索）后必须重置批量确认框、明确提示暂存勾选状态，且不可误提交隐藏项
            box = page.locator(f'[data-batch-object="{item_obj_id}"]')
            box.check()
            page.locator("#wiki-batch summary").click()
            page.locator("#wiki-batch-reason").fill("筛选前核对理由")
            page.locator("#wiki-batch-confirm").check()
            expect(page.locator("#wiki-batch-confirm")).to_be_checked()

            page.locator('#wiki-search input[name="q"]').fill("符合条件")
            page.locator("#wiki-search button").click()
            expect(page.locator("#wiki-batch-confirm")).not_to_be_checked()
            expect(page.locator("#wiki-batch-selected")).to_contain_text("筛选")
            expect(page.locator("#wiki-batch-selected")).to_contain_text("1")

            # 切回列表页时，确认框仍应保持未勾选，防止筛选/切页后沿用旧确认误提交
            page.locator('[data-tab="items"]').click()
            expect(page.locator("#wiki-batch-confirm")).not_to_be_checked()

            # 3) 撤审/退回后刷新：旧勾选必须自动取消，批量确认框取消，摘要不再保留过期 diff
            box = page.locator(f'[data-batch-object="{item_obj_id}"]')
            if not box.is_checked():
                box.check()
            page.locator("#wiki-batch-confirm").check()
            k.review(revised, "rejected", "后台并行退回第二版候选")
            page.locator("#wiki-refresh").click()
            expect(page.locator(f'[data-batch-object="{item_obj_id}"]')).not_to_be_checked()
            expect(page.locator("#wiki-batch-confirm")).not_to_be_checked()
            expect(page.locator("#wiki-message")).to_contain_text("已自动取消勾选")

            # 4) 未刷新时并发撤审/退回：旧勾选提交批量审核必须被后端拒绝（EDIT_CONFLICT）
            revised_2 = _add_revised_candidate(
                k,
                record,
                item_obj_id,
                title="第三版虚构候选标题",
                statement="第三版虚构候选陈述",
            )
            page.locator("#wiki-refresh").click()
            box2 = page.locator(f'[data-batch-object="{item_obj_id}"]')
            expect(box2).to_have_attribute("data-batch-version", revised_2)
            box2.check()
            page.locator("#wiki-batch-reason").fill("未刷新提交被并行撤审的候选")
            page.locator("#wiki-batch-confirm").check()

            # 不刷新前端，直接在后端将该候选人工退回
            k.review(revised_2, "rejected", "并发退回第三版候选")
            op_before = k.db.execute("SELECT count(*) FROM management_operations").fetchone()[0]
            page.locator('[data-batch="review"]').click()
            # 提交入队后确认框应自动复位，避免二次误点
            expect(page.locator("#wiki-batch-confirm")).not_to_be_checked()
            wait_until(
                lambda: (
                    k.db.execute("SELECT count(*) FROM management_operations").fetchone()[0]
                    > op_before
                )
            )
            page.locator("#wiki-refresh").click()
            page.get_by_text("后台命令状态", exact=True).click()
            expect(page.locator("#wiki-operations")).to_contain_text("EDIT_CONFLICT")
            assert not k.approved(revised_2)

            # 5) 正式版撤审但新候选版本本身未变：刷新后同样自动取消旧勾选并清除过期 diff 摘要
            revised_3 = _add_revised_candidate(
                k,
                record,
                item_obj_id,
                title="第四版虚构候选标题",
                statement="第四版虚构候选陈述",
            )
            page.locator("#wiki-refresh").click()
            box3 = page.locator(f'[data-batch-object="{item_obj_id}"]')
            expect(box3).to_have_attribute("data-batch-version", revised_3)
            box3.check()
            page.locator("#wiki-batch-confirm").check()
            expect(page.locator("#wiki-batch-selected")).to_contain_text("第四版虚构候选标题")
            expect(page.locator("#wiki-batch-selected")).not_to_contain_text("当前正式版审核已撤回")

            # 同时打开专题详情，准备验证撤审后刷新同步
            page.locator('[data-tab="domains"]').click()
            page.locator('[data-topic="cit-conditions"]').click()
            expect(page.locator("#wiki-detail")).to_contain_text("正式版本可阅读")

            k.review(initial, "withdrawn", "撤回当前正式版审核")
            page.locator("#wiki-refresh").click()
            # 正式版撤审后，先前勾选的 revised_3 必须因正式基线审核状态变化而自动取消勾选
            expect(page.locator("#wiki-message")).to_contain_text("已自动取消勾选")
            expect(page.locator("#wiki-batch-confirm")).not_to_be_checked()
            # 左侧领域统计与右侧已打开的专题详情必须同时刷新一致
            topic_card = page.locator('[data-topic="cit-conditions"]').locator("xpath=..")
            expect(topic_card).to_contain_text("0 项可用内容")
            expect(page.locator("#wiki-detail")).not_to_contain_text("正式版本可阅读")
            expect(page.locator("#wiki-detail")).to_contain_text("正式审核已撤回")

            page.locator('[data-tab="items"]').click()
            expect(page.locator(f'[data-batch-object="{item_obj_id}"]')).not_to_be_checked()

            # 对象详情顶部不得再自相矛盾地显示“正式版本不可用（依赖可用）”
            page.locator(f'#wiki-list [data-object="{item_obj_id}"]').click()
            expect(page.locator("#wiki-detail")).not_to_contain_text("正式版本不可用（依赖可用）")
            expect(page.locator("#wiki-detail")).to_contain_text("正式审核已撤回")

            # 依赖受限的已发布专题页面仍可导出历史版本快照（不因误带 preview=true 而 422）
            page.locator('[data-tab="pages"]').click()
            page.locator(f'#wiki-list [data-object="{page_obj_id}"]').click()
            page_export_link = page.locator(f'#wiki-detail a[href*="/export?version={page_v1}"]')
            expect(page_export_link).to_have_count(1)
            page_href = page_export_link.get_attribute("href")
            assert page_href and "preview" not in parse_qs(urlsplit(page_href).query)
            with page.expect_download() as dl:
                page_export_link.click()
            snapshot_text = Path(dl.value.path()).read_text(encoding="utf-8")
            assert "依赖：blocked" in snapshot_text

            assert not errors
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            browser.close()
    finally:
        stop_owned(k.root)
        server.should_exit = True
        thread.join(5)


@pytest.mark.skipif(os.environ.get("FTR_WEB_BROWSER") != "1", reason="需要完整 Chromium 模式")
def test_browser_late_search_response_cannot_overwrite_switched_tab(kb):
    from playwright.sync_api import expect, sync_playwright

    k, record = kb
    v1 = candidate(k, record)
    approve(k, v1)
    _compile_page(k, v1, title="专题页面甲", publish=True)
    settings = load_settings(overrides={"data_dir": k.root, "update_check": {"enabled": False}})

    with (
        TestClient(
            create_app(k.root, runtime_settings=settings), base_url="http://127.0.0.1"
        ) as client,
        sync_playwright() as pw,
    ):
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.set_default_timeout(5000)
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        def respond(route):
            url = urlsplit(route.request.url)
            if url.hostname != "wiki.test":
                route.abort()
                return
            path = url.path
            if path == "/api/manage/session":
                route.fulfill(json={"authorized": True})
            elif path == "/api/manage/operations":
                route.fulfill(json={"items": []})
            else:
                target = path + (f"?{url.query}" if url.query else "")
                response = client.get(target)
                assert response.status_code == 200, target
                route.fulfill(
                    status=response.status_code,
                    body=response.content,
                    headers={"content-type": response.headers["content-type"]},
                )

        page.route("**/*", respond)
        page.add_init_script("""(() => {
            const origFetch = window.fetch.bind(window);
            window.holdSearch = false;
            window.releaseSearch = null;
            window.searchSettled = 0;
            window.fetch = async (...args) => {
                const response = await origFetch(...args);
                if (typeof args[0] === 'string' && args[0].includes('/api/knowledge/search')) {
                    const origJson = response.json.bind(response);
                    response.json = async () => {
                        const val = await origJson();
                        if (window.holdSearch) {
                            window.holdSearch = false;
                            await new Promise(resolve => { window.releaseSearch = resolve; });
                        }
                        window.searchSettled++;
                        return val;
                    };
                }
                return response;
            };
        })();""")

        try:
            page.goto("http://wiki.test/wiki#tab/items")
            expect(page.locator("#wiki-list")).to_contain_text("优惠条件")
            page.evaluate("window.holdSearch = true")
            page.locator('#wiki-search input[name="q"]').fill("符合条件")
            page.locator("#wiki-search button").click()
            page.wait_for_function("!!window.releaseSearch")

            # 在慢搜索返回前切换到专题 Wiki tab，随后释放过期搜索响应
            page.locator('[data-tab="pages"]').click()
            expect(page.locator("#wiki-list")).to_contain_text("专题页面甲")
            page.evaluate("window.releaseSearch()")
            page.wait_for_function("window.searchSettled === 1")
            page.evaluate("() => new Promise(requestAnimationFrame)")

            # 过期搜索响应不得覆盖已切换的 pages 列表
            expect(page.locator("#wiki-list")).to_contain_text("专题页面甲")
            expect(page.locator("#wiki-list [data-batch-version]")).to_have_count(1)
            assert not errors
        finally:
            browser.close()
