"""使用真实受控客户端和离线传输验证公开检索的授权、预算、采用与停发边界。"""

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import replace
from ipaddress import IPv4Address, IPv6Address, ip_address

import httpx2
import pytest

from agent_contracts.plugins.models import PluginCallContext, PluginConfiguration, PluginResult
from agent_contracts.plugins.source_result import read_result_sources
from agent_contracts.plugins.web import (
    WEB_ENDPOINT,
    WEB_IMPLEMENTATION_REF,
    WEB_PAGE_CHARS,
    WEB_PLUGIN_ID,
    WEB_TOOL_REF,
    WebDeployment,
    WebSearchBatch,
    WebSettlement,
    normalize_web_proposal,
    validate_queries,
    validate_web_result,
    validate_web_url,
    web_page_fingerprint,
    web_request_bytes,
    web_request_digest,
)
from internal_plugins.lyra_web import provider
from internal_plugins.lyra_web.provider import WebProvider, WebRuntime
from safe_upstream import SafeUpstreamJsonClient

_PUBLIC = ".".join(("93", "184", "216", "34"))
_KEY = "synthetic-web-test-key"
_HOST = "docs.example.com"
_CONFIG = PluginConfiguration(
    WEB_PLUGIN_ID, WEB_IMPLEMENTATION_REF, True,
    json.dumps({"auto": True, "sites": {"docs": _HOST}, "allowed_ip_cidrs": [f"{_PUBLIC}/32"]}),
    json.dumps({"api_key": "web-search"}),
)


def _row(number: int, *, text: str | None = "网页内容", host: str = _HOST) -> dict[str, str | None]:
    """构造互不混淆的正文与不可引用的搜索摘要。"""
    return {"title": f"页面 {number}", "url": f"https://{host}/p{number}",
            "raw_content": text, "content": "不可引用的摘要"}


def _response(*rows: object) -> httpx2.Response:
    """提供与搜索服务同形状但无真实数据的正常响应。"""
    return httpx2.Response(200, json={"results": list(rows), "usage": {"credits": 1}})


class _Pilot:
    """只替换 DNS 与网络，记录每次登记、实际传输和结算的次序。"""

    def __init__(self, *responses: httpx2.Response | Exception) -> None:
        self.responses = responses
        self.requests: list[httpx2.Request] = []
        self.events: list[str] = []
        self.receipts: list[WebSettlement] = []
        self.addresses: tuple[IPv4Address | IPv6Address, ...] = (ip_address(_PUBLIC),)
        self.provider = WebProvider(lambda _: _KEY, self.client)
        self.queries: tuple[str, ...] = ("公开规格",)
        self.host: str | None = None

    def client(self) -> SafeUpstreamJsonClient:
        """所有分支仅接入测试传输。"""
        return SafeUpstreamJsonClient(resolver=self.resolve, transport=httpx2.MockTransport(self.send))

    async def resolve(self, host: str, port: int) -> object:
        assert (host, port) == ("api.tavily.com", 443)
        return self.addresses

    async def send(self, request: httpx2.Request) -> httpx2.Response:
        self.events.append("send")
        self.requests.append(request)
        response = self.responses[len(self.requests) - 1]
        if isinstance(response, Exception):
            raise response
        return response

    async def admit(self) -> None:
        self.events.append("admit")

    async def before(self, index: int, digest: str) -> None:
        assert digest == web_request_digest(self.queries[index], self.host)
        self.events.append(f"before-{index}")

    async def settle(self, index: int, receipt: WebSettlement) -> None:
        self.events.append(f"settle-{index}")
        self.receipts.append(receipt)

    def context(self, *, auto: bool = False, seen: frozenset[str] = frozenset()) -> PluginCallContext:
        batch = WebSearchBatch(self.queries, self.host, 3, 5 - len(seen), auto, self.before, self.settle, seen)
        return PluginCallContext("web-call", "3" * 32, asyncio.get_running_loop().time() + 30,
                                 require_admission=self.admit, web=batch)

    async def invoke(self, runtime: WebRuntime, context: PluginCallContext) -> PluginResult:
        return await runtime.invoke(WEB_TOOL_REF, json.dumps({"queries": self.queries}), context)

    def run(self, *, auto: bool = False, seen: frozenset[str] = frozenset()) -> PluginResult:
        async def exercise() -> PluginResult:
            runtime = await self.provider.open(_CONFIG)
            try:
                return await self.invoke(runtime, self.context(auto=auto, seen=seen))
            finally:
                await runtime.aclose()

        return asyncio.run(exercise())


