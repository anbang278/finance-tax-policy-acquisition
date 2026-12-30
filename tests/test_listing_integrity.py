"""列表分页与数量完整性离线回归测试（仅使用虚构样本与临时目录）。"""

from __future__ import annotations

import contextlib
import json
from datetime import date
from importlib.resources import files
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from ftr.adapters.chinatax import ChinataxAdapter
from ftr.config import RuntimeSettings, load_sources
from ftr.diagnostics import task_report
from ftr.evidence import EvidenceStore
from ftr.models import TaskRequest
from ftr.network import BoundedClient, BrowserSessionClient
from ftr.repository import Repository
from ftr.rule_repair import activate, failure_context, submit
from ftr.rule_repair import test_candidate as verify_candidate
from ftr.rules import Rules, StructureDrift, extract_listing
from ftr.runtime import Collector

TAX_LIST_URL = "https://fgk.chinatax.gov.cn/getFileListByCodeId"


def tax_item(index: int, *, date_str: str = "2026-09-01", url: str | None = None) -> dict:
    return {
        "url": url or f"https://fgk.chinatax.gov.cn/zcfgk/c100012/c{index:04d}/content.html",
        "title": f"虚构税务通知第{index}号",
        "domainMetaList": [{"resultList": [{"key": "writtendate", "value": date_str}]}],
    }


def tax_payload(
    *,
    total: object,
    page: object = 1,
    rows: object = 10,
    items: object = None,
    code: object = 200,
    data_key: str = "data",
    extra_data: dict | None = None,
) -> bytes:
    data: dict = {
        "total": total,
        "page": page,
        "rows": rows,
        "results": [] if items is None else items,
    }
    if extra_data:
        data.update(extra_data)
    return json.dumps({"code": code, "results": {data_key: data}}, ensure_ascii=False).encode()


def tax_detail(title: str = "虚构税务通知") -> bytes:
    return (
        f"<div class='detials'><h3>{title}</h3>"
        "<div class='arctips'>现行有效 成文日期：2026-09-01</div>"
        "<div class='arc_cont'><p>第一条 虚构离线测试正文内容。</p></div></div>"
    ).encode()


def make_tax_request(**kwargs) -> TaskRequest:
    defaults = {
        "source_ids": ["chinatax"],
        "date_from": date(2026, 9, 1),
        "date_to": date(2026, 9, 30),
    }
    defaults.update(kwargs)
    return TaskRequest(**defaults)


@contextlib.contextmanager
def offline_tax_collector(
    root,
    *,
    post_form_fn,
    detail_fn=None,
    page_size: int = 10,
    rule_overrides: dict[str, Rules] | None = None,
):
    def fake_bootstrap(self):
        self.list_url = TAX_LIST_URL
        self.channel_id = "offlinechannel"
        self.code_id = ""
        self.page_size = page_size

    settings = RuntimeSettings(
        data_dir=root,
        network={"proxy_mode": "direct", "interval_seconds": 0},
        browser={"headless": True},
    )
    get_fn = detail_fn or (lambda _self, url: (tax_detail(), url, "text/html"))
    with (
        contextlib.closing(Collector(root, settings, rule_overrides=rule_overrides)) as collector,
        patch("ftr.runtime.sync_playwright", return_value=MagicMock()),
        patch("ftr.runtime.launch_browser", return_value=(MagicMock(), "mock")),
        patch("ftr.runtime.check_url", return_value="fgk.chinatax.gov.cn"),
        patch.object(ChinataxAdapter, "_bootstrap", fake_bootstrap),
        patch.object(BrowserSessionClient, "post_form", post_form_fn),
        patch.object(BrowserSessionClient, "get", get_fn),
    ):
        yield collector


# --- 1. 单页规则与税务适配器正反例 ---


