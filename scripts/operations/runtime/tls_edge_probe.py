"""按证书身份验证 TLS、限制未登记来源并直接检查后端的未登录响应。

所有请求均不带用户会话和转发来源。后端 Host 由登记的工作台主地址及其对外端口确定。
"""

from __future__ import annotations

import argparse
import http.client
import ipaddress
import json
import re
import socket
import ssl
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Final

from agent_contracts.edge_public_identity import (
    EdgePublicIdentityContractError,
    parse_public_ipv4,
)
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.tls_edge_probe import (
    TLS_EDGE_PROBE_AUTHENTICATION_ERROR_CODE,
    TLS_EDGE_PROBE_HEALTH_PATH,
    tls_edge_probe_document,
)
from scripts.common.cli_arguments import OperationsArgumentParser

_MAX_RESPONSE_BYTES: Final[int] = 64 * 1024
_TIMEOUT_SECONDS: Final[float] = 10.0
_GATEWAY_LOOPBACK: Final[str] = "127.0.0.1"
_MAX_CADDY_DENIAL_BYTES: Final[int] = 1024
_CADDY_DENIAL_BODY: Final[bytes] = b"Forbidden"
_BACKEND_HOST_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"[a-z][a-z0-9_-]{0,63}"
)
_RESULT: Final[dict[str, str]] = tls_edge_probe_document()

__all__ = ["build_parser", "main", "probe"]


def _tls_context(certificate_file: Path) -> ssl.SSLContext:
    """创建只信任当前叶证书且强制主机身份校验的 TLS 上下文。

    参数:
        certificate_file（Path）表示只读挂载的登记叶证书。

    返回:
        ssl.SSLContext: 限定 TLS 1.2/1.3 且启用身份校验的客户端上下文。
    """

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.maximum_version = ssl.TLSVersion.TLSv1_3
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    context.load_verify_locations(cafile=str(certificate_file))
    partial_chain = getattr(ssl, "VERIFY_X509_PARTIAL_CHAIN", None)
    if partial_chain is None:
        raise ValueError("当前 Python TLS 栈不支持精确叶证书信任锚")
    context.verify_flags |= partial_chain
    return context


def _parse_backend_endpoint(host: str, port: int) -> tuple[str, int]:
    """校验由宿主控制面从 release 拓扑派生的 backend 容器端点。

    参数:
        host（str）表示 Compose 拓扑中的 backend 服务名。
        port（int）表示 backend 容器监听端口。

    返回:
        tuple[str, int]: 通过闭集约束的服务名与端口。
    """

    if (
        _BACKEND_HOST_PATTERN.fullmatch(host) is None
        or type(port) is not int
        or not 1 <= port <= 65535
    ):
        raise ValueError("登记 backend 端点不符合运行拓扑合同")
    return host, port


def _verify_authentication_boundary(
    connection: http.client.HTTPConnection,
    *,
    authority: str,
) -> None:
    """核验后端只读引导路由在无登录会话时给出的响应。"""
    connection.request(
        "GET",
        TLS_EDGE_PROBE_HEALTH_PATH,
        headers={
            "Accept": "application/json",
            "Connection": "close",
            "Host": authority,
        },
    )
    response = connection.getresponse()
    if response.status != 401:
        raise ValueError("正式边缘未返回认证拒绝状态")
    content_type = response.getheader("Content-Type")
    if not isinstance(content_type, str) or content_type.split(";", 1)[0].strip().lower() != "application/json":
        raise ValueError("正式边缘未返回 JSON API 响应")
    if response.getheader("Content-Encoding") not in {None, "identity"}:
        raise ValueError("边缘探针响应不得压缩")
    raw = response.read(_MAX_RESPONSE_BYTES + 1)
    if len(raw) > _MAX_RESPONSE_BYTES:
        raise ValueError("边缘探针响应超过尺寸上限")
    if (
        loads_strict_json(raw.decode("utf-8"))
        != {"reason": TLS_EDGE_PROBE_AUTHENTICATION_ERROR_CODE, "next_action": "sign_in"}
        or not re.fullmatch(r"trc_[0-9a-f]{32}", response.getheader("X-Trace-Id") or "")
        or response.getheader("Location") is not None
        or response.getheader("Set-Cookie") is not None
        or response.getheader("Cache-Control") != "no-store"
    ):
        raise ValueError("工作台后端没有证明未登录拒绝边界")


def _verify_caddy_tls_boundary(
    connection: http.client.HTTPConnection,
) -> None:
    """要求 Caddy 在正式 TLS 握手后拒绝未登记的本地来源。"""
    connection.request(
        "GET",
        TLS_EDGE_PROBE_HEALTH_PATH,
        headers={
            "Accept": "application/json",
            "Connection": "close",
        },
    )
    response = connection.getresponse()
    content_type = response.getheader("Content-Type")
    if (
        response.status != 403
        or not isinstance(content_type, str)
        or content_type.split(";", 1)[0].strip().lower() != "text/plain"
        or response.getheader("Content-Encoding") not in {None, "identity"}
        or response.getheader("Location") is not None
        or response.read(_MAX_CADDY_DENIAL_BYTES + 1) != _CADDY_DENIAL_BODY
    ):
        raise ValueError("正式 Caddy TLS 与来源拒绝边界不符合合同")


