"""网页检索的冻结输入、单词结算和来源边界。所有校验均为纯操作，不能授予联网权。"""

import re
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from hashlib import sha256
from typing import Any, Literal, Self
from urllib.parse import unquote, urlsplit

from agent_contracts.foundation.strict_json import canonical_json_bytes, loads_strict_json
from agent_contracts.foundation.upstream import frozen_json_digest

WEB_PLUGIN_ID = "lyra_web"
WEB_TOOL_REF = "web.search"
WEB_SCOPE = "workbench.web.search"
WEB_AUTO_SCOPE = "workbench.web.auto"
WEB_AUTHORIZATION_REF = "web.search"
WEB_IMPLEMENTATION_REF = "lyra_web.tavily.v1"
WEB_PROVIDER = "Tavily Search Basic"
WEB_ENDPOINT = "https://api.tavily.com/search"
WEB_MAX_REQUESTS = 3
WEB_MAX_PAGES = 5
WEB_PAGE_CHARS = 12_000
WEB_PAYLOAD_BYTES = 384 * 1024
WEB_QUERY_CHARS = 160
_SITE_REF = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_BAD_ESCAPE = re.compile(r"%(?![0-9a-fA-F]{2})")
_SECRET = re.compile(
    r"(?i)bearer\s|(?:tvly-|gh[pousr]_|github_pat_|sk-|AKIA)[a-z0-9_-]{8,}|-----BEGIN "
    r"|(?:api[-_ ]?key|token|password|passwd|secret|session[_-]?id|authorization|cookie|密码|密钥|令牌)\s*[:=]"
    r"|[a-z0-9_-]{12,}\.[a-z0-9_-]{12,}\.[a-z0-9_-]{12,}"
)
_PRIVATE_QUERY = re.compile(
    r"(?i)://|(?:https?|ftp|file|mailto|tel):|www\.|@|\\"
    r"|(?:site|inurl|url|domain|host|related|link|cache|intitle|filetype)\s*:"
    r"|(?:[\w-]+\.)+[a-z]{2,}(?![a-z])|(?:\d{1,3}\.){3}\d{1,3}"
    r"|(?:内部|工单|客户|订单|合同|采购|员工|项目|病历)(?:编号|号|代码|编码|id)\s*[:：#=-]?\s*[a-z0-9]"
    r"|(?:task|job|user|msg|conv|file|session|attachment|step|source|result|tenant|agent)_[a-z0-9_-]{5,}"
    r"|(?<![a-z0-9])(?:INT|INTERNAL|PO|EMP|INV|TICKET|ORD|CRM)[-_][a-z0-9_-]*\d{3,}|(?<!\d)\d{11,}(?!\d)"
    r"|[a-z0-9_-]{32,}|(?:[\w-]+\.)+(?:中国|公司|网络)"
)
_REVIEW_QUERY = re.compile(
    r"(?i)保密|机密|绝密|仅供内部|内部(?:资料|项目|数据|文档|讨论)|内网|未公开|未披露|未发布|私密"
    r"|客户(?:名单|清单)|身份证|手机号|联系方式|家庭住址|银行(?:账户|卡号)|病历|账号|口令|访问令牌|密钥|验证码"
    r"|\b(?:confidential|private|internal|unreleased|nda|password|passport|ssn)\b"
    r"|(?<![a-z0-9])(?:[a-z]{2,10}[-_]\d{5,}|(?=[a-z\d_-]*\d)(?=[a-z\d_-]*[a-z])[a-z\d_-]{16,})"
)
_SECRET_PARAM = re.compile(r"(?i)(?:token|secret|password|credential|api[-_]?key|signature|auth|session|access_key)")


def _invisible(value: str) -> bool:
    """按 Unicode 类别排除控制字符、双向控制与不稳定的分隔方式。"""
    return any(unicodedata.category(char).startswith("C") or char in "\u034f\u2028\u2029"
               or "\ufe00" <= char <= "\ufe0f" or "\U000e0100" <= char <= "\U000e01ef" for char in value)