def test_nonzero_total_with_empty_results_raises_and_collector_marks_incomplete(tmp_path):
    """P0-03 核心反例：total=1 rows=10 page=1 results=[] 不得报完成，须留证与检查点且恢复后可续跑。"""
    raw = tax_payload(total=1, page=1, rows=10, items=[])
    recovered_raw = tax_payload(total=1, page=1, rows=10, items=[tax_item(1)])
    entry = load_sources().sources["chinatax"].entry

    with pytest.raises(StructureDrift):
        extract_listing(Rules(source_id="chinatax"), raw, entry, 1)

    with offline_tax_collector(
        tmp_path,
        post_form_fn=lambda _self, url, _data: (raw, url, "application/json"),
    ) as collector:
        result = collector.collect(make_tax_request())
        task_id = result.task_id
        assert result.status == "PARTIAL"
        report = result.data["report"]
        assert report["completion"]["coverage"] == "INCOMPLETE"
        assert report["unseen_matches"] is None
        source = report["sources"][0]
        assert source["discovery_done"] is False
        assert source["coverage"] == "UNKNOWN_REMAINDER"
        assert source["next_page"] == 1
        assert source["unseen_matches"] is None
        assert len(result.data["failure_ids"]) == 1
        failure = report["failures"][0]
        assert failure["category"] == "STRUCTURE_DRIFT"
        assert failure["certainty"] == "confirmed"
        assert failure["details"]["integrity_code"] == "LISTING_EMPTY_NONZERO_TOTAL"
        evidence_id = failure["details"]["evidence_id"]
        assert evidence_id
        evidence = collector.repo.get_evidence(evidence_id)
        assert collector.evidence.read(evidence) == raw
        assert (
            collector.repo.db.execute(
                "SELECT COUNT(*) FROM listing_pages WHERE task_id=?", (task_id,)
            ).fetchone()[0]
            == 0
        )

    # 官网恢复正常返回 1 条后，从保留的 next_page=1 检查点续跑须顺利完成且不卡死
    with offline_tax_collector(
        tmp_path,
        post_form_fn=lambda _self, url, _data: (recovered_raw, url, "application/json"),
    ) as collector2:
        resumed = collector2.resume(task_id)
        assert resumed.status == "WAITING_DECISION"
        rep2 = resumed.data["report"]
        assert rep2["completion"]["coverage"] == "COMPLETE"
        assert rep2["completion"]["downloads"] == "COMPLETE"
        assert rep2["unseen_matches"] == 0
        assert rep2["active_failure_count"] == 0
        assert rep2["sources"][0]["documents_saved"] == 1


def test_total_zero_valid_empty_column_completes_empty(tmp_path):
    """保留 total=0, page=1, results=[] 的合法真空路径。"""
    raw = tax_payload(total=0, page=1, rows=10, items=[])
    entry = load_sources().sources["chinatax"].entry

    refs, next_page = extract_listing(Rules(source_id="chinatax"), raw, entry, 1)
    assert refs == []
    assert next_page is None

    with offline_tax_collector(
        tmp_path,
        post_form_fn=lambda _self, url, _data: (raw, url, "application/json"),
    ) as collector:
        result = collector.collect(make_tax_request())
        assert result.status == "COMPLETED_EMPTY"
        report = result.data["report"]
        assert report["completion"]["coverage"] == "COMPLETE"
        assert report["unseen_matches"] == 0
        assert report["sources"][0]["discovery_done"] is True
        assert report["failures"] == []
        assert (
            collector.repo.db.execute(
                "SELECT COUNT(*) FROM listing_pages WHERE task_id=?", (result.task_id,)
            ).fetchone()[0]
            == 1
        )


@pytest.mark.parametrize(
    "payload_kwargs,request_page,request_size",
    [
        # total=0 但返回了条目
        ({"total": 0, "page": 1, "rows": 10, "items": [tax_item(1)]}, 1, 10),
        # total=0 但请求页码大于 1
        ({"total": 0, "page": 2, "rows": 10, "items": []}, 2, 10),
        # 末页缺行（首页即末页）：total=5 只返回 3 条
        ({"total": 5, "page": 1, "rows": 10, "items": [tax_item(i) for i in range(1, 4)]}, 1, 10),
        # 末页缺行（第 2 页末页）：total=15, rows=10, page=2 只返回 3 条
        (
            {"total": 15, "page": 2, "rows": 10, "items": [tax_item(i) for i in range(11, 14)]},
            2,
            10,
        ),
        # 整除末页缺行：total=10, rows=10, page=1 只返回 9 条
        ({"total": 10, "page": 1, "rows": 10, "items": [tax_item(i) for i in range(1, 10)]}, 1, 10),
        # 条目数超过 total：total=1 返回 2 条
        ({"total": 1, "page": 1, "rows": 10, "items": [tax_item(1), tax_item(2)]}, 1, 10),
        # 末页条目数超过剩余总数：total=12, page=2 返回 3 条
        ({"total": 12, "page": 2, "rows": 10, "items": [tax_item(i) for i in range(1, 4)]}, 2, 10),
        # 页码超出总页数：total=10, rows=10, page=2
        ({"total": 10, "page": 2, "rows": 10, "items": []}, 2, 10),
        ({"total": 10, "page": 2, "rows": 10, "items": [tax_item(1)]}, 2, 10),
        # 返回页码与请求页码不一致
        ({"total": 20, "page": 1, "rows": 10, "items": [tax_item(i) for i in range(1, 11)]}, 2, 10),
        # 返回页容量与请求页容量不一致
        ({"total": 5, "page": 1, "rows": 20, "items": [tax_item(i) for i in range(1, 6)]}, 1, 10),
        # 单页内 URL 重复（规范化后重复，试图凑够 total=2）
        (
            {
                "total": 2,
                "page": 1,
                "rows": 10,
                "items": [
                    tax_item(1, url="https://fgk.chinatax.gov.cn/zcfgk/c100012/c0001/content.html"),
                    tax_item(
                        2,
                        url="https://www.chinatax.gov.cn/zcfgk/c100012/c0001/content.html#top",
                    ),
                ],
            },
            1,
            10,
        ),
        # bool/float/负数 total 或 rows
        ({"total": True, "page": 1, "rows": 10, "items": [tax_item(1)]}, 1, 10),
        ({"total": False, "page": 1, "rows": 10, "items": []}, 1, 10),
        ({"total": 1.5, "page": 1, "rows": 10, "items": [tax_item(1)]}, 1, 10),
        ({"total": -1, "page": 1, "rows": 10, "items": []}, 1, 10),
        ({"total": 1, "page": 1, "rows": True, "items": [tax_item(1)]}, 1, 1),
    ],
)
def test_single_page_inconsistent_counts_and_pagination_rejected(
    payload_kwargs, request_page, request_size
):
    raw = tax_payload(**payload_kwargs)
    entry = load_sources().sources["chinatax"].entry
    with pytest.raises(StructureDrift):
        extract_listing(Rules(source_id="chinatax"), raw, entry, request_page, request_size)


