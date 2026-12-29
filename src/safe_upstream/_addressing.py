"""安全上游地址、路径与固定 IP URL 的纯规范化原语。"""

from __future__ import annotations

from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_address
from urllib.parse import SplitResult, urlunsplit

from safe_upstream.url_policy import parse_ambiguous_ipv4_literal

type IpAddress = IPv4Address | IPv6Address
type IpNetwork = IPv4Network | IPv6Network


def _normalize_host(host: str) -> str:
    """将标准 IP 压缩规范化，或将域名按 IDNA 转码并转为小写。

    空值、含空白或尾点、歧义 IPv4 写法、非法 IDNA 和域名标签均抛出 ValueError。
    """

    if not host or host != host.strip() or host.endswith(".") or any(char.isspace() for char in host):
        raise ValueError("host 非法")
    if parse_ambiguous_ipv4_literal(host) is not None:
        raise ValueError("不得使用歧义 IPv4 字面量")
    literal = _parse_ip_literal(host)
    if literal is not None:
        return literal.compressed
    try:
        ascii_host = host.encode("idna").decode("ascii").lower()
    except UnicodeError as exc:
        raise ValueError("host IDNA 非法") from exc
    if not ascii_host or len(ascii_host) > 253:
        raise ValueError("host 长度非法")
    labels = ascii_host.split(".")
    if any(not label or len(label) > 63 or label.startswith("-") or label.endswith("-") for label in labels):
        raise ValueError("host 标签非法")
    if any(not all(char.isalnum() or char == "-" for char in label) for label in labels):
        raise ValueError("host 字符非法")
    return ascii_host

def _parse_ip_literal(host: str) -> IpAddress | None:
    """标准 IPv4/IPv6 字面量返回地址对象；普通域名或非法字面量返回 None。"""

    try:
        return ip_address(host)
    except ValueError:
        return None

def _ip_in_allowed_networks(address: IpAddress, networks: tuple[IpNetwork, ...]) -> bool:
    """判断已核特殊地址的候选 IP 是否命中同地址族的显式允许网段；配置不含 /0。"""

    return any(address.version == network.version and address in network for network in networks)

def _require_controlled_path(path: str) -> None:
    """要求不超过 1024 字符的 ASCII 绝对路径。

    双斜杠开头、转义、反斜杠、点段或非可见 ASCII 均抛出 ValueError，避免 URL 规范化歧义。
    """

    if (
        not path.startswith("/")
        or len(path) > 1024
        or path.startswith("//")
        or "\\" in path
        or "%" in path
        or any(ord(char) < 33 or ord(char) > 126 for char in path)
        or any(segment in {".", ".."} for segment in path.split("/"))
    ):
        raise ValueError("上游路径必须是无歧义 ASCII 绝对路径")

def _effective_port(parsed: SplitResult) -> int:
    """采用 URL 显式端口或 HTTP(S) 默认值；不在 1..65535 内时抛出 ValueError。"""

    port = parsed.port
    if port is None:
        port = _default_port(parsed.scheme)
    if not 1 <= port <= 65535:
        raise ValueError("URL 端口非法")
    return port

def _default_port(scheme: str) -> int:
    """HTTP 返回 80、HTTPS 返回 443；其他协议返回 0，由端口校验拒绝。"""

    if scheme == "http":
        return 80
    if scheme == "https":
        return 443
    return 0

def _pinned_url(parsed: SplitResult, address: IpAddress, port: int) -> str:
    """用已验证 IP 替换主机，保留原协议与精确路径，防止传输层再次解析 DNS。

    IPv6 使用方括号；只为非默认端口添加端口号，不保留查询串或片段。
    """

    host_text = f"[{address.compressed}]" if address.version == 6 else address.compressed
    default_port = _default_port(parsed.scheme)
    netloc = host_text if port == default_port else f"{host_text}:{port}"
    return urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))

def _host_header(host: str, port: int, scheme: str) -> str:
    """用规范化的原始主机生成 Host，保留域名语义；IPv6 加方括号，非默认端口才附加端口号。"""

    host_text = f"[{host}]" if _parse_ip_literal(host) is not None and ":" in host else host
    return host_text if port == _default_port(scheme) else f"{host_text}:{port}"
