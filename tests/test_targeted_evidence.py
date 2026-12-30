"""Targeted official-URL entry and evidence-only metadata extraction tests."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest

from ftr.adapters.common import parse_detail
from ftr.config import RuntimeSettings
from ftr.evidence import EvidenceStore
from ftr.models import Attachment, DiscoveredRef, DocumentRecord, DocumentType, TaskRequest, digest
from ftr.network import AccessBlocked, BoundedClient
from ftr.repository import Repository
from ftr.runtime import Collector, data_lock

SAMPLE_TAX_TARGETS = [
    {
        "source_id": "chinatax",
        "url": "https://fgk.chinatax.gov.cn/zcfgk/c100012/c900001/content.html",
        "title": "国家税务总局关于虚构优惠办理办法的公告",
        "document_number": "国家税务总局公告2018年第23号",
        "topic_id": "cit-filing",
        "reason": "虚构定向样本一：核对公告正文与直接附件。",
    },
    {
        "source_id": "chinatax",
        "url": "https://fgk.chinatax.gov.cn/zcfgk/c100012/c900002/content.html",
        "title": "国家税务总局关于虚构预缴申报事项的公告",
        "document_number": "国家税务总局公告2025年第17号",
        "topic_id": "cit-filing",
        "reason": "虚构定向样本二：核对续跑与正文引用隔离。",
    },
]


def _targeted_request(targets: list[dict], **extra) -> TaskRequest:
    payload = {
        "source_ids": list(dict.fromkeys(item["source_id"] for item in targets)),
        "date_from": date(2015, 1, 1),
        "date_to": date(2026, 12, 31),
        "mode": "targeted",
        "official_urls": targets,
        **extra,
    }
    return TaskRequest.model_validate(payload)


def _allow_trusted_hosts(monkeypatch) -> None:
    def check(url, allowed_hosts, *_):
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        if parsed.scheme != "https" or host not in allowed_hosts:
            raise AccessBlocked(f"目标主机或协议未获许可: {url}")
        return host

    monkeypatch.setattr("ftr.runtime.check_url", check)
    monkeypatch.setattr("ftr.network.check_url", check)


def _install_mock_http(monkeypatch, handler):
    calls: list[str] = []
    clients: list[BoundedClient] = []
    original = BoundedClient.__init__

    def init(client, *args, **kwargs):
        original(client, *args, **kwargs)
        trust_env = client._client._trust_env
        client._client.close()
        clients.append(client)

        def dispatch(request: httpx.Request) -> httpx.Response:
            calls.append(str(request.url))
            return handler(request)

        client._client = httpx.Client(transport=httpx.MockTransport(dispatch), trust_env=trust_env)

    monkeypatch.setattr(BoundedClient, "__init__", init)
    return calls, clients


def _collector(tmp_path: Path, **kwargs) -> Collector:
    settings = RuntimeSettings(
        data_dir=tmp_path,
        network={"proxy_mode": "direct", "interval_seconds": 0, "retry_backoff_seconds": 0.01},
        **kwargs,
    )
    return Collector(tmp_path, settings)


def test_targeted_chinatax_uses_direct_http_without_browser_or_listing_session(
    tmp_path, monkeypatch
):
    targets = SAMPLE_TAX_TARGETS
    url_1, url_2 = targets[0]["url"], targets[1]["url"]
    att_url = "https://fgk.chinatax.gov.cn/zcfgk/c100012/c900001/files/catalog.docx"
    pages = {
        url_1: (
            "<div class='detials'><h3>国家税务总局关于虚构优惠办理办法的公告</h3>"
            "<div class='arctips'>字体：【大】【中】【小】 现行有效 "
            "发文字号：国家税务总局公告2018年第23号 成文日期：2018-04-25 发布日期：2018-04-26</div>"
            "<div class='arc_cont'>"
            "<p>国家税务总局公告2018年第23号</p>"
            "<p>现将修订后的办法予以发布，《国家税务总局公告2015年第76号》同时废止。</p>"
            "<p style='text-align:right'>国家税务总局</p>"
            "<p style='text-align:right'>2018年4月25日</p>"
            "<a href='files/catalog.docx'>附件：虚构目录.docx</a></div></div>"
        ).encode(),
        att_url: b"fictional-docx-bytes",
        url_2: (
            "<div class='detials'><h3>国家税务总局关于虚构预缴申报事项的公告</h3>"
            "<div class='arctips'>现行有效 成文日期：2025-07-07</div>"
            "<div class='arc_cont'>"
            "<p>国家税务总局公告2025年第17号</p>"
            "<p>现将有关事项公告如下，依据《财税〔2018〕77号》执行。</p>"
            "<p>国家税务总局</p><p>2025年7月7日</p></div></div>"
        ).encode(),
    }

    _allow_trusted_hosts(monkeypatch)
    monkeypatch.setattr("ftr.runtime.sys.platform", "linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setattr(
        "ftr.runtime.sync_playwright",
        lambda: pytest.fail("定向 chinatax 不应初始化 Playwright/Chromium"),
    )
    monkeypatch.setattr(
        "ftr.adapters.chinatax.ChinataxAdapter.ensure_session",
        lambda *_: pytest.fail("定向 chinatax 不应访问列表接口预热"),
    )
    monkeypatch.setattr(
        "ftr.adapters.chinatax.ChinataxAdapter.discover",
        lambda *_: pytest.fail("定向任务不应枚举列表"),
    )

    fail_att = {"once": True}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == att_url and fail_att["once"]:
            fail_att["once"] = False
            return httpx.Response(503, content=b"busy")
        media = "application/octet-stream" if url == att_url else "text/html; charset=utf-8"
        return httpx.Response(200, content=pages[url], headers={"content-type": media})

    calls, clients = _install_mock_http(monkeypatch, handler)
    collector = _collector(tmp_path)
    try:
        first = collector.collect(_targeted_request(targets, idempotency_key="tax-targeted"))
        assert first.data["processed_documents"] == 2
        assert all("/getFileListByCodeId" not in url and "listflfg" not in url for url in calls)
        assert clients and all(not c._client._trust_env for c in clients)

        docs = {
            doc.source_url: doc
            for doc in (
                DocumentRecord.model_validate_json(row[0])
                for row in collector.repo.db.execute("SELECT record_json FROM documents")
            )
        }
        doc1, doc2 = docs[url_1], docs[url_2]
        assert doc1.document_number == "国家税务总局公告2018年第23号"
        assert doc1.issuing_authorities == ["国家税务总局"]
        assert doc1.issued_date == date(2018, 4, 25)
        assert doc1.published_date == date(2018, 4, 26)
        assert doc1.content_stage == "formal"
        assert doc1.quality_state != "validated"
        assert doc1.attachments[0].download_state == "saved"
        assert doc2.document_number == "国家税务总局公告2025年第17号"
        assert doc2.published_date is None and "published_date" not in doc2.field_evidence

        before = len(calls)
        collector.resume(first.task_id)
        assert len(calls) == before
    finally:
        collector.close()


def test_normal_chinatax_listing_keeps_browser_session_path(tmp_path, monkeypatch):
    monkeypatch.setattr("ftr.runtime.sys.platform", "linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setattr(
        "ftr.runtime.sync_playwright", lambda: pytest.fail("缺显示环境前不应直接启动浏览器")
    )
    collector = _collector(tmp_path)
    try:
        result = collector.collect(
            TaskRequest(
                source_ids=["chinatax"],
                date_from=date(2026, 9, 1),
                date_to=date(2026, 9, 2),
                mode="initial",
            )
        )
        assert result.status == "PARTIAL"
        assert any("xvfb-run" in warning for warning in result.warnings)
    finally:
        collector.close()


@pytest.mark.parametrize("status_code", [403, 429])
def test_targeted_chinatax_access_restriction_errors_without_retry_or_bypass(
    tmp_path, monkeypatch, status_code
):
    target = SAMPLE_TAX_TARGETS[0]
    _allow_trusted_hosts(monkeypatch)
    monkeypatch.setattr(
        "ftr.runtime.sync_playwright", lambda: pytest.fail("遇访问限制不应回退启动浏览器")
    )
    calls, _ = _install_mock_http(
        monkeypatch, lambda _req: httpx.Response(status_code, content=b"denied")
    )
    collector = _collector(tmp_path)
    try:
        result = collector.collect(_targeted_request([target]))
        assert result.status == "PARTIAL"
        assert calls == [target["url"]]
        assert "SOURCE_FAILURE" in result.data["stop_reasons"]
        assert (
            collector.repo.db.execute("SELECT category FROM failures").fetchone()[0]
            == "ACCESS_RESTRICTED"
        )
        assert collector.repo.db.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 0
    finally:
        collector.close()


def test_targeted_chinatax_keeps_security_budget_pause_and_lock_gates(tmp_path, monkeypatch):
    _allow_trusted_hosts(monkeypatch)
    monkeypatch.setattr(
        "ftr.runtime.sync_playwright", lambda: pytest.fail("定向安全门禁测试不应启动浏览器")
    )

    # 1. Cross-host redirect is rejected and explicit proxy is preserved.
    calls, clients = _install_mock_http(
        monkeypatch,
        lambda _req: httpx.Response(302, headers={"location": "https://evil.example/hijack.html"}),
    )
    settings = RuntimeSettings(
        data_dir=tmp_path / "redir",
        network={
            "proxy_mode": "explicit",
            "proxy_url": "http://127.0.0.1:7890",
            "interval_seconds": 0,
        },
    )
    c1 = Collector(tmp_path / "redir", settings)
    try:
        res = c1.collect(_targeted_request([SAMPLE_TAX_TARGETS[0]]))
        assert res.status == "PARTIAL" and calls == [SAMPLE_TAX_TARGETS[0]["url"]]
        assert clients[0].proxy == "http://127.0.0.1:7890"
        assert (
            c1.repo.db.execute("SELECT category FROM failures").fetchone()[0] == "ACCESS_RESTRICTED"
        )
    finally:
        c1.close()

    # 2. Pause gate and single-writer lock block execution.
    pdir = tmp_path / "paused"
    calls2, _ = _install_mock_http(monkeypatch, lambda _req: pytest.fail("暂停后不应发请求"))
    c2 = _collector(pdir)
    try:
        tid = c2.repo.create_task(_targeted_request([SAMPLE_TAX_TARGETS[0]]))
        c2.repo.request_stop(tid, cancel=False)
        paused = c2.resume(tid)
        assert paused.status == "PARTIAL" and "PAUSE_REQUESTED" in paused.data["stop_reasons"]
        assert calls2 == []
    finally:
        c2.close()
    with data_lock(pdir), pytest.raises(RuntimeError, match="另一宿主"), data_lock(pdir):
        pass

    # 3. Host revocation stops frozen resume before HTTP.
    with monkeypatch.context() as mp:
        calls_rev, _ = _install_mock_http(mp, lambda _req: pytest.fail("撤销主机后不应发请求"))
        c3 = _collector(tmp_path / "revoked")
        try:
            rtid = c3.repo.create_task(_targeted_request([SAMPLE_TAX_TARGETS[0]]))
            from ftr import config, runtime, sources

            tightened = config.load_sources().model_copy(deep=True)
            tightened.sources["chinatax"].allowed_hosts = ["www.chinatax.gov.cn"]
            for mod in (config, runtime, sources):
                mp.setattr(mod, "load_sources", lambda: tightened)
            rev = c3.resume(rtid)
            assert rev.status == "PARTIAL" and "SOURCE_FAILURE" in rev.data["stop_reasons"]
            assert calls_rev == []
        finally:
            c3.close()

    # 4. Budget stops after one item and resumes cleanly for the second.
    html_body = (
        "<div class='detials'><h3>公告原文</h3><div class='arctips'>现行有效</div>"
        "<div class='arc_cont'><p>国家税务总局公告2018年第23号</p><p>正文内容。</p></div></div>"
    ).encode()
    calls4, _ = _install_mock_http(
        monkeypatch,
        lambda _req: httpx.Response(200, content=html_body, headers={"content-type": "text/html"}),
    )
    c4 = _collector(tmp_path / "budget")
    try:
        part = c4.collect(_targeted_request(SAMPLE_TAX_TARGETS, max_documents=1))
        assert part.status == "PARTIAL" and "BUDGET_REACHED" in part.data["stop_reasons"]
        assert len(calls4) == 1
        done = c4.resume(part.task_id)
        assert done.status in ("WAITING_DECISION", "COMPLETED") and len(calls4) == 2
    finally:
        c4.close()


@pytest.mark.parametrize("body_missing", [True, False])
def test_targeted_chinatax_recover_record_skips_browser_and_rejects_hint_as_original(
    tmp_path, monkeypatch, body_missing
):
    target = SAMPLE_TAX_TARGETS[0]
    att_url = "https://fgk.chinatax.gov.cn/zcfgk/c100012/c900001/files/a.docx"
    _allow_trusted_hosts(monkeypatch)
    monkeypatch.setattr(
        "ftr.runtime.sync_playwright", lambda: pytest.fail("定向补取不应启动 Chromium")
    )
    monkeypatch.setattr(
        "ftr.adapters.chinatax.ChinataxAdapter.ensure_session",
        lambda *_: pytest.fail("定向补取不应预热列表会话"),
    )

    repo = Repository(tmp_path)
    task_id = repo.create_task(_targeted_request([target]))
    seed_ev = EvidenceStore(tmp_path).save(b"seed", target["url"], target["url"], "text/html")
    repo.save_evidence(seed_ev)
    seed_record = DocumentRecord(
        source_id="chinatax",
        source_url=target["url"],
        canonical_url=target["url"],
        listing_title="",
        title="" if body_missing else "原文已保存标题",
        document_type=DocumentType.POLICY_ANNOUNCEMENT,
        listing_date_kind="targeted_no_listing_date",
        body_text="" if body_missing else "已有正文。",
        body_sha256=digest(b"" if body_missing else "已有正文。".encode()),
        evidence_id=seed_ev.evidence_id,
        attachments=[]
        if body_missing
        else [
            Attachment(
                url=att_url,
                label="附件目录.docx",
                content_role="primary",
                download_state="failed",
                extraction_state="failed",
            )
        ],
        limitations=["正文区域未可靠定位"] if body_missing else ["部分附件未保存"],
    )
    record_id, _ = repo.add_document(task_id, seed_record)
    repo.close()

    if body_missing:
        # Detail without own title must reject rather than reusing targeted title hint.
        no_title = (
            "<div class='detials'><div class='arc_cont'>"
            "<p>根据《财政部 税务总局公告2023年第12号》规定执行。</p></div></div>"
        ).encode()
        calls_a, _ = _install_mock_http(
            monkeypatch,
            lambda _req: httpx.Response(
                200, content=no_title, headers={"content-type": "text/html"}
            ),
        )
        c1 = _collector(tmp_path)
        try:
            with pytest.raises(ValueError, match="标题"):
                c1.recover_record(record_id)
            assert calls_a == [target["url"]]
        finally:
            c1.close()

        # Detail citing another number without own number must leave document_number None and quarantine.
        cited_only = (
            "<div class='detials'><h3>详情原件实际标题</h3><div class='arc_cont'>"
            "<p>根据《国家税务总局公告2015年第76号》和《财税〔2018〕77号》执行。</p></div></div>"
        ).encode()
        calls_b, _ = _install_mock_http(
            monkeypatch,
            lambda _req: httpx.Response(
                200, content=cited_only, headers={"content-type": "text/html"}
            ),
        )
        c2 = _collector(tmp_path)
        try:
            result = c2.recover_record(record_id)
            assert result["created"] is True and calls_b == [target["url"]]
            recovered = c2.repo.get_document(result["record_id"])
            assert recovered.title == "详情原件实际标题" and recovered.listing_title == ""
            assert recovered.document_number is None
            assert "document_number" not in recovered.field_evidence
            assert "定向文号与原文未匹配，需核对所选政策身份" in recovered.limitations
            assert recovered.quality_state == "quarantined"
        finally:
            c2.close()
    else:
        calls_att, _ = _install_mock_http(
            monkeypatch,
            lambda _req: httpx.Response(
                200,
                content=b"recovered-attachment",
                headers={"content-type": "application/octet-stream"},
            ),
        )
        c3 = _collector(tmp_path)
        try:
            result = c3.recover_record(record_id)
            assert result["created"] is True and calls_att == [att_url]
            recovered = c3.repo.get_document(result["record_id"])
            assert recovered.attachments[0].download_state == "saved"
            assert recovered.quality_state != "validated"
        finally:
            c3.close()


@pytest.mark.parametrize(
    "source_id,html_doc,expected_title,expected_number,expected_orgs",
    [
        (
            "chinatax",
            (
                "<div class='detials'><h3>关于企业所得税事项的公告</h3><div class='arc_cont'>"
                "<p>根据《财政部 税务总局公告2023年第12号》和《财税〔2018〕77号》有关规定执行。</p></div></div>"
            ),
            "关于企业所得税事项的公告",
            None,
            [],
        ),
        (
            "mof",
            (
                "<h2>关于调整有关政策的通知</h2><div class='TRS_Editor'>"
                "<p>各省、自治区、直辖市财政厅（局）：</p>"
                "<p>按照财税〔2019〕13号执行，以下文件同时废止：</p><p>财税〔2015〕1号</p></div>"
            ),
            "关于调整有关政策的通知",
            None,
            [],
        ),
        (
            "chinatax",
            (
                "<div class='detials'><h3>关于《国家税务总局公告2025年第17号》的政策解读</h3>"
                "<div class='arc_cont'><p>国家税务总局公告2025年第17号</p><p>一、背景说明。</p></div></div>"
            ),
            "关于《国家税务总局公告2025年第17号》的政策解读",
            None,
            [],
        ),
        (
            "mof",
            (
                "<h2>关于废止《某通知》（财税〔2015〕1号）的通知</h2>"
                "<div class='TRS_Editor'><p>经研究决定予以废止。</p></div>"
            ),
            "关于废止《某通知》（财税〔2015〕1号）的通知",
            None,
            [],
        ),
        (
            "mof",
            (
                "<h1>中华人民共和国财政部</h1><h1>中华人民共和国财政部 政策发布</h1>"
                "<div class='TRS_Editor'><p>无正文标题的异常页。</p></div>"
            ),
            "",
            None,
            [],
        ),
        (
            "mof",
            (
                "<h1>中华人民共和国财政部</h1><h2>中华人民共和国财政部令第108号</h2>"
                "<div class='TRS_Editor'><p>现予公布，自2026年1月1日起施行。</p></div>"
            ),
            "中华人民共和国财政部令第108号",
            "中华人民共和国财政部令第108号",
            ["中华人民共和国财政部"],
        ),
        (
            "mof",
            (
                "<h1>中华人民共和国财政部</h1>"
                "<h2>中华人民共和国财政部令第108号——关于修改《某办法》的决定</h2>"
                "<div class='TRS_Editor'><p>现予公布。</p></div>"
            ),
            "中华人民共和国财政部令第108号——关于修改《某办法》的决定",
            "中华人民共和国财政部令第108号",
            ["中华人民共和国财政部"],
        ),
        (
            "mof",
            (
                "<h1>中华人民共和国财政部</h1>"
                "<h2>关于修改《某办法》（中华人民共和国财政部令第80号）的决定</h2>"
                "<div class='TRS_Editor'><p>决定对原办法作相应修改。</p></div>"
            ),
            "关于修改《某办法》（中华人民共和国财政部令第80号）的决定",
            None,
            [],
        ),
        (
            "mof",
            (
                "<h1>中华人民共和国财政部</h1>"
                "<h2>关于公布某管理办法的令（中华人民共和国财政部令第108号）</h2>"
                "<div class='TRS_Editor'><p>现予公布，自2026年1月1日起施行。</p></div>"
            ),
            "关于公布某管理办法的令（中华人民共和国财政部令第108号）",
            "中华人民共和国财政部令第108号",
            ["中华人民共和国财政部"],
        ),
        (
            "chinatax",
            (
                "<div class='detials'><h3>关于发布修订后办法的公告</h3>"
                "<div class='arctips'>字体：【大】【中】【小】 现行有效 国家税务总局公告2018年第23号 发布时间：2018-04-26 10:30:00</div>"
                "<div class='arc_cont'><p>《国家税务总局公告2015年第76号》同时废止。</p></div></div>"
            ),
            "关于发布修订后办法的公告",
            "国家税务总局公告2018年第23号",
            ["国家税务总局"],
        ),
        (
            "mof",
            (
                "<h2>关于进一步支持小微企业发展的公告</h2><div class='TRS_Editor'>"
                "<p style='text-align:center'>财政部 税务总局公告2023年第12号</p>"
                "<p>延续执行《财税〔2018〕77号》有关政策。</p></div>"
            ),
            "关于进一步支持小微企业发展的公告",
            "财政部 税务总局公告2023年第12号",
            ["财政部", "税务总局"],
        ),
    ],
)
def test_title_and_document_number_purity(
    source_id, html_doc, expected_title, expected_number, expected_orgs
):
    url = (
        "https://fgk.chinatax.gov.cn/zcfgk/c100012/c900099/content.html"
        if source_id == "chinatax"
        else "https://szs.mof.gov.cn/zhengcefabu/202608/t20260805_900099.htm"
    )
    ref = DiscoveredRef(
        source_id=source_id,
        url=url,
        listing_title="",
        listing_date_kind="targeted_no_listing_date",
        document_number_hint=None,
        discovered_from="task_request:test",
    )
    raw = html_doc.encode()
    ev = digest(raw)
    record = parse_detail(ref, raw, ev)
    assert record.title == expected_title
    assert record.document_number == expected_number
    assert record.issuing_authorities == expected_orgs
    assert ("document_number" in record.field_evidence) == (expected_number is not None)
    assert ("issuing_authorities" in record.field_evidence) == bool(expected_orgs)
    if expected_number is not None:
        assert record.field_evidence["document_number"] == ev


def test_targeted_prose_citation_cannot_satisfy_expected_number(tmp_path, monkeypatch):
    target = {
        "source_id": "mof",
        "url": "https://szs.mof.gov.cn/zhengcefabu/202608/t20260805_900002.htm",
        "title": "定向提示标题",
        "document_number": "财政部 税务总局公告2023年第12号",
        "topic_id": "cit-small",
        "reason": "验证正文引用不冒充自身文号",
    }
    _allow_trusted_hosts(monkeypatch)
    html_doc = (
        "<h2>真实页面标题</h2><div class='TRS_Editor'>"
        "<p>为落实《财政部 税务总局公告2023年第12号》有关精神，特作如下说明。</p></div>"
    ).encode()
    _install_mock_http(
        monkeypatch,
        lambda _req: httpx.Response(200, content=html_doc, headers={"content-type": "text/html"}),
    )
    collector = _collector(tmp_path)
    try:
        collector.collect(_targeted_request([target]))
        record = DocumentRecord.model_validate_json(
            collector.repo.db.execute("SELECT record_json FROM documents").fetchone()[0]
        )
        assert record.title == "真实页面标题" and record.document_number is None
        assert "定向文号与原文未匹配，需核对所选政策身份" in record.limitations
        assert record.quality_state == "quarantined"
    finally:
        collector.close()


@pytest.mark.parametrize("source_id", ["mof", "chinatax"])
def test_evidence_only_metadata_and_unknown_when_absent(source_id):
    url = (
        "https://fgk.chinatax.gov.cn/zcfgk/c100012/c900010/content.html"
        if source_id == "chinatax"
        else "https://szs.mof.gov.cn/zhengcefabu/202608/t20260805_900010.htm"
    )
    ref = DiscoveredRef(
        source_id=source_id,
        url=url,
        listing_title="",
        listing_date_kind="targeted_no_listing_date",
        discovered_from="task_request:test",
    )

    # 1. Absent metadata remains unknown; never inferred from site or prose effective date.
    sparse = (
        "<div class='detials'><h3>某财税事项说明</h3>"
        "<div class='arctips'>字体：【大】【中】【小】 来源：国家税务总局网站</div>"
        "<div class='arc_cont'><p>本事项自2026年1月1日起执行。</p></div></div>"
        if source_id == "chinatax"
        else "<html><h2>某财税事项说明</h2><div class='meta'>信息来源：财政部网站</div>"
        "<div class='TRS_Editor'><p>本事项自2026年1月1日起执行。</p></div></html>"
    ).encode()
    sparse_rec = parse_detail(ref, sparse, digest(sparse))
    assert sparse_rec.content_stage == "unknown"
    assert sparse_rec.document_number is None and sparse_rec.issuing_authorities == []
    assert sparse_rec.issued_date is None and sparse_rec.published_date is None
    assert not {
        "content_stage",
        "document_number",
        "issuing_authorities",
        "issued_date",
        "published_date",
    }.intersection(sparse_rec.field_evidence)

    # 2. Recognizable draft.
    draft = (
        "<div class='detials'><h3>关于《某办法（征求意见稿）》公开征求意见的通知</h3>"
        "<div class='arctips'>发布日期：2026-06-01</div>"
        "<div class='arc_cont'><p>为完善《财税〔2018〕77号》，现公开征求意见。</p></div></div>"
        if source_id == "chinatax"
        else "<html><head><meta name='PubDate' content='2026-06-01 09:00:00'></head>"
        "<h2>财政部关于《某准则（修订草案征求意见稿）》公开征求意见的函</h2>"
        "<div class='TRS_Editor'><p>现公开征求意见。</p></div></html>"
    ).encode()
    draft_ev = digest(draft)
    draft_rec = parse_detail(ref, draft, draft_ev)
    assert (
        draft_rec.content_stage == "draft" and draft_rec.field_evidence["content_stage"] == draft_ev
    )
    assert draft_rec.published_date == date(2026, 6, 1)
    assert draft_rec.document_number is None and draft_rec.issued_date is None

    # 3. Formal joint policy with explicit evidence (prose prior-consultation wording stays formal).
    formal = (
        "<div class='detials'><h3>关于延续优惠政策的公告</h3>"
        "<div class='arctips'>现行有效 发布日期：2023-08-03</div>"
        "<div class='arc_cont'><p>财政部 税务总局公告2023年第12号</p>"
        "<p>经前期公开征求意见，现将有关政策公告如下。</p>"
        "<p style='text-align:right'>财政部 税务总局</p><p style='text-align:right'>2023年8月2日</p></div></div>"
        if source_id == "chinatax"
        else "<html><head><meta name='PubDate' content='2023-08-03'></head>"
        "<h2>关于延续优惠政策的公告</h2>"
        "<table class='xxgk'><tr><th>发文机关</th><td>财政部 税务总局</td>"
        "<th>发文字号</th><td>财政部 税务总局公告2023年第12号</td></tr>"
        "<tr><th>成文日期</th><td>2023年08月02日</td><th>发布日期</th><td>2023年08月03日</td></tr></table>"
        "<div class='TRS_Editor'><p>经前期公开征求意见，现予公布。</p></div></html>"
    ).encode()
    formal_ev = digest(formal)
    formal_rec = parse_detail(ref, formal, formal_ev)
    assert formal_rec.content_stage == "formal"
    assert formal_rec.document_number == "财政部 税务总局公告2023年第12号"
    assert formal_rec.issuing_authorities == ["财政部", "税务总局"]
    assert formal_rec.issued_date == date(2023, 8, 2)
    assert formal_rec.published_date == date(2023, 8, 3)
    for key in (
        "title",
        "body_text",
        "content_stage",
        "document_number",
        "issuing_authorities",
        "issued_date",
        "published_date",
    ):
        assert formal_rec.field_evidence[key] == formal_ev


def test_normal_listing_legacy_compatibility_and_conflicting_dates():
    tax_ref = DiscoveredRef(
        source_id="chinatax",
        url="https://fgk.chinatax.gov.cn/zcfgk/c100012/c900020/content.html",
        listing_title="列表税务标题",
        listing_date=date(2026, 5, 10),
        listing_date_kind="issued_date",
        document_number_hint="税总函〔2026〕8号",
        discovered_from="listing-evidence-1",
    )
    tax_raw = (
        "<div class='detials'><h3>详情税务标题</h3><div class='arc_cont'><p>正文。</p></div></div>"
    ).encode()
    tax_rec = parse_detail(tax_ref, tax_raw, "detail-ev-1")
    assert tax_rec.issued_date == date(2026, 5, 10)
    assert tax_rec.field_evidence["issued_date"] == "listing-evidence-1"
    assert tax_rec.document_number == "税总函〔2026〕8号"
    assert tax_rec.field_evidence["document_number"] == "listing-evidence-1"

    mof_ref = DiscoveredRef(
        source_id="mof",
        url="https://kjs.mof.gov.cn/zhengcefabu/202608/t20260805_900020.htm",
        listing_title="财政列表标题",
        listing_date=date(2026, 8, 5),
        listing_date_kind="column_date",
        discovered_from="mof-list-ev",
    )
    mof_raw = (
        "<html><h2>关于某事项的通知</h2>"
        "<div class='meta'><span>发布日期：2026-08-05</span><span>发布时间：2026-08-06</span></div>"
        "<div class='TRS_Editor'><p>正文内容。</p></div></html>"
    ).encode()
    mof_rec = parse_detail(mof_ref, mof_raw, "detail-ev-2")
    assert mof_rec.listing_date == date(2026, 8, 5)
    assert mof_rec.field_evidence["listing_date"] == "mof-list-ev"
    assert mof_rec.issued_date is None and mof_rec.published_date is None
    assert "issued_date" not in mof_rec.field_evidence
    assert "published_date" not in mof_rec.field_evidence

    nested_raw = (
        "<html><h2>关于某事项的通知</h2><p class='pub'><span>发布日期：</span>2026-08-05</p>"
        "<div class='TRS_Editor'><p>正文内容。</p></div></html>"
    ).encode()
    nested_rec = parse_detail(mof_ref, nested_raw, "detail-ev-3")
    assert nested_rec.published_date == date(2026, 8, 5)
    assert nested_rec.field_evidence["published_date"] == "detail-ev-3"