def test_missing_page_or_rows_fields_are_not_silently_defaulted():
    """响应缺失 page 或 rows 字段时，不得静默回退到请求值。"""
    entry = load_sources().sources["chinatax"].entry
    no_page = json.dumps(
        {"code": 200, "results": {"data": {"total": 1, "rows": 10, "results": [tax_item(1)]}}}
    ).encode()
    no_rows = json.dumps(
        {"code": 200, "results": {"data": {"total": 1, "page": 1, "results": [tax_item(1)]}}}
    ).encode()
    with pytest.raises(StructureDrift):
        extract_listing(Rules(source_id="chinatax"), no_page, entry, 1, 10)
    with pytest.raises(StructureDrift):
        extract_listing(Rules(source_id="chinatax"), no_rows, entry, 1, 10)


def test_chinatax_adapter_rejects_mismatched_rows_and_preserves_last_response(monkeypatch):
    monkeypatch.setattr("ftr.adapters.chinatax.check_url", lambda *_: "fgk.chinatax.gov.cn")
    bad_raw = tax_payload(total=2, page=1, rows=20, items=[tax_item(1), tax_item(2)])

    class FakeClient:
        def set_browser_session(self, headers, cookies):
            pass

        def post_form(self, url, data):
            return bad_raw, url, "application/json"

    response = SimpleNamespace(
        status=200,
        request=SimpleNamespace(
            url=TAX_LIST_URL,
            post_data="codeId=&channelId=abc123&page=1&size=10",
            headers={},
        ),
    )
    page = SimpleNamespace(
        expect_response=lambda *_a, **_kw: contextlib.nullcontext(SimpleNamespace(value=response)),
        goto=lambda *_a, **_kw: SimpleNamespace(status=200),
        context=SimpleNamespace(cookies=list),
    )
    adapter = ChinataxAdapter(load_sources().sources["chinatax"], page, FakeClient())
    with pytest.raises(StructureDrift):
        adapter.discover(1)
    assert adapter.last_response is not None
    assert adapter.last_response[0] == bad_raw


# --- 2. 跨页完整性：跨页重复、总数增删、累计覆盖假阳性、页码进度 ---


def test_cross_page_duplicate_items_rejected_even_when_raw_bytes_differ(tmp_path):
    """第 2 页 page=2 导致原始字节哈希不同，但条目与第 1 页重复，须拦截且不报完成。"""
    pages = {
        1: tax_payload(total=12, page=1, rows=10, items=[tax_item(i) for i in range(1, 11)]),
        # 第 2 页包含第 1 页已有的条目 10，试图凑够 2 条末页
        2: tax_payload(total=12, page=2, rows=10, items=[tax_item(10), tax_item(11)]),
    }
    with offline_tax_collector(
        tmp_path,
        post_form_fn=lambda _self, url, data: (pages[int(data["page"])], url, "application/json"),
    ) as collector:
        result = collector.collect(make_tax_request())
        assert result.status == "PARTIAL"
        report = result.data["report"]
        assert report["completion"]["coverage"] == "INCOMPLETE"
        assert report["unseen_matches"] is None
        assert report["sources"][0]["discovery_done"] is False
        assert report["sources"][0]["next_page"] == 2
        assert report["sources"][0]["pages_scanned"] == 1
        assert len(report["failures"]) == 1
        assert report["failures"][0]["category"] == "STRUCTURE_DRIFT"
        ev = collector.repo.get_evidence(report["failures"][0]["details"]["evidence_id"])
        assert collector.evidence.read(ev) == pages[2]


@pytest.mark.parametrize("second_total,second_count", [(15, 5), (11, 1)])
def test_total_drift_across_pages_stops_without_false_complete(
    tmp_path, second_total, second_count
):
    """翻页期间总数增加或减少，即使第 2 页单页自洽且无重复，也须阻止宣告完成。"""
    pages = {
        1: tax_payload(total=12, page=1, rows=10, items=[tax_item(i) for i in range(1, 11)]),
        2: tax_payload(
            total=second_total,
            page=2,
            rows=10,
            items=[tax_item(i) for i in range(101, 101 + second_count)],
        ),
    }
    with offline_tax_collector(
        tmp_path,
        post_form_fn=lambda _self, url, data: (pages[int(data["page"])], url, "application/json"),
    ) as collector:
        result = collector.collect(make_tax_request())
        assert result.status == "PARTIAL"
        report = result.data["report"]
        assert report["completion"]["coverage"] == "INCOMPLETE"
        assert report["unseen_matches"] is None
        assert report["sources"][0]["next_page"] == 2
        assert report["failures"][0]["category"] == "STRUCTURE_DRIFT"
        assert report["failures"][0]["certainty"] == "confirmed"