def test_limited_search_binds_exact_bytes_and_publishes_only_original_sources() -> None:
    pilot = _Pilot(
        _response(_row(1, host=f"sub.{_HOST}"), _row(2), _row(3, text=None), _row(4, host="other.example.com")),
        _response(_row(2), _row(5, text="后续正文")),
    )
    pilot.queries = ("公开规格", "兼容说明")
    pilot.host = _HOST
    result = pilot.run()
    assert result.status == "degraded" and result.value_json
    assert "不可引用" not in result.value_json and "其他" not in result.preview_json
    assert "页面 1" not in result.value_json and "页面 4" not in result.preview_json
    value = json.loads(result.value_json)
    pages = value["data"]["pages"]
    assert [page["query_index"] for page in pages] == [0, 1]
    assert [item["title"] for item in value["data"]["candidates"]] == ["页面 3"]
    sources = read_result_sources(value)
    assert [s.path for s in sources] == [("data", "pages", i, "text") for i in range(2)]
    assert all(s.segments == ((0, 4, "original"),) for s in sources)
    assert json.loads(result.preview_json)["source_paths"] == [list(s.path) for s in sources]
    assert pilot.events == ["admit", "before-0", "send", "settle-0", "admit", "before-1", "send", "settle-1"]
    for index, request in enumerate(pilot.requests):
        assert request.method == "POST" and request.url.host == _PUBLIC and request.url.path == "/search"
        assert request.extensions["sni_hostname"] == "api.tavily.com"
        assert set(request.headers) == {
            "host", "accept", "content-type", "accept-encoding", "content-length", "authorization",
        }
        assert request.headers["accept-encoding"] == "identity"
        assert request.headers["authorization"] == f"Bearer {_KEY}"
        assert request.headers["host"] == "api.tavily.com"
        assert request.content == web_request_bytes(pilot.queries[index], _HOST)
        assert json.loads(request.content) == {
            "query": pilot.queries[index], "topic": "general", "search_depth": "basic", "auto_parameters": False,
            "max_results": 5, "include_answer": False, "include_raw_content": "text", "include_images": False,
            "include_favicon": False, "include_published_date": True, "include_usage": True,
            "include_domains": [_HOST], "include_domains_mode": "restrict",
        }
        assert pilot.receipts[index].credits == 1
        assert pilot.receipts[index].pages == (web_page_fingerprint(pages[index]["url"], pages[index]["text"]),)


@pytest.mark.parametrize(("auto", "count", "sizes"), [
    (False, 1, [5]), (True, 1, [3]), (True, 2, [3, 1]), (False, 2, [4, 1]), (True, 3, [3, 1, 1]),
])
def test_remaining_slots_distinguish_confirmed_and_autonomous(
    auto: bool, count: int, sizes: list[int],
) -> None:
    pilot = _Pilot(*(_response(*(_row(i * 5 + n) for n in range(5))) for i in range(count)))
    pilot.queries = ("第一条", "第二条", "第三条")[:count]
    pilot.run(auto=auto)
    assert [len(r.pages) for r in pilot.receipts] == sizes
    for request in pilot.requests:
        values = json.loads(request.content)
        assert values["max_results"] == 5
        assert "include_domains" not in values and "include_domains_mode" not in values


def test_prior_snapshot_and_duplicate_only_word_do_not_consume_new_slots() -> None:
    pilot = _Pilot(_response(_row(1), _row(2)), _response(_row(2)))
    pilot.queries = ("第一条", "第二条")
    result = pilot.run(seen=frozenset({web_page_fingerprint(f"https://{_HOST}/p1", "网页内容")}))
    assert result.status == "success" and [len(r.pages) for r in pilot.receipts] == [1, 0]
    assert result.value_json and len(read_result_sources(json.loads(result.value_json))) == 1


def test_empty_candidates_and_truncated_text_are_distinct() -> None:
    assert _Pilot(_response()).run().status == "empty"
    candidate = _Pilot(_response(_row(1, text=None))).run()
    assert candidate.status == "degraded" and candidate.value_json
    assert read_result_sources(json.loads(candidate.value_json)) == ()
    truncated = _Pilot(_response(_row(1, text="文" * (WEB_PAGE_CHARS + 1)))).run()
    assert truncated.status == "degraded" and truncated.value_json
    page = json.loads(truncated.value_json)["data"]["pages"][0]
    assert page["truncated"] and len(page["text"]) == WEB_PAGE_CHARS and page["queried_at"]