def _queries(queries: object, *, proposal: bool, auto: bool) -> tuple[str, ...]:
    """先检查原始容量和控制字符，再用同一兼容形式检查禁发信息及重复项。"""
    if not isinstance(queries, list | tuple) or not 1 <= len(queries) <= WEB_MAX_REQUESTS:
        raise ValueError("web_queries_invalid")
    seen: set[str] = set()
    result: list[str] = []
    for item in queries:
        if (type(item) is not str or not item or len(item) > WEB_QUERY_CHARS
                or _invisible(item) or len(item.encode()) > 512):
            raise ValueError("web_query_invalid")
        canonical = " ".join(unicodedata.normalize("NFKC", item).split())
        normalized = canonical.casefold()
        if (not canonical or not proposal and item.strip() != item
                or proposal and (len(canonical) > WEB_QUERY_CHARS or len(canonical.encode()) > 512)):
            raise ValueError("web_query_invalid")
        if (_SECRET.search(normalized) or _PRIVATE_QUERY.search(normalized) or re.search(r"%[0-9a-f]{2}", normalized)
                or auto and _REVIEW_QUERY.search(normalized)):
            raise ValueError("web_query_prohibited")
        if normalized in seen:
            if proposal:
                continue
            raise ValueError("web_query_duplicate")
        seen.add(normalized)
        result.append(canonical if proposal else item)
    return tuple(result)


def normalize_web_proposal(queries: object, *, auto: bool = False) -> tuple[str, ...]:
    """仅规范化原模型提案，保留首个等价短词及其顺序；敏感项导致整批拒绝。"""
    return _queries(queries, proposal=True, auto=auto)


def validate_queries(queries: object, *, auto: bool = False) -> tuple[str, ...]:
    """严格校验定稿，不修改用户确认的字节。自主时另行拦截需要人工判断的词。"""
    return _queries(queries, proposal=False, auto=auto)


_DOMAIN = r"`?(?:https?://)?((?:[a-z0-9-]+\.)+[a-z][a-z0-9-]*)`?"
_SITE_REQUEST = re.compile(
    r"`[^`]*`|(?:(不要|不|无需|非|别|禁止|排除)\s*)?"
    r"((?<![a-z0-9_-])site\s*:|仅限|只在|仅在|只查|仅查|只从|仅从|限于)(?:\s*:)?\s*" + _DOMAIN
)
_ANOTHER_SITE = re.compile(r"\s*[、,和或及]\s*" + _DOMAIN)
_SEARCH_CONTEXT = re.compile(r"\s*(?:(?:[上内中]\s*)?(?:搜|查|检索|取证|找|核|验证|获取|阅读)|[、,和或及。!？?]|$)")


def web_site_conflicts(text: str, host: str | None) -> bool:
    """只否决明确限站与用户选择的冲突。普通链接、代码示例和优先来源均不授予站点。"""
    message = unicodedata.normalize("NFKC", text).lower()
    for first in _SITE_REQUEST.finditer(message):
        if first[1] or not first[3]:  # 否定语或反引号中的示例
            continue
        # “只在 Node.js 22 出现”也包含点号，需结合后面的检索动作判断。
        if (first[2] in {"只在", "仅在"} and "://" not in first[0]
                and not _SEARCH_CONTEXT.match(message, first.end())):
            continue
        if first[3] != host:
            return True
        current = first
        while following := _ANOTHER_SITE.match(message, current.end()):
            if following[1] != host:
                return True
            current = following
    return False


def validate_web_host(host: str) -> str:
    """只接受小写 ASCII 公共域名，不推断子域、别名、IP 或非标准数字地址。"""
    if (type(host) is not str or len(host) > 253 or "." not in host
            or not all(_HOST_LABEL.fullmatch(label) for label in host.split("."))):
        raise ValueError("web_host_invalid")
    tld = host.rsplit(".", 1)[1]
    if (not re.fullmatch("[a-z]{2,63}", tld)
            or tld in {"local", "internal", "localhost", "lan", "home", "onion", "invalid", "arpa"}):
        raise ValueError("web_host_invalid")
    return host


def validate_web_url(url: str, host: str | None = None) -> str:
    """校验可展示的 HTTPS 链接，保留原地址。拒绝隐藏凭据、歧义编码与站外页面。"""
    if (type(url) is not str or not url.startswith("https://") or len(url) > 8192 or _invisible(url)
            or any(char.isspace() for char in url) or _BAD_ESCAPE.search(url)):
        raise ValueError("web_url_invalid")
    parts = urlsplit(url)
    actual = validate_web_host(parts.hostname or "")
    if (parts.netloc not in {actual, f"{actual}:443"} or host is not None and actual != host):
        raise ValueError("web_url_host_invalid")
    decoded = unquote(url, errors="strict")
    if (_invisible(decoded) or "\\" in decoded or _SECRET.search(decoded)
            or re.search(r"%[0-9a-fA-F]{2}", decoded)
            or any(_SECRET_PARAM.search(pair.partition("=")[0])
                   for pair in re.split(r"[?&#;]", decoded)[1:])):
        raise ValueError("web_url_unsafe")
    return url


