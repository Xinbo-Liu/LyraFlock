"""解析并规范化无凭据 HTTP(S) 地址，按允许 host、端口和 CIDR 裁决，并拒绝歧义 IP 与本地网段绕过。

本模块是应用配置与具体 Gateway 共同依赖的中立 URL 真源。它只解析静态配置并校验
scheme、userinfo、host、port、query、fragment 和特殊 IP，不读取环境或发起 DNS/网络访问。
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv6Address, ip_address
from typing import Final
from urllib.parse import SplitResult, urlparse, urlsplit, urlunsplit

type IpAddress = IPv4Address | IPv6Address

_KNOWN_METADATA_ADDRESSES: Final[frozenset[IpAddress]] = frozenset(
    {
        IPv4Address(bytes((169, 254, 169, 254))),
        IPv4Address(bytes((100, 100, 100, 200))),
        IPv6Address("fd00:ec2::254"),
    }
)


@dataclass(frozen=True, slots=True)
class AllowedUpstreamHost:
    """上游 allowlist 中的规范化 host/port 条目。

    字段:
        host（str）表示已转为小写且不含 scheme、path 或用户信息的目标主机。
        port（int | None）表示显式固定端口；``None`` 表示按 URL scheme 使用标准端口。
    """

    host: str
    port: int | None = None


def format_upstream_authority(host: str, port: int | None) -> str:
    """将已解析的主机与可选端口写成 HTTP authority，IPv6 字面量使用方括号。"""
    host_text = f"[{host}]" if ":" in host else host
    return host_text if port is None else f"{host_text}:{port}"


@dataclass(frozen=True, slots=True)
class ValidatedHttpUrl:
    """保存一次解析完成且已通过公共结构门禁的 HTTP(S) URL。

    字段:
        raw（str）表示保持调用方原内容的 URL 文本。
        parsed（SplitResult）表示与 ``raw`` 同一次解析得到的不可变结构。

    安全不变量:
        allowlist 判定与最终规范化必须复用本对象，禁止再次解析同一字符串形成校验与使用分离。
    """

    raw: str
    parsed: SplitResult

    @property
    def hostname(self) -> str:
        """返回同次解析中已由公共结构门禁证明存在的主机文本。

        返回:
            str: ``parsed`` 中的非空主机文本。

        异常:
            RuntimeError: 调用方绕过公共验证器直接构造了缺少主机的对象时抛出。
        """

        hostname = self.parsed.hostname
        if hostname is None:
            raise RuntimeError("已验证 HTTP URL 缺少 host")
        return hostname


def parse_allowed_upstream_hosts(raw_value: object, field_name: str) -> tuple[AllowedUpstreamHost, ...]:
    """把逗号分隔文本或字符串序列解析为 host/port allowlist。

    参数:
        raw_value（object）表示配置提供的原始 allowlist。
        field_name（str）表示校验错误中的配置字段名。

    返回:
        tuple[AllowedUpstreamHost, ...]: 规范化后保持配置顺序的不可变条目。

    异常:
        ValueError: 条目包含 scheme、path、userinfo、空白、非法端口、高风险 IP 或规范化后重复项时抛出。
    """

    if raw_value is None:
        return ()
    if isinstance(raw_value, str):
        items = [item.strip() for item in raw_value.split(",") if item.strip()]
    elif isinstance(raw_value, list | tuple):
        items = [str(item).strip() for item in raw_value if str(item).strip()]
    else:
        raise ValueError(f"{field_name} 必须是逗号分隔字符串或字符串列表")

    parsed_items: list[AllowedUpstreamHost] = []
    for item in items:
        if "://" in item or "/" in item or "@" in item or any(char.isspace() for char in item):
            raise ValueError(f"{field_name} 只能包含 host 或 host:port")
        parsed = urlparse(f"//{item}")
        hostname = parsed.hostname
        if hostname is None or parsed.path or parsed.query or parsed.fragment or parsed.username:
            raise ValueError(f"{field_name} 包含非法 host 条目")
        try:
            port = parsed.port
        except ValueError as exc:
            raise ValueError(f"{field_name} 包含非法端口") from exc
        if port is not None and port < 1:
            raise ValueError(f"{field_name} 包含非法端口")
        host = hostname.lower()
        _reject_forbidden_ip_host(host, field_name)
        parsed_items.append(AllowedUpstreamHost(host=host, port=port))
    if len(set(parsed_items)) != len(parsed_items):
        raise ValueError(f"{field_name} 不得包含重复 host/port")
    return tuple(parsed_items)


def validate_allowed_upstream_url(
    url: str,
    allowed_hosts: tuple[AllowedUpstreamHost, ...],
    field_name: str,
) -> str:
    """校验 HTTP(S) URL 的完整结构并要求命中显式 host/port allowlist。

    参数:
        url（str）表示待准入的完整上游地址，不允许携带用户信息、query 或 fragment。
        allowed_hosts（tuple[AllowedUpstreamHost, ...]）表示配置冻结的精确 host/port 白名单。
        field_name（str）表示配置错误中使用的脱敏字段定位名。

    返回:
        str: 保持原内容且通过结构、特殊 IP 与 allowlist 校验的 URL。

    异常:
        ValueError: URL 含空白或控制字符、结构、端口或 IP 非法，或目标未命中 allowlist 时抛出。
    """

    return _validated_allowed_upstream_url(url, allowed_hosts, field_name).raw


def _validated_allowed_upstream_url(
    url: str,
    allowed_hosts: tuple[AllowedUpstreamHost, ...],
    field_name: str,
) -> ValidatedHttpUrl:
    """一次解析完成公共结构、特殊 IP 与 host/port allowlist 校验。

    参数:
        url（str）表示待准入的完整 HTTP(S) URL。
        allowed_hosts（tuple[AllowedUpstreamHost, ...]）表示冻结的精确 host/port 白名单。
        field_name（str）表示错误中使用的脱敏配置字段名。

    返回:
        ValidatedHttpUrl: 同一次解析结果与原始文本；后续规范化不得重新解析。

    异常:
        ValueError: 公共 URL 结构、端口、特殊 IP 或 allowlist 任一门禁失败时抛出。
    """

    validated = validate_uncredentialed_http_url_parts(url, field_name)
    parsed = validated.parsed
    try:
        raw_port = parsed.port
        port = _default_port(parsed.scheme) if raw_port is None else raw_port
    except ValueError as exc:
        raise ValueError(f"{field_name} 端口非法") from exc
    host = validated.hostname.lower()
    _reject_forbidden_ip_host(host, field_name)
    if not any(_allowed_host_matches(host, port, parsed.scheme, allowed) for allowed in allowed_hosts):
        raise ValueError(f"{field_name} 未命中允许的上游 host")
    return validated


def validate_uncredentialed_http_url(url: str, field_name: str) -> str:
    """校验不携带凭据或定位歧义的 HTTP(S) URL 结构。

    参数:
        url（str）表示待校验的完整 HTTP(S) URL；允许普通 path，不允许 userinfo、query 或 fragment。
        field_name（str）表示校验错误中的脱敏字段定位名，不得包含 URL 原值。

    返回:
        str: 保持原内容且已通过协议、authority、端口与歧义字符校验的 URL。

    异常:
        ValueError: 参数类型、字段定位、协议、authority、端口或字符边界不合法时抛出；异常不会回显
            ``url``。

    安全不变量:
        本函数只处理所有 HTTP 客户端和包仓库共同具备的静态结构边界，不执行 DNS、host allowlist、
        特殊 IP 或业务 path 裁决。安全出站调用必须继续通过 :func:`validate_allowed_upstream_url` 完成
        其余门禁；部署构建源可以复用本函数而不复制业务出站策略。
    """

    return validate_uncredentialed_http_url_parts(url, field_name).raw


def validate_uncredentialed_http_url_parts(url: object, field_name: object) -> ValidatedHttpUrl:
    """只解析一次并校验所有 HTTP 客户端共享的无凭据 URL 结构。

    参数:
        url（object）表示待收窄的未信任 HTTP(S) URL；只有字符串会进入字符与结构校验。
        field_name（object）表示异常中的未信任字段定位；必须先收窄为稳定文本。

    返回:
        ValidatedHttpUrl: 原始 URL 与同一次 ``urlsplit`` 产生的结构。

    异常:
        ValueError: 参数、协议、authority、userinfo、端口或字符边界非法时抛出。

    安全不变量:
        返回对象已绑定校验时的解析结果；调用方必须复用，不得在准入后重新解析形成语义漂移。
    """

    checked_field_name = _validated_url_field_name(field_name)
    if not isinstance(url, str):
        raise ValueError(f"{checked_field_name} 必须是字符串")
    if not url:
        raise ValueError(f"{checked_field_name} 不能为空")
    if any(character.isspace() or unicodedata.category(character).startswith("C") for character in url):
        raise ValueError(f"{checked_field_name} 不得包含空白或控制字符")
    if "\\" in url:
        raise ValueError(f"{checked_field_name} 不得包含反斜杠")
    if "?" in url or "#" in url:
        raise ValueError(f"{checked_field_name} 不得包含 query 或 fragment")
    try:
        parsed = urlsplit(url)
    except ValueError as exc:
        raise ValueError(f"{checked_field_name} URL 结构非法") from exc
    if parsed.scheme.casefold() not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"{checked_field_name} 必须是 HTTP(S) URL")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError(f"{checked_field_name} 不得包含用户名或密码")
    hostname = parsed.hostname
    if hostname is None:
        raise ValueError(f"{checked_field_name} 缺少 host")
    if parsed.netloc.endswith(":"):
        raise ValueError(f"{checked_field_name} 端口非法")
    port_is_invalid = False
    try:
        port = parsed.port
    except ValueError:
        port = None
        port_is_invalid = True
    if port_is_invalid:
        raise ValueError(f"{checked_field_name} 端口非法")
    if port is not None and port < 1:
        raise ValueError(f"{checked_field_name} 端口非法")
    return ValidatedHttpUrl(raw=url, parsed=parsed)


def _validated_url_field_name(field_name: object) -> str:
    """把未信任 URL 字段定位收窄为无控制字符的稳定文本。

    参数:
        field_name（object）表示 URL 校验错误需要引用的未信任字段名。

    返回:
        str: 已验证为无空白、无控制字符的非空字段定位。
    """

    match field_name:
        case str(checked_field_name):
            pass
        case _:
            raise ValueError("URL 字段定位名非法")
    if (
        not checked_field_name
        or checked_field_name != checked_field_name.strip()
        or any(
            character.isspace() or unicodedata.category(character).startswith("C")
            for character in checked_field_name
        )
    ):
        raise ValueError("URL 字段定位名非法")
    return checked_field_name


def normalize_allowed_upstream_url(
    url: str,
    allowed_hosts: tuple[AllowedUpstreamHost, ...],
    field_name: str,
) -> str:
    """校验并规范化固定 HTTP(S) 上游 URL。

    参数:
        url（str）表示待准入的完整目标 URL。
        allowed_hosts（tuple[AllowedUpstreamHost, ...]）表示精确 host/port allowlist。
        field_name（str）表示配置错误中的脱敏字段名。

    返回:
        str: scheme、host 大小写与显式默认端口差异已消除，且空 path 规范为 ``/`` 的 URL。

    异常:
        ValueError: URL 不满足 :func:`validate_allowed_upstream_url` 的安全边界时抛出。

    安全不变量:
        本函数先执行完整静态准入，再做等价形式规范化；不会放宽 userinfo、query、fragment、特殊 IP
        或 allowlist 规则，也不解析 DNS 或访问网络。
    """

    validated = _validated_allowed_upstream_url(url, allowed_hosts, field_name)
    parsed = validated.parsed
    host = validated.hostname
    scheme = parsed.scheme.casefold()
    port = parsed.port
    netloc = format_upstream_authority(host.casefold(), None if port == _default_port(scheme) else port)
    return urlunsplit((scheme, netloc, parsed.path or "/", "", ""))


def is_allowed_upstream_url(
    url: str,
    allowed_hosts: tuple[AllowedUpstreamHost, ...],
    field_name: str,
) -> bool:
    """判断 URL 结构与 host/port 是否满足静态准入策略。

    参数:
        url（str）表示待判定的完整上游地址。
        allowed_hosts（tuple[AllowedUpstreamHost, ...]）表示配置冻结的精确 host/port 白名单。
        field_name（str）表示内部校验错误使用的脱敏字段定位名。

    返回:
        bool: URL 完整合法且命中 allowlist 时返回 ``True``，任一校验失败时返回 ``False``。
    """

    try:
        validate_allowed_upstream_url(url, allowed_hosts, field_name)
    except ValueError:
        return False
    return True


def url_uses_domain(url: str) -> bool:
    """判断 URL 是否使用需要显式 DNS CIDR 门禁的域名。

    参数:
        url（str）表示待检查的 HTTP(S) 目标；完整结构仍由 ``validate_allowed_upstream_url`` 校验。

    返回:
        bool: host 缺失或不是标准 IPv4/IPv6 字面量时返回 ``True``；标准 IP 字面量返回 ``False``。

    安全不变量:
        缺失或非法 host 按域名处理，使调用方继续要求 CIDR，并由完整 URL 校验最终失败关闭。
    """

    host = urlparse(url).hostname
    if host is None:
        return True
    try:
        ip_address(host)
    except ValueError:
        return True
    return False


def _default_port(scheme: str) -> int:
    """解析 HTTP(S) scheme 的默认端口。

    参数:
        scheme（str）表示已由上层限制为 ``http`` 或 ``https`` 的协议名。

    返回:
        int: ``https`` 对应 443，其余已准入 HTTP 分支对应 80。
    """

    return 443 if scheme == "https" else 80


def _allowed_host_matches(host: str, port: int, scheme: str, allowed: AllowedUpstreamHost) -> bool:
    """判断规范化目标是否精确匹配一个 allowlist 条目。

    参数:
        host（str）表示已规范化为小写的目标主机。
        port（int）表示目标 URL 的有效端口。
        scheme（str）表示决定缺省端口的 HTTP(S) 协议名。
        allowed（AllowedUpstreamHost）表示当前待比对的冻结 allowlist 条目。

    返回:
        bool: host 与有效端口同时匹配当前条目时返回 ``True``，否则返回 ``False``。
    """

    if allowed.host != host:
        return False
    expected_port = _default_port(scheme) if allowed.port is None else allowed.port
    return expected_port == port


def _reject_forbidden_ip_host(host: str, field_name: str) -> None:
    """拒绝歧义字面量和 metadata/link-local/multicast/unspecified IP。

    参数:
        host（str）表示已从 URL 或 allowlist 条目解析出的规范化主机文本。
        field_name（str）表示校验失败时写入异常消息的脱敏配置字段名。

    异常:
        ValueError: host 是非标准 IPv4 字面量或属于禁止的特殊地址类别时抛出。
    """

    ambiguous_ipv4 = parse_ambiguous_ipv4_literal(host)
    if ambiguous_ipv4 is not None:
        raise ValueError(f"{field_name} 不得使用非标准 IP 字面量")
    try:
        parsed_ip = ip_address(host)
    except ValueError:
        return
    try:
        require_safe_upstream_ip(parsed_ip)
    except ValueError as exc:
        raise ValueError(
            f"{field_name} 不得指向 metadata、link-local、multicast 或 unspecified 地址"
        ) from exc


def require_safe_upstream_ip(address: object) -> None:
    """统一拒绝出站 URL、DNS 与 readiness 不得连接的特殊 IP。

    参数:
        address（object）表示等待安全裁决的未信任地址；函数先要求其为严格解析的 IPv4 或 IPv6 对象。

    返回:
        None: 原地址及其 IPv4-mapped 等价值均不属于禁止类别时返回。

    异常:
        ValueError: 类型非法、IPv6 带 scope id，或原地址/映射 IPv4 属于 metadata、link-local、
            multicast、unspecified 时抛出。

    安全不变量:
        IPv4-mapped IPv6 必须递归执行同一 IPv4 裁决，禁止通过 ``::ffff:0:0/96`` allowlist 绕过
        metadata 与特殊地址禁令。scope id 具有宿主接口语义，配置和 DNS 合同均不允许携带。
    """

    if not isinstance(address, IPv4Address | IPv6Address):
        raise ValueError("出站 IP 类型非法")
    if isinstance(address, IPv6Address):
        if address.scope_id is not None:
            raise ValueError("出站 IPv6 不得携带 scope id")
        mapped = address.ipv4_mapped
        if mapped is not None:
            require_safe_upstream_ip(mapped)
    if address.is_unspecified or address.is_multicast or address.is_link_local or address in _KNOWN_METADATA_ADDRESSES:
        raise ValueError("IP 属于禁止类别")


def parse_ambiguous_ipv4_literal(host: str) -> IPv4Address | None:
    """用纯解析逻辑识别歧义 ``inet_aton`` 风格 IPv4 字面量。

    参数:
        host（str）表示尚未确认是否为标准 IP 的主机文本。

    返回:
        IPv4Address | None: 命中单段、二/三段、八进制或十六进制歧义表示时返回其 IPv4 地址；
        标准 IP 或普通域名返回 ``None``。

    安全:
        本函数不导入或调用 ``socket``。策略模块因此不持有 DNS 或连接能力，同时仍能在 URL 进入
        transport 前拒绝操作系统解析器可能接受的歧义字面量。
    """

    if not host or ":" in host:
        return None
    try:
        ip_address(host)
    except ValueError:
        pass
    else:
        return None
    raw_parts = host.split(".")
    if len(raw_parts) > 4:
        return None
    parsed_parts = tuple(_parse_ambiguous_ipv4_component(part) for part in raw_parts)
    if any(part is None for part in parsed_parts):
        return None
    values = tuple(int(part) for part in parsed_parts if part is not None)
    prefix = values[:-1]
    final_value = values[-1]
    if any(value > 0xFF for value in prefix):
        return None
    final_bits = 8 * (5 - len(values))
    if final_value >= 1 << final_bits:
        return None
    numeric_address = final_value
    for index, value in enumerate(prefix):
        numeric_address |= value << (24 - 8 * index)
    return IPv4Address(numeric_address)


def _parse_ambiguous_ipv4_component(component: str) -> int | None:
    """解析歧义 IPv4 分段采用的十进制、前导零八进制或 ``0x`` 十六进制整数。

    参数:
        component（str）表示不含点号的单个地址分段。

    返回:
        int | None: 合法无符号分段返回整数；空值、符号、非法数位或超出 32 位时返回 ``None``。
    """

    if not component or component[0] in {"+", "-"}:
        return None
    normalized = component.lower()
    if normalized.startswith("0x"):
        digits = normalized[2:]
        base = 16
        allowed_digits = "0123456789abcdef"
    elif len(normalized) > 1 and normalized.startswith("0"):
        digits = normalized[1:]
        base = 8
        allowed_digits = "01234567"
    else:
        digits = normalized
        base = 10
        allowed_digits = "0123456789"
    if not digits or any(character not in allowed_digits for character in digits):
        return None
    value = int(digits, base)
    return value if value <= 0xFFFFFFFF else None
