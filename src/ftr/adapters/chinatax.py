from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit, urlunsplit

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from ftr.config import SourceConfig
from ftr.models import DiscoveredRef
from ftr.network import AccessBlocked, BrowserSessionClient, check_url
from ftr.rules import ListingPageMeta, Rules, extract_listing_page

LIST_PATH = "/getFileListByCodeId"


class ChinataxAdapter:
    source_id = "chinatax"

    def __init__(
        self,
        config: SourceConfig,
        page: Page,
        client: BrowserSessionClient,
        *,
        timeout_seconds: float = 30,
    ):
        self.config = config
        self.page = page
        self.client = client
        self.list_url: str | None = None
        self.channel_id: str | None = None
        self.code_id = ""
        self.page_size = 10
        self.timeout_ms = timeout_seconds * 1000
        self.rules = Rules(source_id="chinatax")
        self.last_request_url: str | None = None
        self.last_response: tuple[bytes, str, str, int] | None = None
        self.last_listing_meta: ListingPageMeta | None = None

    @staticmethod
    def normalize_link(url: str) -> str:
        parsed = urlsplit(url)
        if parsed.hostname == "www.chinatax.gov.cn" and parsed.path.startswith("/zcfgk/"):
            return urlunsplit(("https", "fgk.chinatax.gov.cn", parsed.path, parsed.query, ""))
        return url

    def _bootstrap(self) -> None:
        try:
            with self.page.expect_response(
                lambda r: urlsplit(r.url).path == LIST_PATH and r.request.method == "POST",
                timeout=self.timeout_ms,
            ) as event:
                entry = self.page.goto(
                    self.config.entry, wait_until="domcontentloaded", timeout=self.timeout_ms
                )
            response = event.value
        except PlaywrightTimeout as exc:
            raise AccessBlocked("税务列表请求未出现，可能存在访问限制") from exc
        except PlaywrightError as exc:
            raise RuntimeError("税务站浏览器导航失败") from exc
        if entry is None or entry.status in (401, 403, 429):
            raise AccessBlocked("税务栏目页面访问受限")
        if response.status in (401, 403, 429):
            raise AccessBlocked(f"税务列表访问受限：HTTP {response.status}")
        if response.status != 200:
            raise ValueError(f"税务列表响应异常：HTTP {response.status}")
        request = response.request
        fields = parse_qs(request.post_data or "", keep_blank_values=True)
        channel = fields.get("channelId", [""])[0]
        size = fields.get("size", [""])[0]
        if not re.fullmatch(r"[0-9a-zA-Z]{1,128}", channel) or not size.isdigit():
            raise ValueError("浏览器请求缺少可信栏目参数")
        self.page_size = int(size)
        if not 1 <= self.page_size <= 100:
            raise ValueError("税务列表页容量异常")
        self.code_id = fields.get("codeId", [""])[0]
        self.list_url = request.url
        check_url(self.list_url, self.config.allowed_hosts, getattr(self.client, "proxy", None))
        if urlsplit(self.list_url).path != LIST_PATH:
            raise AccessBlocked("浏览器列表接口路径不在允许范围")
        self.channel_id = channel
        self.client.set_browser_session(request.headers, self.page.context.cookies())

    def ensure_session(self) -> None:
        if self.list_url is None:
            self._bootstrap()

    def discover(self, page_number: int) -> tuple[list[DiscoveredRef], int | None, bytes, str]:
        if (
            isinstance(page_number, bool)
            or not isinstance(page_number, int)
            or not 1 <= page_number <= 10_000
        ):
            raise ValueError("页码必须从 1 开始且不超过 10000")
        self.last_response = None
        self.last_listing_meta = None
        self.ensure_session()
        assert self.list_url is not None and self.channel_id is not None
        self.last_request_url = self.list_url
        raw, final_url, media_type = self.client.post_form(
            self.list_url,
            {
                "codeId": self.code_id,
                "channelId": self.channel_id,
                "page": str(page_number),
                "size": str(self.page_size),
            },
        )
        if final_url != self.list_url:
            raise AccessBlocked("税务列表接口发生非预期跳转")
        self.last_response = (raw, final_url, media_type, page_number)
        result = extract_listing_page(
            self.rules, raw, self.config.entry, page_number, self.page_size
        )
        self.last_listing_meta = result.meta
        return result.refs, result.next_page, raw, media_type