def test_short_non_last_page_cannot_claim_complete_on_last_page(tmp_path):
    """前页缺行但末页凑齐局部条数，末页累计唯一条目数小于 total 时不得假阳性完成。"""
    pages = {
        # 第 1 页只有 6 条（缺 4 条）
        1: tax_payload(total=12, page=1, rows=10, items=[tax_item(i) for i in range(1, 7)]),
        # 第 2 页正常 2 条（单页符合 12-10=2），但累计仅 8 != 12
        2: tax_payload(total=12, page=2, rows=10, items=[tax_item(11), tax_item(12)]),
    }
    with offline_tax_collector(
        tmp_path,
        post_form_fn=lambda _self, url, data: (pages[int(data["page"])], url, "application/json"),
    ) as collector:
        result = collector.collect(make_tax_request())
        assert result.status == "PARTIAL"
        report = result.data["report"]
        assert report["completion"]["coverage"] == "INCOMPLETE"
        assert report["unseen_matches"] is None
        assert report["sources"][0]["discovery_done"] is False
        assert report["sources"][0]["next_page"] == 2
        assert report["failures"][0]["category"] == "STRUCTURE_DRIFT"


def test_checkpoint_page_jump_and_rewind_are_rejected(tmp_path):
    """检查点跳页或倒退（与 listing_pages 不一致）须拦截并保持未完成。"""
    page1 = tax_payload(total=25, page=1, rows=10, items=[tax_item(i) for i in range(1, 11)])
    page3 = tax_payload(total=25, page=3, rows=10, items=[tax_item(i) for i in range(21, 26)])
    pages = {1: page1, 3: page3}

    with offline_tax_collector(
        tmp_path,
        post_form_fn=lambda _self, url, data: (pages[int(data["page"])], url, "application/json"),
    ) as collector:
        first = collector.collect(make_tax_request(max_pages=1))
        assert first.status == "PARTIAL"
        task_id = first.task_id

        # 人为制造跳页检查点（已有 page=1，却跳到 next_page=3）
        collector.repo.db.execute(
            "UPDATE source_runs SET next_page=3 WHERE task_id=? AND source_id='chinatax'",
            (task_id,),
        )
        collector.repo.db.commit()
        jumped = collector.resume(task_id)
        assert jumped.status == "PARTIAL"
        assert jumped.data["report"]["completion"]["coverage"] == "INCOMPLETE"
        assert jumped.data["report"]["failures"][-1]["category"] == "STRUCTURE_DRIFT"

        # 人为制造倒退检查点（已有 page=1，却倒退到 next_page=1）
        collector.repo.db.execute(
            "UPDATE source_runs SET next_page=1 WHERE task_id=? AND source_id='chinatax'",
            (task_id,),
        )
        collector.repo.db.commit()
        rewound = collector.resume(task_id)
        assert rewound.status == "PARTIAL"
        assert rewound.data["report"]["completion"]["coverage"] == "INCOMPLETE"
        assert rewound.data["report"]["failures"][-1]["category"] == "STRUCTURE_DRIFT"

        # 人为制造非法 next_page=0（且未完成）
        collector.repo.db.execute(
            "UPDATE source_runs SET next_page=0 WHERE task_id=? AND source_id='chinatax'",
            (task_id,),
        )
        collector.repo.db.commit()
        zero_page = collector.resume(task_id)
        assert zero_page.status == "PARTIAL"
        assert zero_page.data["report"]["completion"]["coverage"] == "INCOMPLETE"
        assert zero_page.data["report"]["failures"][-1]["details"]["integrity_code"] == (
            "LISTING_PROGRESS_ERROR"
        )


