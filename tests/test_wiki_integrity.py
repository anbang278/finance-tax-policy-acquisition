"""Regression tests for P0-01 (research preview race/state integrity) and P0-02 (wiki batch/withdrawal integrity)."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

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


def _compile_and_publish_page(k, item_version: str, *, title: str = "企业所得税优惠专题") -> str:
    job = k.create_job("compile", "cit-conditions", [], knowledge_versions=[item_version])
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


def test_overview_exposes_candidate_diff_and_withdrawal_state(kb):
    k, record = kb
    initial = candidate(k, record)
    approve(k, initial)
    object_id = k.version(initial)["object_id"]

    settings = load_settings(overrides={"data_dir": k.root, "update_check": {"enabled": False}})
    db_path = k.root / "database.sqlite3"

    with TestClient(
        create_app(k.root, runtime_settings=settings), base_url="http://127.0.0.1"
    ) as client:
        before_hash = hashlib.sha256(db_path.read_bytes()).hexdigest()
        data = client.get("/api/knowledge/overview").json()
        after_hash = hashlib.sha256(db_path.read_bytes()).hexdigest()
        assert before_hash == after_hash
        obj = next(item for item in data["objects"] if item["id"] == object_id)
        assert obj["formally_available"] is True
        assert obj["current_version"] == initial
        assert obj["current_title"] == "优惠条件"
        assert obj["current_review_state"] == "approved"
        assert obj["candidate_version"] == initial
        assert obj["candidate_title"] == "优惠条件"
        assert obj["candidate_review_state"] == "approved"
        assert obj["candidate_differs_from_current"] is False
        assert obj["candidate_title_differs"] is False
        assert obj["candidate_content_differs"] is False

        revised = _add_revised_candidate(
            k,
            record,
            object_id,
            title="不同的虚构候选标题",
            statement="修改后的虚构条件陈述",
        )
        data = client.get("/api/knowledge/overview").json()
        obj = next(item for item in data["objects"] if item["id"] == object_id)
        assert obj["formally_available"] is True
        assert obj["current_version"] == initial
        assert obj["current_title"] == "优惠条件"
        assert obj["candidate_version"] == revised
        assert obj["candidate_title"] == "不同的虚构候选标题"
        assert obj["candidate_review_state"] == "draft"
        assert obj["candidate_differs_from_current"] is True
        assert obj["candidate_title_differs"] is True
        assert obj["candidate_content_differs"] is True

        # 人工编辑会改动 kw_objects.title，但 current_title 仍应精确指向正式版本标题
        edited = k.edit(
            object_id,
            k.version(initial)["content"],
            k.object(object_id)["edit_revision"],
            title="人工编辑草稿标题",
        )["version_id"]
        data = client.get("/api/knowledge/overview").json()
        obj = next(item for item in data["objects"] if item["id"] == object_id)
        assert obj["current_title"] == "优惠条件"
        assert obj["candidate_version"] == edited
        assert obj["candidate_title"] == "人工编辑草稿标题"
        assert obj["candidate_differs_from_current"] is True
        assert obj["candidate_title_differs"] is True

        # 撤回当前正式版审核后，overview 与 detail 的正式可用状态保持一致
        k.review(initial, "withdrawn", "撤回当前正式版审核")
        data = client.get("/api/knowledge/overview").json()
        obj = next(item for item in data["objects"] if item["id"] == object_id)
        assert obj["formally_available"] is False
        assert obj["current_review_state"] == "withdrawn"
        assert k.detail(object_id)["formally_available"] is False


def test_withdrawal_consistency_across_domain_detail_dependency_and_publish(kb):
    k, record = kb
    item_v1 = candidate(k, record)
    approve(k, item_v1)
    item_obj_id = k.version(item_v1)["object_id"]
    page_v1 = _compile_and_publish_page(k, item_v1)
    page_obj_id = k.version(page_v1)["object_id"]

    assert k.formally_available(item_obj_id) is True
    assert k.formally_available(page_obj_id) is True
    assert k.dependency(page_v1) == "checked"

    k.review(item_v1, "withdrawn", "撤回正式知识审核以验证一致性")

    # 1) 服务层统一判定、详情与依赖一致
    assert k.formally_available(item_obj_id) is False
    assert k.formally_available(page_obj_id) is False
    item_detail = k.detail(item_obj_id)
    page_detail = k.detail(page_obj_id)
    assert item_detail["formally_available"] is False
    assert item_detail["review_state"] == "withdrawn"
    assert page_detail["formally_available"] is False
    assert page_detail["dependency_state"] == "blocked"
    assert k.dependency(page_v1) == "blocked"

    # 2) overview 输出与领域统计基础字段一致
    settings = load_settings(overrides={"data_dir": k.root, "update_check": {"enabled": False}})
    with TestClient(
        create_app(k.root, runtime_settings=settings), base_url="http://127.0.0.1"
    ) as client:
        overview = client.get("/api/knowledge/overview").json()
    objects = {item["id"]: item for item in overview["objects"]}
    assert objects[item_obj_id]["formally_available"] is False
    assert objects[item_obj_id]["current_review_state"] == "withdrawn"
    assert objects[page_obj_id]["formally_available"] is False
    assert objects[page_obj_id]["dependency_state"] == "blocked"

    # 3) 发布判定、编纂输入与正式检索一致拒绝
    item_obj = k.object(item_obj_id)
    page_obj = k.object(page_obj_id)
    with pytest.raises(KnowledgeError) as exc_item:
        k.publish(item_v1, item_obj["edit_revision"], item_obj["current_version"])
    assert exc_item.value.code == "PUBLISH_BLOCKED"
    with pytest.raises(KnowledgeError) as exc_page:
        k.publish(page_v1, page_obj["edit_revision"], page_obj["current_version"])
    assert exc_page.value.code == "PUBLISH_BLOCKED"
    with pytest.raises(KnowledgeError) as exc_compile:
        k.create_job("compile", "cit-conditions", [], knowledge_versions=[item_v1])
    assert exc_compile.value.code == "DEPENDENCY_INVALID"
    with pytest.raises(KnowledgeError) as exc_preview:
        k.create_job(
            "compile",
            "cit-conditions",
            [],
            knowledge_versions=[item_v1],
            output_mode="preview",
        )
    assert exc_preview.value.code == "DEPENDENCY_INVALID"
    assert not k.search("符合条件", kind="item")["items"]
    assert not k.search("已核对条件", kind="page")["items"]

    # 4) 重新审核通过后全部判定一致恢复
    k.review(item_v1, "approved", "重新人工核对通过")
    assert k.formally_available(item_obj_id) is True
    assert k.formally_available(page_obj_id) is True
    assert k.dependency(page_v1) == "checked"
    assert k.detail(item_obj_id)["formally_available"] is True
    assert k.detail(page_obj_id)["formally_available"] is True
    assert k.publish(item_v1, item_obj["edit_revision"], item_obj["current_version"])[
        "already_published"
    ]
    assert k.publish(page_v1, page_obj["edit_revision"], page_obj["current_version"])[
        "already_published"
    ]


def test_batch_server_verifies_target_version_and_rejects_stale_operations(kb):
    k, record = kb
    settings = RuntimeSettings(data_dir=k.root)

    # A) 兼容路径：旧格式（无 expected_* 字段）对最新候选仍可执行
    v_compat = candidate(k, record)
    compat_obj = k.object(k.version(v_compat)["object_id"])
    compat_res = dispatch(
        k.repo,
        {
            "operation": "batch",
            "arguments": {
                "operations": [
                    {
                        "operation": "review",
                        "arguments": {
                            "version_id": v_compat,
                            "decision": "approved",
                            "reason": "兼容旧批审请求",
                            "confirmed": True,
                        },
                    },
                    {
                        "operation": "publish",
                        "arguments": {
                            "version_id": v_compat,
                            "expected_revision": compat_obj["edit_revision"],
                            "expected_current": compat_obj["current_version"],
                            "confirmed": True,
                        },
                    },
                ]
            },
        },
        settings,
    )
    assert [item["status"] for item in compat_res["results"]] == ["APPLIED", "APPLIED"]
    assert k.object(compat_obj["id"])["current_version"] == v_compat

    # B) 候选过期：对象出现新候选后，旧格式与带期望上下文的批量审核/发布均须拒绝
    v_stale = _add_revised_candidate(k, record, compat_obj["id"], title="第二版候选")
    v_latest = _add_revised_candidate(k, record, compat_obj["id"], title="第三版候选")
    current_obj = k.object(compat_obj["id"])

    stale_legacy = dispatch(
        k.repo,
        {
            "operation": "batch",
            "arguments": {
                "operations": [
                    {
                        "operation": "review",
                        "arguments": {
                            "version_id": v_stale,
                            "decision": "approved",
                            "reason": "过期旧格式批审",
                            "confirmed": True,
                        },
                    },
                    {
                        "operation": "publish",
                        "arguments": {
                            "version_id": v_stale,
                            "expected_revision": current_obj["edit_revision"],
                            "expected_current": current_obj["current_version"],
                            "confirmed": True,
                        },
                    },
                ]
            },
        },
        settings,
    )
    assert [item["status"] for item in stale_legacy["results"]] == ["FAILED", "FAILED"]
    assert [item["code"] for item in stale_legacy["results"]] == ["EDIT_CONFLICT", "EDIT_CONFLICT"]
    assert not k.approved(v_stale)

    # C) 期望字段逐项核实（对象不匹配、标题过期、正式版过期、修订号过期）及与有效项混排隔离
    valid_v = candidate(k, record)
    valid_obj = k.object(k.version(valid_v)["object_id"])
    mixed_res = dispatch(
        k.repo,
        {
            "operation": "batch",
            "arguments": {
                "operations": [
                    {
                        "operation": "review",
                        "arguments": {
                            "version_id": v_latest,
                            "decision": "approved",
                            "reason": "对象错位测试",
                            "confirmed": True,
                            "expected_object_id": valid_obj["id"],
                        },
                    },
                    {
                        "operation": "review",
                        "arguments": {
                            "version_id": v_latest,
                            "decision": "approved",
                            "reason": "标题过期测试",
                            "confirmed": True,
                            "expected_object_id": current_obj["id"],
                            "expected_title": "旧标题",
                        },
                    },
                    {
                        "operation": "review",
                        "arguments": {
                            "version_id": v_latest,
                            "decision": "approved",
                            "reason": "正式版基线过期测试",
                            "confirmed": True,
                            "expected_object_id": current_obj["id"],
                            "expected_current": None,
                        },
                    },
                    {
                        "operation": "review",
                        "arguments": {
                            "version_id": v_latest,
                            "decision": "approved",
                            "reason": "修订号过期测试",
                            "confirmed": True,
                            "expected_object_id": current_obj["id"],
                            "expected_revision": current_obj["edit_revision"] + 5,
                        },
                    },
                    {
                        "operation": "review",
                        "arguments": {
                            "version_id": valid_v,
                            "decision": "approved",
                            "reason": "核对有效最新候选",
                            "confirmed": True,
                            "expected_object_id": valid_obj["id"],
                            "expected_current": None,
                            "expected_revision": valid_obj["edit_revision"],
                            "expected_title": k.version(valid_v)["title"],
                        },
                    },
                ]
            },
        },
        settings,
    )
    assert [item["status"] for item in mixed_res["results"]] == [
        "FAILED",
        "FAILED",
        "FAILED",
        "FAILED",
        "APPLIED",
    ]
    assert [item["code"] for item in mixed_res["results"][:4]] == ["EDIT_CONFLICT"] * 4
    assert not k.approved(v_latest)
    assert k.approved(valid_v)

    # D) 未知参数和未允许的子操作在校验门禁即拒绝
    with pytest.raises(ValueError):
        Operation.model_validate(
            {
                "operation": "batch",
                "arguments": {
                    "operations": [
                        {
                            "operation": "review",
                            "arguments": {
                                "version_id": v_latest,
                                "decision": "approved",
                                "reason": "未知字段测试",
                                "confirmed": True,
                                "unexpected_flag": True,
                            },
                        }
                    ]
                },
            }
        ).checked()
    with pytest.raises(KnowledgeError) as exc_invalid_op:
        Operation.model_validate(
            {
                "operation": "batch",
                "arguments": {"operations": [{"operation": "seed", "arguments": {}}]},
            }
        ).checked()
    assert exc_invalid_op.value.code == "OPERATION_INVALID"

    # E) 撤回正式审核后，批量发布已撤回项与受阻 Wiki、批量通过受阻 Wiki 均被一致拒绝
    item_v_withdrawn = candidate(k, record)
    approve(k, item_v_withdrawn)
    item_o_withdrawn = k.object(k.version(item_v_withdrawn)["object_id"])
    page_v_dep = _compile_and_publish_page(k, item_v_withdrawn, title="依赖已撤回知识的专题")
    page_o_dep = k.object(k.version(page_v_dep)["object_id"])
    k.review(item_v_withdrawn, "withdrawn", "撤回后校验批量发布与审核门禁")
    withdrawn_batch = dispatch(
        k.repo,
        {
            "operation": "batch",
            "arguments": {
                "operations": [
                    {
                        "operation": "publish",
                        "arguments": {
                            "version_id": item_v_withdrawn,
                            "expected_object_id": item_o_withdrawn["id"],
                            "expected_revision": item_o_withdrawn["edit_revision"],
                            "expected_current": item_o_withdrawn["current_version"],
                            "expected_title": k.version(item_v_withdrawn)["title"],
                            "confirmed": True,
                        },
                    },
                    {
                        "operation": "publish",
                        "arguments": {
                            "version_id": page_v_dep,
                            "expected_object_id": page_o_dep["id"],
                            "expected_revision": page_o_dep["edit_revision"],
                            "expected_current": page_o_dep["current_version"],
                            "expected_title": k.version(page_v_dep)["title"],
                            "confirmed": True,
                        },
                    },
                    {
                        "operation": "review",
                        "arguments": {
                            "version_id": page_v_dep,
                            "decision": "approved",
                            "reason": "依赖受限时不得批审通过",
                            "confirmed": True,
                            "expected_object_id": page_o_dep["id"],
                            "expected_revision": page_o_dep["edit_revision"],
                            "expected_current": page_o_dep["current_version"],
                            "expected_title": k.version(page_v_dep)["title"],
                        },
                    },
                ]
            },
        },
        settings,
    )
    assert [item["status"] for item in withdrawn_batch["results"]] == ["FAILED", "FAILED", "FAILED"]
    assert [item["code"] for item in withdrawn_batch["results"]] == [
        "PUBLISH_BLOCKED",
        "PUBLISH_BLOCKED",
        "DEPENDENCY_INVALID",
    ]

    # F) 真实命令队列入队与回放同样拒绝过期批审，不写审核记录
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
                            "version_id": v_stale,
                            "decision": "approved",
                            "reason": "排队后过期批审",
                            "confirmed": True,
                            "expected_object_id": current_obj["id"],
                            "expected_current": current_obj["current_version"],
                            "expected_revision": current_obj["edit_revision"],
                            "expected_title": "第二版候选",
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
    assert not k.approved(v_stale)


@pytest.mark.skipif(os.environ.get("FTR_WEB_BROWSER") != "1", reason="需要完整 Chromium 模式")
@pytest.mark.parametrize("width", [1440, 390])
def test_browser_research_report_race_error_cancel_reselect_and_read_failure(kb, width):
    from playwright.sync_api import expect, sync_playwright

    k, _record = kb
    settings = load_settings(overrides={"data_dir": k.root, "update_check": {"enabled": False}})
    preview_requests: list[str] = []

    with (
        TestClient(
            create_app(k.root, runtime_settings=settings), base_url="http://127.0.0.1"
        ) as client,
        sync_playwright() as pw,
    ):
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": width, "height": 960})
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
            elif path == "/api/manage/research/preview":
                tag = route.request.post_data_json["question"]
                preview_requests.append(tag)
                if tag in ("FAIL_LATE", "FAIL_NOW"):
                    route.fulfill(
                        status=422,
                        json={"detail": f"服务端拒绝：{tag}"},
                    )
                else:
                    route.fulfill(
                        json={
                            "report_state": "needs_review" if tag == "B" else "ai_checked",
                            "markdown": f"REPORT::{tag}",
                        }
                    )
            else:
                response = client.get(path)
                assert response.status_code == 200, path
                route.fulfill(
                    status=response.status_code,
                    body=response.content,
                    headers={"content-type": response.headers["content-type"]},
                )

        page.route("**/*", respond)
        page.add_init_script("""(() => {
            const origFetch = window.fetch.bind(window);
            window.holdTags = {};
            window.releaseTag = {};
            window.settledTags = {};
            window.fetch = async (...args) => {
                const init = args[1] || {};
                let tag = null;
                if (typeof args[0] === 'string' && args[0].includes('/api/manage/research/preview') && init.body) {
                    try { tag = JSON.parse(init.body).question; } catch {}
                }
                const response = await origFetch(...args);
                const origJson = response.json.bind(response);
                response.json = async () => {
                    const value = await origJson();
                    if (tag && window.holdTags[tag]) {
                        delete window.holdTags[tag];
                        await new Promise(resolve => { window.releaseTag[tag] = resolve; });
                    }
                    if (tag) {
                        window.settledTags[tag] = (window.settledTags[tag] || 0) + 1;
                    }
                    return value;
                };
                return response;
            };
            const origText = File.prototype.text;
            window.fileReadBehavior = {};
            window.releaseFileRead = {};
            File.prototype.text = async function() {
                const mode = window.fileReadBehavior[this.name];
                if (mode === 'fail') {
                    delete window.fileReadBehavior[this.name];
                    throw new Error('模拟文件读取失败');
                }
                if (mode === 'hold_fail') {
                    delete window.fileReadBehavior[this.name];
                    await new Promise(resolve => { window.releaseFileRead[this.name] = resolve; });
                    window.settledFileReadErrors = (window.settledFileReadErrors || 0) + 1;
                    throw new Error('晚到的文件读取错误');
                }
                if (mode === 'hold') {
                    delete window.fileReadBehavior[this.name];
                    await new Promise(resolve => { window.releaseFileRead[this.name] = resolve; });
                }
                return origText.call(this);
            };
        })();""")

        def choose_json(name: str, question: str):
            page.locator("#wiki-research-file").set_input_files(
                {
                    "name": name,
                    "mimeType": "application/json",
                    "buffer": json.dumps({"question": question}).encode("utf-8"),
                }
            )

        try:
            page.goto("http://wiki.test/wiki#tab/items")
            page.get_by_text("研究报告校验与预览", exact=True).click()

            # 1) A/B 连续快速选择，A 晚响应不得覆盖 B
            page.evaluate("window.holdTags['A'] = true")
            choose_json("A.json", "A")
            page.wait_for_function("!!window.releaseTag['A']")
            choose_json("B.json", "B")
            expect(page.locator("#wiki-research-preview")).to_have_text("REPORT::B")
            expect(page.locator("#wiki-research-status")).to_have_attribute(
                "data-state", "needs_review"
            )
            b_seq = page.locator("#wiki-research-status").get_attribute("data-seq")
            b_id = page.locator("#wiki-research-status").get_attribute("data-file-identity")
            assert b_seq and b_id and b_id.startswith("B.json:")
            assert page.locator("#wiki-research-preview").get_attribute("data-seq") == b_seq
            assert page.locator("#wiki-research-download").get_attribute("data-seq") == b_seq
            assert (
                page.locator("#wiki-research-download").get_attribute("data-file-identity") == b_id
            )

            page.evaluate("window.releaseTag['A']()")
            page.wait_for_function("window.settledTags['A'] === 1")
            page.evaluate("() => new Promise(requestAnimationFrame)")
            assert (
                page.locator("#wiki-research-file").evaluate("el => el.files[0].name") == "B.json"
            )
            expect(page.locator("#wiki-research-preview")).to_have_text("REPORT::B")
            expect(page.locator("#wiki-research-status")).to_have_attribute(
                "data-state", "needs_review"
            )
            assert page.locator("#wiki-research-status").get_attribute("data-seq") == b_seq
            with page.expect_download() as dl:
                page.locator("#wiki-research-download").click()
            assert Path(dl.value.path()).read_text(encoding="utf-8") == "REPORT::B"

            # 2) 旧错误晚到不得覆盖新成功状态
            page.evaluate("window.holdTags['FAIL_LATE'] = true")
            choose_json("fail-late.json", "FAIL_LATE")
            page.wait_for_function("!!window.releaseTag['FAIL_LATE']")
            choose_json("D.json", "D")
            expect(page.locator("#wiki-research-preview")).to_have_text("REPORT::D")
            expect(page.locator("#wiki-research-status")).to_have_attribute(
                "data-state", "ai_checked"
            )
            page.evaluate("window.releaseTag['FAIL_LATE']()")
            page.wait_for_function("window.settledTags['FAIL_LATE'] === 1")
            page.evaluate("() => new Promise(requestAnimationFrame)")
            expect(page.locator("#wiki-research-preview")).to_have_text("REPORT::D")
            expect(page.locator("#wiki-research-status")).to_have_attribute(
                "data-state", "ai_checked"
            )
            expect(page.locator("#wiki-research-download")).to_be_enabled()
            with page.expect_download() as dl:
                page.locator("#wiki-research-download").click()
            assert Path(dl.value.path()).read_text(encoding="utf-8") == "REPORT::D"

            # 3) 文件读取失败、JSON 失败、接口失败后不可下载，即使强行启用按钮也拦截
            page.evaluate("window.fileReadBehavior['broken-read.json'] = 'fail'")
            choose_json("broken-read.json", "IGNORED")
            expect(page.locator("#wiki-research-status")).to_contain_text("模拟文件读取失败")
            expect(page.locator("#wiki-research-status")).to_have_attribute("data-state", "error")
            expect(page.locator("#wiki-research-preview")).to_have_text("")
            expect(page.locator("#wiki-research-download")).to_be_disabled()
            # 验证即便强行点击下载按钮，也不会触发下载且重新禁用
            downloaded_on_error = page.evaluate("""() => {
                let clickedDownload = false;
                const origCreate = URL.createObjectURL.bind(URL);
                URL.createObjectURL = (...args) => { clickedDownload = true; return origCreate(...args); };
                try {
                    const btn = document.querySelector('#wiki-research-download');
                    btn.disabled = false;
                    btn.click();
                    return { clickedDownload, stillDisabled: btn.disabled };
                } finally {
                    URL.createObjectURL = origCreate;
                }
            }""")
            assert downloaded_on_error == {"clickedDownload": False, "stillDisabled": True}

            # 服务端校验失败同样清除旧预览并禁用下载
            choose_json("server-fail.json", "FAIL_NOW")
            expect(page.locator("#wiki-research-status")).to_contain_text("服务端拒绝：FAIL_NOW")
            expect(page.locator("#wiki-research-status")).to_have_attribute("data-state", "error")
            expect(page.locator("#wiki-research-preview")).to_have_text("")
            expect(page.locator("#wiki-research-download")).to_be_disabled()

            # 3b) 非法 JSON 文件同样报错并禁止下载
            page.locator("#wiki-research-file").set_input_files(
                {
                    "name": "bad.json",
                    "mimeType": "application/json",
                    "buffer": b"{not valid json",
                }
            )
            expect(page.locator("#wiki-research-status")).to_have_attribute("data-state", "error")
            expect(page.locator("#wiki-research-preview")).to_have_text("")
            expect(page.locator("#wiki-research-download")).to_be_disabled()

            # 4) 取消选择（set_input_files([]) 与清空按钮）：飞行中请求晚返回不得恢复预览或开放下载
            page.evaluate("window.holdTags['CANCELLED'] = true")
            choose_json("cancel.json", "CANCELLED")
            page.wait_for_function("!!window.releaseTag['CANCELLED']")
            page.locator("#wiki-research-file").set_input_files([])
            expect(page.locator("#wiki-research-preview")).to_have_text("")
            expect(page.locator("#wiki-research-status")).to_have_text("")
            expect(page.locator("#wiki-research-download")).to_be_disabled()
            page.evaluate("window.releaseTag['CANCELLED']()")
            page.wait_for_function("window.settledTags['CANCELLED'] === 1")
            page.evaluate("() => new Promise(requestAnimationFrame)")
            expect(page.locator("#wiki-research-preview")).to_have_text("")
            expect(page.locator("#wiki-research-status")).to_have_text("")
            expect(page.locator("#wiki-research-download")).to_be_disabled()

            # 使用清空按钮取消飞行中请求同样生效
            page.evaluate("window.holdTags['CLEARED'] = true")
            choose_json("clear-btn.json", "CLEARED")
            page.wait_for_function("!!window.releaseTag['CLEARED']")
            page.locator("#wiki-research-clear").click()
            expect(page.locator("#wiki-research-preview")).to_have_text("")
            expect(page.locator("#wiki-research-status")).to_have_text("")
            expect(page.locator("#wiki-research-download")).to_be_disabled()
            page.evaluate("window.releaseTag['CLEARED']()")
            page.wait_for_function("window.settledTags['CLEARED'] === 1")
            page.evaluate("() => new Promise(requestAnimationFrame)")
            expect(page.locator("#wiki-research-preview")).to_have_text("")
            expect(page.locator("#wiki-research-download")).to_be_disabled()

            # 5) 同名文件重选：第一次挂起，重选第二次先成，第一次晚返回不得覆盖第二次
            page.evaluate("window.holdTags['RESELECT_1'] = true")
            choose_json("same.json", "RESELECT_1")
            first_seq = page.locator("#wiki-research-status").get_attribute("data-seq")
            page.wait_for_function("!!window.releaseTag['RESELECT_1']")
            choose_json("same.json", "RESELECT_2")
            expect(page.locator("#wiki-research-preview")).to_have_text("REPORT::RESELECT_2")
            second_seq = page.locator("#wiki-research-status").get_attribute("data-seq")
            assert first_seq and second_seq and int(second_seq) > int(first_seq)
            page.evaluate("window.releaseTag['RESELECT_1']()")
            page.wait_for_function("window.settledTags['RESELECT_1'] === 1")
            page.evaluate("() => new Promise(requestAnimationFrame)")
            expect(page.locator("#wiki-research-preview")).to_have_text("REPORT::RESELECT_2")
            with page.expect_download() as dl:
                page.locator("#wiki-research-download").click()
            assert Path(dl.value.path()).read_text(encoding="utf-8") == "REPORT::RESELECT_2"

            # 6) file.text() 读取阶段慢于切换：过期读取完成后不得发送预览请求，晚到的读取错误不得覆盖新成功
            page.evaluate("window.fileReadBehavior['slow-read.json'] = 'hold'")
            choose_json("slow-read.json", "SLOW_READ")
            page.wait_for_function("!!window.releaseFileRead['slow-read.json']")
            choose_json("fast.json", "FAST")
            expect(page.locator("#wiki-research-preview")).to_have_text("REPORT::FAST")
            page.evaluate("window.releaseFileRead['slow-read.json']()")
            page.evaluate("() => new Promise(requestAnimationFrame)")
            assert "SLOW_READ" not in preview_requests
            expect(page.locator("#wiki-research-preview")).to_have_text("REPORT::FAST")

            page.evaluate("window.fileReadBehavior['slow-fail.json'] = 'hold_fail'")
            choose_json("slow-fail.json", "SLOW_FAIL")
            page.wait_for_function("!!window.releaseFileRead['slow-fail.json']")
            choose_json("after-slow-fail.json", "AFTER_SLOW_FAIL")
            expect(page.locator("#wiki-research-preview")).to_have_text("REPORT::AFTER_SLOW_FAIL")
            page.evaluate("window.releaseFileRead['slow-fail.json']()")
            page.wait_for_function("window.settledFileReadErrors === 1")
            page.evaluate("() => new Promise(requestAnimationFrame)")
            expect(page.locator("#wiki-research-preview")).to_have_text("REPORT::AFTER_SLOW_FAIL")
            expect(page.locator("#wiki-research-status")).to_have_attribute(
                "data-state", "ai_checked"
            )
            expect(page.locator("#wiki-research-download")).to_be_enabled()

            assert not errors
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        finally:
            browser.close()


@pytest.mark.skipif(os.environ.get("FTR_WEB_BROWSER") != "1", reason="需要完整 Chromium 模式")
@pytest.mark.parametrize("width", [1440, 390])
def test_browser_wiki_batch_candidate_mismatch_refresh_switch_withdrawal_and_stale_reject(
    kb, width
):
    import uvicorn
    from playwright.sync_api import expect, sync_playwright

    from ftr.web.management import ManagementSession
    from ftr.worker import stop_owned

    k, record = kb
    initial = candidate(k, record)
    approve(k, initial)
    object_id = k.version(initial)["object_id"]
    page_v1 = _compile_and_publish_page(k, initial, title="企业所得税优惠专题")
    page_object_id = k.version(page_v1)["object_id"]
    revised = _add_revised_candidate(
        k,
        record,
        object_id,
        title="不同的虚构候选标题",
        statement="新候选的虚构条件说明",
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

            # 1) 候选错位：批量勾选行须显示实际目标标题、版本及与正式版差异
            page.locator('[data-tab="items"]').click()
            box = page.locator(f'[data-batch-object="{object_id}"]')
            expect(box).to_have_count(1)
            assert box.get_attribute("data-batch-version") == revised
            batch_row = box.locator("xpath=ancestor::label[1]")
            expect(batch_row).to_contain_text("不同的虚构候选标题")
            expect(batch_row).to_contain_text(revised)
            expect(batch_row).to_contain_text("与正式版不同")
            expect(batch_row).to_contain_text("优惠条件")
            expect(batch_row).to_contain_text(initial)

            # 2) 切换 tab 保持同一版本勾选；切到其他列表视图不可误提交隐藏项；新增版本后点刷新不得勾错新版本
            box.check()
            expect(box).to_be_checked()
            page.locator("#wiki-batch summary").click()
            expect(page.locator("#wiki-batch-selected")).to_contain_text("不同的虚构候选标题")
            expect(page.locator("#wiki-batch-selected")).to_contain_text(revised)

            page.locator('[data-tab="pages"]').click()
            page.locator("#wiki-batch-reason").fill("切到其他 tab 不应提交隐藏项")
            page.locator("#wiki-batch-confirm").check()
            page.locator('[data-batch="review"]').click()
            expect(page.locator("#wiki-message")).to_contain_text("请先在当前列表勾选版本")
            assert not k.approved(revised)

            page.locator('[data-tab="domains"]').click()
            page.locator('[data-tab="items"]').click()
            expect(page.locator(f'[data-batch-version="{revised}"]')).to_be_checked()

            revised_2 = _add_revised_candidate(
                k,
                record,
                object_id,
                title="第三版虚构候选标题",
                statement="第三版候选陈述",
            )
            page.locator("#wiki-refresh").click()
            new_box = page.locator(f'[data-batch-object="{object_id}"]')
            expect(new_box).to_have_attribute("data-batch-version", revised_2)
            expect(new_box).not_to_be_checked()
            expect(page.locator("#wiki-batch-confirm")).not_to_be_checked()
            expect(page.locator("#wiki-message")).to_contain_text("已自动取消勾选")

            # 3) 过期批审拒绝：勾选 revised_2 但未刷新，后台新增 revised_3 后提交批量审核应被服务端拒绝
            new_box.check()
            page.locator("#wiki-batch-reason").fill("尝试批审已过期版本")
            page.locator("#wiki-batch-confirm").check()
            revised_3 = _add_revised_candidate(
                k,
                record,
                object_id,
                title="第四版虚构候选标题",
                statement="第四版候选陈述",
            )
            page.locator('[data-batch="review"]').click()
            wait_until(
                lambda: (
                    k.db.execute("SELECT count(*) FROM management_operations").fetchone()[0] >= 1
                )
            )
            page.locator("#wiki-refresh").click()
            page.get_by_text("后台命令状态", exact=True).click()
            expect(page.locator("#wiki-operations")).to_contain_text("EDIT_CONFLICT")
            assert not k.approved(revised_2)
            assert not k.approved(revised_3)

            # 3b) 刷新后明确核对并勾选最新候选 revised_3，真实批量审核通过（正例验证）
            latest_box = page.locator(f'[data-batch-object="{object_id}"]')
            expect(latest_box).to_have_attribute("data-batch-version", revised_3)
            expect(latest_box).not_to_be_checked()
            latest_box.check()
            page.locator("#wiki-batch-reason").fill("已刷新核对第四版虚构候选标题及依据")
            page.locator("#wiki-batch-confirm").check()
            page.locator('[data-batch="review"]').click()
            wait_until(lambda: k.approved(revised_3))
            assert not k.approved(revised_2)

            # 4) 撤回正式审核后：领域计数、列表、专题详情、对象详情、编纂选项与发布判定一致
            k.review(initial, "withdrawn", "虚构测试：撤回当前审核")
            page.locator("#wiki-refresh").click()
            page.locator('[data-tab="items"]').click()
            expect(page.locator("#wiki-list")).to_contain_text("正式审核已撤回")

            page.locator('[data-tab="pages"]').click()
            expect(page.locator("#wiki-list")).to_contain_text("依赖受限")

            page.locator('[data-tab="domains"]').click()
            topic_card = page.locator('[data-topic="cit-conditions"]').locator("xpath=..")
            expect(topic_card).to_contain_text("0 项可用内容")
            expect(topic_card).to_contain_text("2 项待核")
            expect(topic_card).to_contain_text("0 项候选")

            page.locator('[data-topic="cit-conditions"]').click()
            expect(page.locator("#wiki-detail")).not_to_contain_text("正式版本可阅读")
            expect(page.locator("#wiki-detail")).to_contain_text("正式审核已撤回")

            page.locator(f'#wiki-detail [data-object="{object_id}"]').click()
            expect(page.locator("#wiki-detail")).to_contain_text("正式版本不可用")
            expect(page.locator("#wiki-detail")).to_contain_text("人工审核 已撤回")
            expect(page.locator("#wiki-detail")).to_contain_text("发布历史版本（当前受限）")

            # 加工与维护的“使用正式知识”模式不得再列出已撤回的正式版本
            page.locator(".wiki-management summary").click()
            page.locator("#wiki-job-form [name=output_mode]").select_option("candidate")
            expect(page.locator(f'#wiki-knowledge input[value="{initial}"]')).to_have_count(0)

            assert k.formally_available(object_id) is False
            assert k.formally_available(page_object_id) is False
            assert k.dependency(page_v1) == "blocked"
            assert not errors
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            browser.close()
    finally:
        stop_owned(k.root)
        server.should_exit = True
        thread.join(5)