@pytest.mark.parametrize(("fault", "outcome", "status"), [
    (httpx2.ReadTimeout("synthetic"), "unknown", "failed"),
    (httpx2.Response(429, json={}), "responded", "rate_limited"),
    (httpx2.Response(503, json={}), "responded", "failed"),
])
def test_soft_interruption_preserves_completed_prefix_without_retry(
    fault: httpx2.Response | Exception, outcome: str, status: str,
) -> None:
    pilot = _Pilot(_response(_row(1)), fault)
    pilot.queries = ("第一条", "第二条", "第三条")
    result = pilot.run()
    assert result.status == "degraded" and result.value_json and "页面 1" in result.value_json
    assert len(pilot.requests) == 2
    assert pilot.receipts[1].outcome == outcome and pilot.receipts[1].status == status
    assert pilot.receipts[1].credits is None


@pytest.mark.parametrize("fault", [
    _response(_row(2, text=_KEY)), httpx2.Response(401, json={}), httpx2.Response(403, json={}),
    httpx2.Response(200, json={"query": "未授权的词", "results": [_row(2)]}),
    httpx2.Response(302, headers={"location": f"https://{_HOST}"}), _response({"invalid": True}),
    httpx2.Response(200, json={"results": []}, headers={"content-encoding": "x-test"}),
    httpx2.Response(200, content=b"{}", headers={"content-type": "text/html"}),
    _response(*(_row(i) for i in range(6))), _response(_row(2, text="A" * (2 * 1024 * 1024))),
])
def test_hard_failure_discards_all_unpublished_results(fault: httpx2.Response) -> None:
    pilot = _Pilot(_response(_row(1)), fault)
    pilot.queries = ("第一条", "第二条", "第三条")
    result = pilot.run()
    assert result.status == "failed" and result.value_json is None and result.preview_json == "{}"
    assert len(pilot.requests) == 2 and pilot.receipts[1].status in {"unauthorized", "invalid"}


class _Interrupted(httpx2.AsyncByteStream):
    """先给出部分 JSON，再模拟服务在认证失败后断开。"""

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b'{"'
        raise httpx2.ReadError("interrupted")


def test_auth_header_blocks_credential_even_when_body_is_incomplete() -> None:
    pilot = _Pilot(httpx2.Response(401, headers={"content-type": "application/json"}, stream=_Interrupted()))
    result = pilot.run()
    assert result.status == "failed"
    assert pilot.receipts == [WebSettlement("unknown", "unauthorized", response_bytes=2)]
    with pytest.raises(ValueError, match="web_credential_rejected"):
        asyncio.run(pilot.provider.open(_CONFIG))


def test_mixed_public_and_unapproved_dns_candidates_prevent_transmission() -> None:
    pilot = _Pilot()
    pilot.addresses += (ip_address(".".join(("10", "0", "1", "8"))),)
    assert pilot.run().status == "failed"
    assert not pilot.requests and pilot.receipts == [WebSettlement("not_sent", "invalid", response_bytes=0)]