def test_mid_page_short_rows_blocks_before_advancing_and_recovers_on_resume(tmp_path):
    """三页列表第 2 页临时缺行时应停在第 2 页留证，恢复后续跑不卡死并完成覆盖。"""
    p1 = tax_payload(total=25, page=1, rows=10, items=[tax_item(i) for i in range(1, 11)])
    p2_short = tax_payload(total=25, page=2, rows=10, items=[tax_item(i) for i in range(11, 16)])
    p2_good = tax_payload(total=25, page=2, rows=10, items=[tax_item(i) for i in range(11, 21)])
    p3_good = tax_payload(total=25, page=3, rows=10, items=[tax_item(i) for i in range(21, 26)])

    state = {"p2": p2_short}

    def respond(_self, url, data):
        p = int(data["page"])
        body = {1: p1, 2: state["p2"], 3: p3_good}[p]
        return body, url, "application/json"

    with offline_tax_collector(tmp_path, post_form_fn=respond) as c1:
        r1 = c1.collect(make_tax_request())
        task_id = r1.task_id
        assert r1.status == "PARTIAL"
        rep1 = r1.data["report"]
        assert rep1["completion"]["coverage"] == "INCOMPLETE"
        assert rep1["unseen_matches"] is None
        assert rep1["sources"][0]["next_page"] == 2
        assert rep1["sources"][0]["pages_scanned"] == 1
        assert "完整性" in rep1["sources"][0]["coverage_reason"]
        assert rep1["failures"][0]["label"] == "列表分页或数量完整性异常"

    state["p2"] = p2_good
    with offline_tax_collector(tmp_path, post_form_fn=respond) as c2:
        r2 = c2.resume(task_id)
        assert r2.status == "WAITING_DECISION"
        rep2 = r2.data["report"]
        assert rep2["completion"]["coverage"] == "COMPLETE"
        assert rep2["unseen_matches"] == 0
        assert rep2["active_failure_count"] == 0
        assert rep2["sources"][0]["pages_scanned"] == 3
        assert rep2["sources"][0]["documents_saved"] == 25


def test_cross_process_resume_detects_rows_page_size_change(tmp_path):
    """跨进程续跑时官网页容量从 10 变为 20，须拦截避免跳过条目并保留原件。"""
    p1 = tax_payload(total=25, page=1, rows=10, items=[tax_item(i) for i in range(1, 11)])
    p2_resized = tax_payload(total=25, page=2, rows=20, items=[tax_item(i) for i in range(21, 26)])

    with offline_tax_collector(
        tmp_path,
        page_size=10,
        post_form_fn=lambda _self, url, _data: (p1, url, "application/json"),
    ) as c1:
        r1 = c1.collect(make_tax_request(max_pages=1))
        task_id = r1.task_id
        assert r1.status == "PARTIAL"

    with offline_tax_collector(
        tmp_path,
        page_size=20,
        post_form_fn=lambda _self, url, _data: (p2_resized, url, "application/json"),
    ) as c2:
        r2 = c2.resume(task_id)
        assert r2.status == "PARTIAL"
        rep = r2.data["report"]
        assert rep["completion"]["coverage"] == "INCOMPLETE"
        assert rep["unseen_matches"] is None
        assert rep["sources"][0]["next_page"] == 2
        assert rep["failures"][-1]["details"]["integrity_code"] == "LISTING_TOTAL_DRIFT"


# --- 3. 跨进程断点恢复、故障重试不卡死、正常多页完成 ---


def test_cross_process_resume_enforces_integrity_and_recovers_after_fault(tmp_path):
    """正常分批断点恢复 -> 遇故障留证不推进 -> 故障恢复后续跑成功完成且不卡死。"""
    p1 = tax_payload(total=12, page=1, rows=10, items=[tax_item(i) for i in range(1, 11)])
    p2_bad_short = tax_payload(total=12, page=2, rows=10, items=[tax_item(11)])
    p2_bad_drift = tax_payload(
        total=13, page=2, rows=10, items=[tax_item(i) for i in range(11, 14)]
    )
    p2_bad_dup = tax_payload(total=12, page=2, rows=10, items=[tax_item(10), tax_item(12)])
    p2_good = tax_payload(total=12, page=2, rows=10, items=[tax_item(11), tax_item(12)])

    # 批次 1：正常采第 1 页（预算 max_pages=1）
    with offline_tax_collector(
        tmp_path,
        post_form_fn=lambda _self, url, data: (p1, url, "application/json"),
    ) as c1:
        r1 = c1.collect(make_tax_request(max_pages=1))
        task_id = r1.task_id
        assert r1.status == "PARTIAL"
        assert r1.data["report"]["completion"]["coverage"] == "INCOMPLETE"
        assert r1.data["report"]["unseen_matches"] is None
        assert r1.data["report"]["sources"][0]["next_page"] == 2

    # 批次 2（新 Collector 实例）：第 2 页依次遭遇末页缺行、总数漂移、跨页重复，都须失败且保持 next_page=2
    for bad_payload in (p2_bad_short, p2_bad_drift, p2_bad_dup):
        with offline_tax_collector(
            tmp_path,
            post_form_fn=lambda _self, url, _data, raw=bad_payload: (
                raw,
                url,
                "application/json",
            ),
        ) as c_bad:
            r_bad = c_bad.resume(task_id)
            assert r_bad.status == "PARTIAL"
            assert r_bad.data["report"]["completion"]["coverage"] == "INCOMPLETE"
            assert r_bad.data["report"]["unseen_matches"] is None
            assert r_bad.data["report"]["sources"][0]["next_page"] == 2
            assert r_bad.data["report"]["sources"][0]["pages_scanned"] == 1

    # 批次 3（新 Collector 实例）：服务端恢复正常返回第 2 页，应顺利续跑完成并清除历史 discover 故障
    with offline_tax_collector(
        tmp_path,
        post_form_fn=lambda _self, url, data: (
            p2_good if int(data["page"]) == 2 else pytest.fail("不得重抓已保存的第 1 页"),
            url,
            "application/json",
        ),
    ) as c_good:
        r_ok = c_good.resume(task_id)
        assert r_ok.status == "WAITING_DECISION"
        report = r_ok.data["report"]
        assert report["completion"]["coverage"] == "COMPLETE"
        assert report["completion"]["downloads"] == "COMPLETE"
        assert report["unseen_matches"] == 0
        assert report["active_failure_count"] == 0
        assert report["sources"][0]["discovery_done"] is True
        assert report["sources"][0]["pages_scanned"] == 2
        assert report["sources"][0]["documents_saved"] == 12