@dataclass(frozen=True, slots=True)
class WebDeployment:
    """部署短清单是站点与自主模式的上限，实例启用策略及用户权限另行裁决。"""

    auto: bool
    sites: dict[str, str]
    allowed_ip_cidrs: tuple[str, ...]

    @classmethod
    def from_json(cls, configuration_json: str) -> Self:
        """解析受管非秘密声明，只允许固定服务的准入范围，不接受地址或任意请求参数。"""
        doc = loads_strict_json(configuration_json)
        if not isinstance(doc, dict) or doc.keys() - {"auto", "sites", "allowed_ip_cidrs"}:
            raise ValueError("web_configuration_invalid")
        auto, sites, networks = doc.get("auto", False), doc.get("sites", {}), doc.get("allowed_ip_cidrs", [])
        if (type(auto) is not bool or not isinstance(sites, dict) or len(sites) > 32
                or any(not _SITE_REF.fullmatch(ref) for ref in sites)
                or not isinstance(networks, list) or len(networks) > 64
                or any(type(net) is not str or not net for net in networks)):
            raise ValueError("web_configuration_invalid")
        checked = {ref: validate_web_host(host) for ref, host in sites.items()}
        if len(set(checked.values())) != len(checked):
            raise ValueError("web_configuration_duplicate_host")
        return cls(auto=auto, sites=checked, allowed_ip_cidrs=tuple(networks))


@dataclass(frozen=True, slots=True)
class WebSettlement:
    """只记录已发生的传输和业务事实。未收到完整计量时费用为未知，正文只传指纹。"""

    outcome: Literal["not_sent", "responded", "unknown"]
    status: Literal["ok", "failed", "invalid", "rate_limited", "unauthorized"]
    pages: tuple[str, ...] = ()
    credits: float | None = None
    response_bytes: int | None = None


@dataclass(frozen=True, slots=True)
class WebSearchBatch:
    """宿主领取的单批词单，剩余额度含本批。两个回调按本批从零开始的词号登记、结算。"""

    queries: tuple[str, ...] = field(repr=False)
    host: str | None
    remaining_requests: int
    remaining_pages: int
    auto: bool
    before_send: Callable[[int, str], Awaitable[None]] = field(repr=False)
    settle: Callable[[int, WebSettlement], Awaitable[None]] = field(repr=False)
    seen: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        """冻结批次时即拒绝缺少前置登记、无后续正文位置与超出整任务上限的输入。"""
        if (type(self.auto) is not bool or type(self.queries) is not tuple
                or self.queries != validate_queries(self.queries, auto=self.auto)
                or type(self.remaining_requests) is not int
                or type(self.remaining_pages) is not int or type(self.seen) is not frozenset
                or not len(self.queries) <= self.remaining_requests <= WEB_MAX_REQUESTS
                or not (self.remaining_requests if self.auto else len(self.queries))
                <= self.remaining_pages <= WEB_MAX_PAGES - len(self.seen)
                or not callable(self.before_send) or not callable(self.settle)):
            raise ValueError("web_batch_invalid")
        if self.host is not None:
            validate_web_host(self.host)


def _request_fields(query: str, host: str | None) -> dict[str, object]:
    """列出服务获准接收的全部字段，不接受部署端或模型提供的参数覆盖。"""
    validate_queries((query,))
    values: dict[str, object] = {
        "query": query, "topic": "general", "search_depth": "basic", "auto_parameters": False,
        "max_results": WEB_MAX_PAGES, "include_answer": False, "include_raw_content": "text",
        "include_images": False, "include_favicon": False, "include_published_date": True, "include_usage": True,
    }
    if host is not None:
        values.update(include_domains=[validate_web_host(host)], include_domains_mode="restrict")
    return values


def web_request_bytes(query: str, host: str | None = None) -> bytes:
    """固化单词搜索合同，不传入对话、授权信息或供应商动态参数。"""
    return canonical_json_bytes(_request_fields(query, host))