def test_missing_or_mismatched_host_context_and_second_wrong_body_do_not_register(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pilot = _Pilot()
    pilot.queries = ("第一条", "第二条")

    async def exercise() -> None:
        runtime = await pilot.provider.open(_CONFIG)
        try:
            context = pilot.context()
            assert (await pilot.invoke(runtime, replace(context, web=None))).status == "unavailable"
            assert (await pilot.invoke(runtime, replace(context, require_admission=None))).status == "unavailable"
            pilot.host = "not-approved.example.com"
            assert (await pilot.invoke(runtime, pilot.context())).status == "unavailable"
            pilot.host = None
            extra = json.dumps({"queries": pilot.queries, "host": _HOST})
            assert (await runtime.invoke(WEB_TOOL_REF, extra, context)).status == "unavailable"
            monkeypatch.setattr(provider, "web_request_bytes",
                                lambda q, host: web_request_bytes("替换词" if q == "第二条" else q, host))
            assert (await pilot.invoke(runtime, pilot.context())).status == "unavailable"
        finally:
            await runtime.aclose()

    asyncio.run(exercise())
    assert not pilot.events


@pytest.mark.parametrize("queries", [
    [], [""], ["a", "b", "c", "d"], [" A "], ["a", "Ａ"], ["\u202e内容"], ["\x00"], ["\udfff"],
    ["site:docs.example.com"], ["site： 文档"], ["公司.中国"], ["test@example.com"], ["token=abcd"],
    ["内部编号 123"], ["12345678901"], ["任务 task_example1"], ["a" * 161], ["😀" * 129],
    ["采购项目 INT-ABC9876"], ["s\ufe0fite: 文档"], ["登录权限 bearer synthetic"],
])
def test_reject_unsafe_queries(queries: list[str]) -> None:
    with pytest.raises(ValueError):
        validate_queries(queries)


def test_normalize_model_proposal_only_and_reject_repeated_final_queries() -> None:
    """仅模型提案做兼容归一、空白合并与去重，定稿严格保留用户可见字符。"""
    assert normalize_web_proposal([" 云杉　Ｍ８ ", "云杉  m8", "标准版"]) == ("云杉 M8", "标准版")
    assert validate_queries(["云杉  Ｍ８"]) == ("云杉  Ｍ８",)
    with pytest.raises(ValueError, match="web_query_duplicate"):
        validate_queries(["云杉　Ｍ８", "云杉 m8"])
    for terms in (["M8", "M8", "M8", "M8"], ["M8", " "], ["M8", "\nM8"], ["M8", "员工编号：123"]):
        with pytest.raises(ValueError):
            normalize_web_proposal(terms)


@pytest.mark.parametrize("uncertain", ["未公开规格", "联系方式", "保密资料", "内部项目", "PRJ-98765", "NDA 约定"])
def test_auto_mode_requires_review_for_ambiguous_words(uncertain: str) -> None:
    assert validate_queries([uncertain]) == (uncertain,)
    assert normalize_web_proposal(["公开规格"], auto=True) == ("公开规格",)
    for validate in (normalize_web_proposal, validate_queries):
        with pytest.raises(ValueError, match="web_query_prohibited"):
            validate(["公开规格", uncertain], auto=True)


@pytest.mark.parametrize("url", [
    f"http://{_HOST}", f"https://admin@{_HOST}", f"https://{_HOST}:8443/", "https://user.local/foo",
    f"https://{_HOST}/%0D", f"https://{_HOST}/%250d", f"https://{_HOST}/?%74oken=abc", f"https://{_HOST}/%ZZ",
    f"https://{_HOST}/%5c", f"https://{_HOST}./", f"https://{_HOST}.evil.example.com/",
])
def test_reject_unsafe_or_offsite_urls(url: str) -> None:
    with pytest.raises(ValueError):
        validate_web_url(url, _HOST)


def test_credential_and_deployment_are_host_owned() -> None:
    pilot = _Pilot()
    pilot.provider.validate(_CONFIG)
    endpoint, = pilot.provider.network_endpoints(_CONFIG)
    assert endpoint.url == WEB_ENDPOINT and endpoint.allowed_hosts == ("api.tavily.com",)
    deployment = WebDeployment.from_json("{}")
    assert not deployment.auto and not deployment.sites
    for bad in [
        replace(_CONFIG, plugin_id="other"), replace(_CONFIG, credential_refs_json="{}"),
        replace(_CONFIG, configuration_json="{}"),
        replace(_CONFIG, configuration_json=json.dumps({"allowed_ip_cidrs": [".".join(("10", "0", "0", "0/8"))]})),
        replace(_CONFIG, configuration_json=json.dumps({"endpoint": WEB_ENDPOINT})),
    ]:
        with pytest.raises(ValueError):
            pilot.provider.validate(bad)
    with pytest.raises(ValueError, match="web_not_enabled"):
        asyncio.run(pilot.provider.open(replace(_CONFIG, enabled=False)))
    assert not pilot.requests


def test_registration_and_settlement_failures_never_trigger_a_following_request() -> None:
    """登记或结算失败交还任务层处理，不能把前缀材料作为本批结果返回。"""
    async def fail_before(_index: int, _digest: str) -> None:
        raise RuntimeError("registration")

    async def fail_settle(_index: int, _receipt: WebSettlement) -> None:
        raise RuntimeError("settlement")

    async def scenario() -> None:
        pilot = _Pilot(_response(_row(1)))
        pilot.queries = ("第一条", "第二条")
        runtime = await pilot.provider.open(_CONFIG)
        try:
            context = pilot.context()
            assert context.web
            with pytest.raises(RuntimeError, match="registration"):
                await pilot.invoke(runtime, replace(context, web=replace(context.web, before_send=fail_before)))
            assert not pilot.requests and not pilot.receipts
            with pytest.raises(RuntimeError, match="settlement"):
                await pilot.invoke(runtime, replace(context, web=replace(context.web, settle=fail_settle)))
            assert len(pilot.requests) == 1
        finally:
            await runtime.aclose()

    asyncio.run(scenario())


def test_two_running_and_four_waiting_batches_do_not_register_before_admission() -> None:
    """两个执行位均被占用时，第七批直接返回；取消等待者不会提前登记或漏还名额。"""
    async def scenario() -> None:
        pilot = _Pilot(_response(_row(1)))
        runtime = await pilot.provider.open(_CONFIG)
        entered, release = asyncio.Event(), asyncio.Event()
        count = 0

        async def hold() -> None:
            nonlocal count
            count += 1
            if count == 2:
                entered.set()
            await release.wait()

        context = replace(pilot.context(), require_admission=hold)
        pending = [asyncio.create_task(pilot.invoke(runtime, context)) for _ in range(6)]
        try:
            await entered.wait()
            assert count == 2 and not pilot.requests and not pilot.events
            assert (await pilot.invoke(runtime, pilot.context())).status == "unavailable"
            assert not pilot.requests and not pilot.events
        finally:
            for job in pending:
                job.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            try:
                assert (await pilot.invoke(runtime, pilot.context())).status == "success"
            finally:
                await runtime.aclose()

    asyncio.run(scenario())


def test_credential_rejected_during_peer_dns_lookup_cannot_be_sent_again() -> None:
    """先发批次在等待解析时，同一运行资源上的另一批已收到认证拒绝。"""
    async def scenario() -> None:
        started, release = asyncio.Event(), asyncio.Event()
        pilot = _Pilot(httpx2.Response(403, json={}))

        async def resolve(_host: str, _port: int) -> object:
            if not started.is_set():
                started.set()
                await release.wait()
            return pilot.addresses

        pilot_provider = WebProvider(lambda _: _KEY, lambda: SafeUpstreamJsonClient(
            resolver=resolve, transport=httpx2.MockTransport(pilot.send),
        ))
        runtime = await pilot_provider.open(_CONFIG)
        try:
            async with asyncio.TaskGroup() as group:
                first = group.create_task(pilot.invoke(runtime, pilot.context()))
                await started.wait()
                assert (await pilot.invoke(runtime, pilot.context())).status == "failed"
                release.set()
            assert first.result().status == "failed" and len(pilot.requests) == 1
            assert [s.outcome for s in pilot.receipts] == ["responded", "not_sent"]
        finally:
            await runtime.aclose()

    asyncio.run(scenario())


def test_adoption_rejects_unknown_fields_or_mismatched_original_range() -> None:
    """不允许把额外字段、失败词号、站外链接或改写后的来源区间混入持久快照。"""
    result = _Pilot(_response(_row(1), _row(2, text=None))).run()
    assert result.value_json
    for field, value in (("query_index", True), ("url", "https://off.example.com/"), ("extra", _KEY)):
        forged = json.loads(result.value_json)
        forged["data"]["candidates"][0][field] = value
        with pytest.raises(ValueError):
            validate_web_result(forged, _HOST)
    forged = json.loads(result.value_json)
    forged["sources"][0]["segments"][0][1] -= 1
    with pytest.raises(ValueError, match="web_source_invalid"):
        validate_web_result(forged, _HOST)


def test_batch_budget_counts_utf8_urls_and_source_descriptions_before_publication() -> None:
    """单页和 HTTP 响应均在各自上限内，连同来源描述持久化时仍需核整批预算。"""
    rows = [{**_row(i, text="😀" * WEB_PAGE_CHARS), "url": f"https://{_HOST}/{i}/" + "😀" * 7900}
            for i in range(5)]
    response = _response(*rows)
    assert len(response.content) < 2 * 1024 * 1024
    pilot = _Pilot(response)
    result = pilot.run()
    assert result.status == "failed" and not result.value_json
    assert pilot.receipts[0].status == "invalid" and not pilot.receipts[0].pages
    assert pilot.receipts[0].credits == 1 and pilot.receipts[0].response_bytes == len(response.content)