def _verified_gateway_connection(
    *,
    identity_ipv4: str,
    port: int,
    certificate_file: Path,
) -> http.client.HTTPConnection:
    """连接共享 gateway 命名空间的 loopback，并按公共 IPv4 校验证书身份。

    参数:
        identity_ipv4（str）表示证书必须匹配的独立公共身份 IPv4。
        port（int）表示 gateway TLS 监听端口。
        certificate_file（Path）表示只读挂载的登记叶证书。

    返回:
        http.client.HTTPConnection: 复用已验证 TLS socket 的 HTTP 连接。
    """

    raw_socket = socket.create_connection(
        (_GATEWAY_LOOPBACK, port),
        timeout=_TIMEOUT_SECONDS,
    )
    try:
        verified_socket = _tls_context(certificate_file).wrap_socket(
            raw_socket,
            server_hostname=identity_ipv4,
        )
    except BaseException:
        raw_socket.close()
        raise
    connection = http.client.HTTPConnection(
        identity_ipv4,
        port,
        timeout=_TIMEOUT_SECONDS,
    )
    connection.sock = verified_socket
    return connection


def probe(
    *,
    tls_identity_ipv4: str,
    gateway_port: int,
    certificate_file: Path,
    public_port: int,
    backend_host: str,
    backend_port: int,
    registered_ipv4s: tuple[str, ...],
) -> Mapping[str, str]:
    """从 gateway 网络身份分别验证 Caddy TLS、backend 路由和认证拒绝边界。

    参数:
        tls_identity_ipv4（str）表示外部调用方使用且由叶证书覆盖的公共 IPv4。
        gateway_port（int）表示共享 gateway 网络命名空间中的容器内监听端口。
        certificate_file（Path）表示只读挂载的登记叶证书。
        public_port（int）表示工作台主地址的对外 HTTPS 端口。
        backend_host（str）表示 release 拓扑登记的 backend 服务名。
        backend_port（int）表示 release 拓扑登记的 backend 容器端口。

    返回:
        Mapping[str, str]: 不含端点或运行标识的固定成功证据。
    """

    try:
        host = parse_public_ipv4(tls_identity_ipv4)
    except EdgePublicIdentityContractError as exc:
        raise ValueError("TLS 公共身份不符合边缘探针合同") from exc
    if type(gateway_port) is not int or not 1 <= gateway_port <= 65535:
        raise ValueError("gateway 容器端口不符合边缘探针合同")
    if type(public_port) is not int or not 1 <= public_port <= 65535:
        raise ValueError("工作台对外端口不合法")
    checked_backend_host, checked_backend_port = _parse_backend_endpoint(
        backend_host,
        backend_port,
    )
    from cryptography import x509

    from agent_contracts.edge_public_identity import normalize_public_ipv4s

    identities = normalize_public_ipv4s(registered_ipv4s)
    if host not in identities:
        raise ValueError("TLS 探针身份必须属于登记集合")
    with certificate_file.open("rb") as certificate_stream:
        certificate_bytes = certificate_stream.read(65537)
    if len(certificate_bytes) > 65536:
        raise ValueError("TLS 证书超出材料上限")
    certificate = x509.load_pem_x509_certificate(certificate_bytes)
    alternatives = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    if len(alternatives) != len(identities) or set(alternatives) != {
        x509.IPAddress(ipaddress.IPv4Address(address)) for address in identities
    }:
        raise ValueError("TLS 证书 SAN 必须与登记身份集合准确一致")
    connection = _verified_gateway_connection(
        identity_ipv4=host,
        port=gateway_port,
        certificate_file=certificate_file,
    )
    try:
        _verify_caddy_tls_boundary(connection)
    finally:
        connection.close()
    connection = http.client.HTTPConnection(
        checked_backend_host,
        checked_backend_port,
        timeout=_TIMEOUT_SECONDS,
    )
    try:
        _verify_authentication_boundary(
            connection,
            authority=identities[0] if public_port == 443 else f"{identities[0]}:{public_port}",
        )
    finally:
        connection.close()
    return dict(_RESULT)


def build_parser() -> argparse.ArgumentParser:
    """构造只接受登记运行对象的探针参数解析器。

    返回:
        argparse.ArgumentParser: TLS 边缘探针的命令行参数解析器。
    """

    parser = OperationsArgumentParser(description="经正式 TLS 边缘验证认证拒绝边界")
    parser.add_argument("--tls-identity-ipv4", required=True)
    parser.add_argument("--gateway-port", type=int, required=True)
    parser.add_argument("--certificate-file", type=Path, required=True)
    parser.add_argument("--public-port", type=int, required=True)
    parser.add_argument("--backend-host", required=True)
    parser.add_argument("--backend-port", type=int, required=True)
    parser.add_argument("--registered-ipv4", action="append", required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """执行探针并只输出固定状态文档。

    参数:
        argv（Sequence[str] | None）表示可选的显式命令行参数；省略时读取进程参数。

    返回:
        int: 探针成功时为 0，合同失败时为 2。
    """

    args = build_parser().parse_args(argv)
    try:
        result = probe(
            tls_identity_ipv4=args.tls_identity_ipv4,
            gateway_port=args.gateway_port,
            certificate_file=args.certificate_file,
            public_port=args.public_port,
            backend_host=args.backend_host,
            backend_port=args.backend_port,
            registered_ipv4s=tuple(args.registered_ipv4),
        )
    except (OSError, RuntimeError, ValueError, http.client.HTTPException):
        print("[失败] 正式 TLS 边缘探针未通过", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":"), allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