def test_legacy_resume_without_listing_page_audit_still_detects_total_drift(tmp_path):
    """兼容旧任务：即使 audit 中没有 listing_page 记录，也从 listing_pages 原件证据重建基线。"""
    p1 = tax_payload(total=12, page=1, rows=10, items=[tax_item(i) for i in range(1, 11)])
    p2_drift = tax_payload(total=11, page=2, rows=10, items=[tax_item(11)])

    with offline_tax_collector(
        tmp_path,
        post_form_fn=lambda _self, url, _data: (p1, url, "application/json"),
    ) as c1:
        r1 = c1.collect(make_tax_request(max_pages=1))
        task_id = r1.task_id
        # 模拟历史版本任务：删除新增的 listing_page 审计，仅保留 listing_pages + evidence
        c1.repo.db.execute("DELETE FROM audit WHERE event='listing_page'")
        c1.repo.db.commit()

    with offline_tax_collector(
        tmp_path,
        post_form_fn=lambda _self, url, _data: (p2_drift, url, "application/json"),
    ) as c2:
        r2 = c2.resume(task_id)
        assert r2.status == "PARTIAL"
        assert r2.data["report"]["completion"]["coverage"] == "INCOMPLETE"
        assert r2.data["report"]["sources"][0]["next_page"] == 2
        assert r2.data["report"]["failures"][-1]["category"] == "STRUCTURE_DRIFT"


def test_mof_total_pages_drift_and_cross_page_duplicate_rejected(tmp_path, monkeypatch):
    """财政部列表在翻页中总页数漂移或跨页重复同样须阻止假完成，恢复后可续跑完成。"""
    entry = load_sources().sources["mof"].entry
    p1 = (
        '<ul><li><a href="https://kjs.mof.gov.cn/zhengcefabu/202609/t20260901_1.htm">财政通知1</a>'
        "<span>2026-09-01</span></li></ul><script>var countPage = 2</script>"
    ).encode()
    p2_dup = (
        '<ul><li><a href="https://kjs.mof.gov.cn/zhengcefabu/202609/t20260901_1.htm">财政通知1重印</a>'
        "<span>2026-09-01</span></li></ul><script>var countPage = 2</script>"
    ).encode()
    p2_drift = (
        '<ul><li><a href="https://kjs.mof.gov.cn/zhengcefabu/202609/t20260902_2.htm">财政通知2</a>'
        "<span>2026-09-02</span></li></ul><script>var countPage = 3</script>"
    ).encode()
    p2_good = (
        '<ul><li><a href="https://kjs.mof.gov.cn/zhengcefabu/202609/t20260902_2.htm">财政通知2</a>'
        "<span>2026-09-02</span></li></ul><script>var countPage = 2</script>"
    ).encode()
    detail = '<h2>财政通知</h2><div class="TRS_Editor"><p>第一条 财政正文。</p></div>'.encode()

    state = {"p2": p2_dup}

    def fake_get(_self, url):
        if url == entry:
            return p1, url, "text/html"
        if url == entry + "index_1.htm":
            return state["p2"], url, "text/html"
        return detail, url, "text/html"

    monkeypatch.setattr(BoundedClient, "get", fake_get)
    monkeypatch.setattr("ftr.runtime.check_url", lambda *_: "www.mof.gov.cn")

    with contextlib.closing(
        Collector(tmp_path, RuntimeSettings(data_dir=tmp_path, network={"proxy_mode": "direct"}))
    ) as collector:
        r1 = collector.collect(
            TaskRequest(source_ids=["mof"], date_from=date(2026, 9, 1), date_to=date(2026, 9, 30))
        )
        assert r1.status == "PARTIAL"
        assert r1.data["report"]["completion"]["coverage"] == "INCOMPLETE"
        assert r1.data["report"]["sources"][0]["next_page"] == 2

        state["p2"] = p2_drift
        r2 = collector.resume(r1.task_id)
        assert r2.status == "PARTIAL"
        assert r2.data["report"]["completion"]["coverage"] == "INCOMPLETE"
        assert r2.data["report"]["sources"][0]["next_page"] == 2

        state["p2"] = p2_good
        r3 = collector.resume(r1.task_id)
        assert r3.status == "WAITING_DECISION"
        assert r3.data["report"]["completion"]["coverage"] == "COMPLETE"
        assert r3.data["report"]["unseen_matches"] == 0
        assert r3.data["report"]["sources"][0]["documents_saved"] == 2