def verify_web_requests(batch: WebSearchBatch, bodies: tuple[bytes, ...]) -> tuple[str, ...]:
    """逐项对照整批授权内容，错序、多余字段、类型替换或非规范编码均不进入首词登记。"""
    digests: list[str] = []
    for query, body in zip(batch.queries, bodies, strict=True):
        if type(body) is not bytes or body != canonical_json_bytes(_request_fields(query, batch.host)):
            raise ValueError("web_request_mismatch")
        digests.append(frozen_json_digest(WEB_ENDPOINT, body))
    return tuple(digests)


def web_request_digest(query: str, host: str | None = None) -> str:
    """从授权词和主机独立计算登记身份，不相信外部传入的摘要。"""
    return frozen_json_digest(WEB_ENDPOINT, canonical_json_bytes(_request_fields(query, host)))


def web_page_fingerprint(url: str, text: str) -> str:
    """按网址与最终保存的快照去重，不用题名、排名或查询词推断同一页面。"""
    return sha256(canonical_json_bytes([url, text])).hexdigest()


def web_sources(pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """只按最终正文顺序产生可回读路径和精确字符范围，候选不分配来源。"""
    return [
        {"title": page["title"], "source_url": page["url"], "path": ["data", "pages", index, "text"],
         "segments": [[0, len(page["text"]), "original"]]}
        for index, page in enumerate(pages)
    ]


def web_preview(pages: list[dict[str, Any]]) -> dict[str, Any]:
    """预览只含已采用网页的入口、短标题和实际查询时间，供插件与宿主分别构造核对。"""
    if not pages:
        return {}
    return {
        "result_path": ["data", "pages"], "source_label": "公开网页检索",
        "source_paths": [entry["path"] for entry in web_sources(pages)],
        "rows": [{"序号": index, "标题": page["title"][:120], "查询时间": page["queried_at"]}
                 for index, page in enumerate(pages)],
    }


def validate_web_result(value: object, host: str | None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """独立校验采用载荷的字段、站点、来源路径和预算。响应槽与首次采用身份由宿主另核。"""
    if (not isinstance(value, dict) or set(value) != {"data", "sources"}
            or len(canonical_json_bytes(value)) > WEB_PAYLOAD_BYTES):
        raise ValueError("web_result_invalid")
    data = value["data"]
    if not isinstance(data, dict) or set(data) != {"pages", "candidates"}:
        raise ValueError("web_result_invalid")
    pages, candidates = data["pages"], data["candidates"]
    if (not isinstance(pages, list) or not isinstance(candidates, list) or len(pages) > WEB_MAX_PAGES
            or len(pages) + len(candidates) > WEB_MAX_REQUESTS * WEB_MAX_PAGES):
        raise ValueError("web_result_invalid")
    counts = [0] * WEB_MAX_REQUESTS
    fields = {"title", "url", "query_index"}
    page_fields = fields | {"text", "truncated", "queried_at", "extraction"}
    for rows, expected in ((pages, page_fields), (candidates, fields)):
        previous = 0
        for row in rows:
            if not isinstance(row, dict) or set(row) != expected:
                raise ValueError("web_result_invalid")
            index, title = row["query_index"], row["title"]
            if (type(index) is not int or not previous <= index < WEB_MAX_REQUESTS
                    or type(title) is not str or not title.strip() or _invisible(title) or len(title) > 512):
                raise ValueError("web_result_invalid")
            validate_web_url(row["url"], host)
            counts[index] += 1
            if counts[index] > WEB_MAX_PAGES:
                raise ValueError("web_result_invalid")
            previous = index
    for page in pages:
        text, stamp = page["text"], page["queried_at"]
        if (type(text) is not str or not text.strip() or "\x00" in text or len(text) > WEB_PAGE_CHARS
                or len(text.encode()) > 48 * 1024 or type(page["truncated"]) is not bool
                or page["extraction"] != "tavily_raw_content" or type(stamp) is not str
                or len(stamp) > 40 or datetime.fromisoformat(stamp).tzinfo is None):
            raise ValueError("web_result_invalid")
    if canonical_json_bytes(value["sources"]) != canonical_json_bytes(web_sources(pages)):
        raise ValueError("web_source_invalid")
    return pages, candidates