# --- 4. 受限规则不得跳过完整性校验 ---


def test_custom_bounded_rules_cannot_bypass_listing_integrity(tmp_path):
    """自定义受限规则在直接解析、Collector 运行与 rule_repair 门禁中均不得跳过完整性校验。"""
    custom_rules = Rules(
        source_id="chinatax",
        data_path="results.customData",
        items_key="list",
        total_key="count",
        rows_key="size",
        page_key="pageNo",
    )
    entry = load_sources().sources["chinatax"].entry

    # 自定义字段下 total=1, list=[] 依然必须拒绝
    bad_empty = json.dumps(
        {
            "code": 200,
            "results": {"customData": {"count": 1, "pageNo": 1, "size": 10, "list": []}},
        }
    ).encode()
    with pytest.raises(StructureDrift):
        extract_listing(custom_rules, bad_empty, entry, 1, 10)

    # 自定义字段下末页缺行依然必须拒绝
    bad_short = json.dumps(
        {
            "code": 200,
            "results": {
                "customData": {
                    "count": 3,
                    "pageNo": 1,
                    "size": 10,
                    "list": [tax_item(1), tax_item(2)],
                }
            },
        }
    ).encode()
    with pytest.raises(StructureDrift):
        extract_listing(custom_rules, bad_short, entry, 1, 10)

    # 自定义字段下通过 Collector 运行仍执行完整性校验，不得报完成
    with offline_tax_collector(
        tmp_path / "run",
        post_form_fn=lambda _self, url, _data: (bad_empty, url, "application/json"),
        rule_overrides={"chinatax": custom_rules},
    ) as collector:
        res = collector.collect(make_tax_request())
        assert res.status == "PARTIAL"
        assert res.data["report"]["completion"]["coverage"] == "INCOMPLETE"
        assert res.data["report"]["unseen_matches"] is None


def test_rule_repair_cannot_bypass_nonzero_empty_or_short_last_page_failure(tmp_path):
    """面对 total=1 results=[] 或末页缺行故障，受限规则候选不得通过验证或激活。"""
    root = tmp_path / "data"
    repo = Repository(root)
    try:
        task_id = repo.create_task(make_tax_request())
        bad_raw = tax_payload(
            total=1,
            page=1,
            rows=10,
            items=[],
            extra_data={"zero_alias": 0},
        )
        ev = EvidenceStore(root).save(bad_raw, TAX_LIST_URL, TAX_LIST_URL, "application/json")
        repo.save_evidence(ev)
        fid = repo.add_failure(
            task_id,
            "chinatax",
            "STRUCTURE_DRIFT",
            {
                "stage": "discover",
                "page": 1,
                "rule_version": Rules(source_id="chinatax").version,
                "evidence_id": ev.evidence_id,
            },
        )
        # 试图用 total_key="zero_alias" 把 total=1, results=[] 伪装成 total=0 真空绕过
        tricky_rules = Rules(source_id="chinatax", total_key="zero_alias")
        rule_file = tmp_path / "tricky.json"
        rule_file.write_text(tricky_rules.model_dump_json())
        candidate_id = submit(root, repo, fid, rule_file)["candidate_id"]
        with pytest.raises(ValueError, match="没有实际条目"):
            verify_candidate(root, repo, candidate_id, RuntimeSettings(data_dir=root))

        # 末页缺行故障同样无法靠受限规则绕过
        short_raw = tax_payload(total=3, page=1, rows=10, items=[tax_item(1), tax_item(2)])
        ev2 = EvidenceStore(root).save(short_raw, TAX_LIST_URL, TAX_LIST_URL, "application/json")
        repo.save_evidence(ev2)
        fid2 = repo.add_failure(
            task_id,
            "chinatax",
            "STRUCTURE_DRIFT",
            {
                "stage": "discover",
                "page": 1,
                "rule_version": Rules(source_id="chinatax").version,
                "evidence_id": ev2.evidence_id,
            },
        )
        alt_rules = Rules(source_id="chinatax", rows_key="rows_alt")
        rule_file2 = tmp_path / "alt.json"
        rule_file2.write_text(alt_rules.model_dump_json())
        cand2 = submit(root, repo, fid2, rule_file2)["candidate_id"]
        with pytest.raises(StructureDrift):
            verify_candidate(root, repo, cand2, RuntimeSettings(data_dir=root))
    finally:
        repo.close()


def test_activated_bounded_rule_still_enforces_cross_page_integrity_on_resume(
    tmp_path, monkeypatch
):
    """合法结构漂移经受限规则激活后，后续采集与续跑仍强制执行列表完整性校验。"""
    root = tmp_path / "data"
    sample = next(
        x
        for x in json.loads((files("ftr") / "data/rule-fixtures.json").read_text())
        if x["source_id"] == "chinatax"
    )
    repo = Repository(root)
    try:
        task_id = repo.create_task(make_tax_request())
        drifted = sample["listing"].replace('"data":', '"newData":').encode()
        ev = EvidenceStore(root).save(drifted, TAX_LIST_URL, TAX_LIST_URL, "application/json")
        repo.save_evidence(ev)
        fid = repo.add_failure(
            task_id,
            "chinatax",
            "STRUCTURE_DRIFT",
            {
                "stage": "discover",
                "page": 1,
                "rule_version": Rules(source_id="chinatax").version,
                "evidence_id": ev.evidence_id,
            },
        )
        rules = Rules(source_id="chinatax", data_path="results.newData")
        rule_path = tmp_path / "rule.json"
        rule_path.write_text(rules.model_dump_json())
        cand = submit(root, repo, fid, rule_path)["candidate_id"]

        page1_full = tax_payload(
            total=12,
            page=1,
            rows=10,
            items=[tax_item(i) for i in range(1, 11)],
            data_key="newData",
        )
        page2_bad = tax_payload(
            total=12,
            page=2,
            rows=10,
            items=[],
            data_key="newData",
        )
        page2_good = tax_payload(
            total=12,
            page=2,
            rows=10,
            items=[tax_item(11), tax_item(12)],
            data_key="newData",
        )
        state = {"p2": page2_bad}

        def fake_bootstrap(self):
            self.list_url = TAX_LIST_URL
            self.channel_id = "offlinechannel"
            self.code_id = ""
            self.page_size = 10

        settings = RuntimeSettings(
            data_dir=root,
            network={"proxy_mode": "direct", "interval_seconds": 0},
            browser={"headless": True},
        )
        with (
            patch("ftr.runtime.sync_playwright", return_value=MagicMock()),
            patch("ftr.runtime.launch_browser", return_value=(MagicMock(), "mock")),
            patch("ftr.runtime.check_url", return_value="fgk.chinatax.gov.cn"),
            patch.object(ChinataxAdapter, "_bootstrap", fake_bootstrap),
            patch.object(
                BrowserSessionClient,
                "post_form",
                lambda _self, url, data: (
                    page1_full if int(data["page"]) == 1 else state["p2"],
                    url,
                    "application/json",
                ),
            ),
            patch.object(
                BrowserSessionClient,
                "get",
                lambda _self, url: (tax_detail(), url, "text/html"),
            ),
        ):
            assert verify_candidate(root, repo, cand, settings, live=True)["state"] == (
                "RULE_VERIFIED"
            )
            assert activate(root, repo, cand, settings)["state"] == "RULE_ACTIVE"

            # 规则已激活，继续续跑该任务到第 2 页：若第 2 页空列表，必须拦截不报完成
            with contextlib.closing(Collector(root, settings)) as c_resume:
                r_bad = c_resume.resume(task_id)
                assert r_bad.status == "PARTIAL"
                assert r_bad.data["report"]["completion"]["coverage"] == "INCOMPLETE"
                assert r_bad.data["report"]["sources"][0]["next_page"] == 2
                ctx = failure_context(repo, r_bad.data["failure_ids"][-1])
                assert ctx["category"] == "STRUCTURE_DRIFT"
                assert ctx["context"]["evidence_id"]

                # 第 2 页恢复正常后可顺利完成
                state["p2"] = page2_good
                r_ok = c_resume.resume(task_id)
                assert r_ok.status == "WAITING_DECISION"
                assert r_ok.data["report"]["completion"]["coverage"] == "COMPLETE"
                assert r_ok.data["report"]["completion"]["downloads"] == "COMPLETE"
                assert r_ok.data["report"]["active_failure_count"] == 0
                assert r_ok.data["report"]["unseen_matches"] == 0
                assert task_report(repo.db, task_id)["sources"][0]["documents_saved"] == 12
    finally:
        repo.close()


def test_recovered_page_only_clears_its_own_discovery_failures(tmp_path):
    with contextlib.closing(Repository(tmp_path)) as repo:
        task = repo.create_task(make_tax_request(source_ids=["mof", "chinatax"]))
        ids = []
        for source, stage, page, url in (
            ("chinatax", "discover", 1, None),
            ("chinatax", "discover", 1, TAX_LIST_URL),
            ("chinatax", "discover", 2, TAX_LIST_URL),
            ("chinatax", "discover", 2, None),
            ("mof", "discover", 1, None),
            ("chinatax", "attachment", 1, TAX_LIST_URL),
            ("chinatax", "discover", 1, TAX_LIST_URL + "/other"),
            ("chinatax", "discover", True, None),
        ):
            ids.append(
                repo.add_failure(
                    task, source, "STRUCTURE_DRIFT", {"stage": stage, "page": page, "url": url}
                )
            )
        repo.resolve_failures(task, "chinatax", "discover", TAX_LIST_URL, page=1)
        assert {
            f["failure_id"] for f in task_report(repo.db, task)["failures"] if f["resolved"]
        } == set(ids[:2])
