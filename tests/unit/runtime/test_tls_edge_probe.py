"""验证无凭据 TLS 边缘探针与证书材料状态的闭合边界。"""

from __future__ import annotations

import http.client
import ipaddress
import json
import socket
import ssl
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast
from unittest.mock import Mock

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from agent_contracts.tls_edge_probe import TLS_EDGE_PROBE_HEALTH_PATH
from scripts.operations.runtime import tls_edge_probe as probe
from scripts.operations.runtime import tls_material_status

_TRACE_ID = "trc_" + "a" * 32


def _error_envelope(*, code: str = "login_required") -> bytes:
    """构造工作台未登录响应，追踪标识仅在服务端响应头出现。"""
    return json.dumps({"reason": code, "next_action": "sign_in"}).encode()


class _Response:
    """提供边缘探针所需的有界合成 HTTP 响应。"""

    def __init__(
        self,
        *,
        status: int = 401,
        body: bytes | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        """保存探针实际消费的响应状态、正文和响应头。

        参数:
            status（int）表示合成 HTTP 状态码。
            body（bytes | None）表示可选响应正文；省略时使用合法缺失认证响应体。
            headers（Mapping[str, str] | None）表示可选响应头集合。
        """

        self.status = status
        self._body = _error_envelope() if body is None else body
        self._headers = {key.lower(): value for key, value in (headers or {}).items()}

    def getheader(self, name: str) -> str | None:
        """按不区分大小写的 HTTP 语义读取响应头。

        参数:
            name（str）表示待读取的响应头名称。

        返回:
            str | None: 返回响应头值；不存在时为 ``None``。
        """

        return self._headers.get(name.lower())

    def read(self, amount: int) -> bytes:
        """返回不超过调用方给定上限的响应体。

        参数:
            amount（int）表示调用方允许读取的最大字节数。

        返回:
            bytes: 截断至读取上限的合成响应正文。
        """

        return self._body[:amount]


class _Connection:
    """记录请求并返回单一响应的 HTTPConnection 协议替身。"""

    def __init__(
        self,
        response: _Response,
        *, expect_host: bool = True,
    ) -> None:
        self._response = response
        self._expect_host = expect_host
        self.closed = False

    def request(
        self,
        method: str,
        path: str,
        *,
        headers: Mapping[str, str],
    ) -> None:
        """验证探针使用登记 health 路径且不发送认证凭据。

        参数:
            method（str）表示探针使用的 HTTP 方法。
            path（str）表示探针请求路径。
            headers（Mapping[str, str]）表示探针发送的完整请求头集合。
        """

        assert method == "GET"
        assert path == TLS_EDGE_PROBE_HEALTH_PATH
        assert headers.get("Host") == ("192.0.2.10:8443" if self._expect_host else None)
        assert not set(headers).intersection({"X-Forwarded-For", "Forwarded", "X-Trace-Id", "Authorization", "Cookie"})

    def getresponse(self) -> _Response:
        """返回构造时绑定的合成响应。

        返回:
            _Response: 当前连接唯一的合成响应。
        """

        return self._response

    def close(self) -> None:
        """记录连接已在探针结束时关闭。"""

        self.closed = True


def _verified_response(
    *,
    status: int = 401,
    body: bytes | None = None,
    headers: Mapping[str, str] | None = None,
) -> _Response:
    """构造带匹配响应 Trace 的 401 缺失凭据响应体。

    参数:
        status（int）表示合成 HTTP 状态码。
        body（bytes | None）表示可选响应正文。
        headers（Mapping[str, str] | None）表示覆盖或补充的响应头。

    返回:
        _Response: 默认满足认证拒绝合同的合成响应。
    """

    response_headers = {
        "X-Trace-Id": _TRACE_ID,
        "Cache-Control": "no-store",
        "Content-Type": "application/json; charset=utf-8",
    }
    if headers is not None:
        response_headers.update(headers)
    return _Response(
        status=status,
        body=_error_envelope() if body is None else body,
        headers=response_headers,
    )


def _caddy_denial(
    *,
    status: int = 403,
    body: bytes = b"Forbidden",
    headers: Mapping[str, str] | None = None,
) -> _Response:
    """构造 Caddy 对未授权的本地来源的精确拒绝响应。

    参数:
        status（int）表示合成 HTTP 状态码。
        body（bytes）表示合成拒绝正文。
        headers（Mapping[str, str] | None）表示覆盖或补充的响应头。

    返回:
        _Response: 默认满足 Caddy 来源拒绝合同的合成响应。
    """

    response_headers = {"Content-Type": "text/plain; charset=utf-8"}
    if headers is not None:
        response_headers.update(headers)
    return _Response(status=status, body=body, headers=response_headers)


def test_authentication_boundary_accepts_only_the_login_challenge() -> None:
    """原生登录挑战必须带无缓存策略和有效请求追踪。"""
    # 故障注入替身：内存连接只实现被测函数实际消费的 HTTPConnection 协议子集。
    connection = cast(http.client.HTTPConnection, _Connection(_verified_response()))
    probe._verify_authentication_boundary(
        connection,
        authority="192.0.2.10:8443",
    )


def test_caddy_tls_boundary_accepts_only_exact_local_source_denial() -> None:
    """TLS 监听器必须以 Caddy 的固定 403 拒绝未授权的本地来源。"""

    # 故障注入替身：内存连接只实现 Caddy 响应校验实际消费的协议子集。
    connection = cast(
        http.client.HTTPConnection,
        _Connection(_caddy_denial(), expect_host=False),
    )
    probe._verify_caddy_tls_boundary(connection)


@pytest.mark.parametrize(
    "response",
    (
        _caddy_denial(status=200),
        _caddy_denial(status=404),
        _caddy_denial(status=302, headers={"Location": "https://example.invalid"}),
        _caddy_denial(body=b"Forbidden\n"),
        _caddy_denial(headers={"Content-Type": "application/json"}),
        _caddy_denial(headers={"Content-Encoding": "gzip"}),
    ),
)
def test_caddy_tls_boundary_rejects_ambiguous_responses(response: _Response) -> None:
    """状态、重定向、正文、媒体类型或压缩漂移均不能冒充 Caddy TLS 边界。"""

    # 故障注入替身：参数化响应复用同一最小 HTTPConnection 协议替身。
    connection = cast(
        http.client.HTTPConnection,
        _Connection(response, expect_host=False),
    )
    with pytest.raises(ValueError):
        probe._verify_caddy_tls_boundary(connection)


@pytest.mark.parametrize(
    "response",
    (
        _verified_response(status=200),
        _verified_response(status=404),
        _verified_response(status=302),
        _verified_response(body=_error_envelope(code="account_disabled")),
        _verified_response(body=b"{}"),
        _verified_response(body=b'{"reason":"other","reason":"login_required","next_action":"sign_in"}'),
        _verified_response(body=b'{"reason":"login_required","next_action":"retry"}'),
        _verified_response(headers={"X-Trace-Id": "invalid"}),
        _verified_response(headers={"Location": "/login"}),
        _verified_response(headers={"Set-Cookie": "unexpected=1"}),
        _verified_response(headers={"Cache-Control": "public"}),
        _verified_response(headers={"Content-Type": "text/html"}),
        _verified_response(headers={"X-Trace-Id": _TRACE_ID, "Content-Encoding": "gzip"}),
        _verified_response(body=b"x" * (64 * 1024 + 1)),
    ),
)
def test_authentication_boundary_rejects_ambiguous_edge_responses(
    response: _Response,
) -> None:
    """状态、错误码、响应体、Trace、压缩或尺寸任一漂移均失败关闭。"""

    # 故障注入替身：参数化响应复用同一最小 HTTPConnection 协议替身。
    connection = cast(http.client.HTTPConnection, _Connection(response))
    with pytest.raises(ValueError):
        probe._verify_authentication_boundary(
            connection,
            authority="192.0.2.10:8443",
        )


@pytest.mark.parametrize(
    "identity",
    (
        "127.0.0.1",
        "0.0.0.0",
        "224.0.0.1",
        "example.invalid",
        "192.0.2.030",
    ),
)
def test_edge_probe_rejects_invalid_public_tls_identity(identity: str) -> None:
    """公共 TLS 身份只接受版本化身份文档允许的规范单播 IPv4。"""

    with pytest.raises(ValueError):
        probe.probe(
            registered_ipv4s=("198.51.100.30",),
            tls_identity_ipv4=identity,
            gateway_port=8080,
            certificate_file=Path("server.crt"),
            public_port=8443,
            backend_host="backend",
            backend_port=8000,
        )


@pytest.mark.parametrize("gateway_port", (0, 65536, True))
def test_edge_probe_rejects_invalid_gateway_container_port(
    gateway_port: int,
) -> None:
    """回环连接端口必须来自容器拓扑的明确整数范围。"""

    with pytest.raises(ValueError):
        probe.probe(
            registered_ipv4s=("198.51.100.30",),
            tls_identity_ipv4="198.51.100.30",
            gateway_port=gateway_port,
            certificate_file=Path("server.crt"),
            public_port=8443,
            backend_host="backend",
            backend_port=8000,
        )


@pytest.mark.parametrize("public_port", (0, -1, 65536, True, False))
def test_edge_probe_rejects_invalid_public_authority_before_network(public_port: int) -> None:
    """对外端口无效时拒绝构造 Host，且不得读取证书或发请求。"""
    with pytest.raises(ValueError, match="对外端口"):
        probe.probe(
            registered_ipv4s=("192.0.2.10",), tls_identity_ipv4="192.0.2.10",
            gateway_port=8080, public_port=public_port, certificate_file=Path("unused.crt"),
            backend_host="backend", backend_port=8000,
        )


@pytest.mark.parametrize(
    ("host", "port"),
    (("Backend", 8000), ("backend.example", 8000), ("backend", 0), ("backend", True)),
)
def test_edge_probe_rejects_unregistered_backend_endpoint(
    host: str,
    port: int,
) -> None:
    """backend 端点只能来自 Compose 服务名与明确容器端口闭集。"""

    with pytest.raises(ValueError):
        probe._parse_backend_endpoint(host, port)


def test_probe_returns_fixed_evidence_and_closes_connection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """非法端口不进入探测或回显原值；成功结果不包含端点、路径、Trace 或响应原文。"""

    arguments = [
        "--registered-ipv4", "192.0.2.10", "--tls-identity-ipv4", "192.0.2.10",
        "--gateway-port", "8080", "--certificate-file", str(tmp_path / "server.crt"),
        "--public-port", "8443", "--backend-host", "backend", "--backend-port", "8000",
    ]
    invalid = list(arguments)
    invalid[invalid.index("--gateway-port") + 1] = "PRIVATE_SENTINEL"
    with monkeypatch.context() as input_patch:
        operation = Mock(side_effect=AssertionError("参数解析不得读取证书或探测网络"))
        input_patch.setattr(probe, "probe", operation)
        with pytest.raises(SystemExit) as stopped:
            probe.main(invalid)
        assert stopped.value.code == 2
        operation.assert_not_called()
        output = capsys.readouterr()
        assert output.out == "" and output.err and "PRIVATE_SENTINEL" not in output.err

    caddy_connection = _Connection(
        _caddy_denial(),
        expect_host=False,
    )
    backend_connection = _Connection(_verified_response())
    connections: list[tuple[object, ...]] = []

    def connect(
        *,
        identity_ipv4: str,
        port: int,
        certificate_file: Path,
    ) -> _Connection:
        connections.append((identity_ipv4, port, certificate_file))
        return caddy_connection

    def connect_backend(host: str, port: int, *, timeout: float) -> _Connection:
        connections.append((host, port, timeout))
        return backend_connection

    monkeypatch.setattr(probe, "_verified_gateway_connection", connect)
    monkeypatch.setattr(http.client, "HTTPConnection", connect_backend)

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(UTC)
    certificate = _certificate(key, start=now - timedelta(days=1), end=now + timedelta(days=1))
    (tmp_path / "server.crt").write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    assert probe.main(arguments) == 0

    output = capsys.readouterr()
    assert output.err == ""
    assert json.loads(output.out) == {
        "schema": "lyraflockTlsEdgeProbe/v1",
        "tls_identity": "verified",
        "backend_route": "verified",
        "authentication_boundary": "enforced",
    }
    assert connections == [
        ("192.0.2.10", 8080, tmp_path / "server.crt"),
        (
            "backend",
            8000,
            10.0,
        ),
    ]
    assert caddy_connection.closed is True
    assert backend_connection.closed is True


def test_gateway_connection_uses_loopback_but_verifies_formal_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """共享 gateway 命名空间只连接 loopback，TLS 身份仍使用独立公共 IPv4。"""

    events: list[tuple[object, ...]] = []
    raw_socket = object()
    verified_socket = object()

    class _Context:
        def wrap_socket(self, candidate: object, *, server_hostname: str) -> object:
            events.append(("wrap", candidate, server_hostname))
            return verified_socket

    class _HttpConnection:
        def __init__(self, host: str, port: int, *, timeout: float) -> None:
            events.append(("http", host, port, timeout))
            self.sock: object | None = None

    def create_connection(address: tuple[str, int], *, timeout: float) -> object:
        events.append(("tcp", address, timeout))
        return raw_socket

    monkeypatch.setattr(socket, "create_connection", create_connection)
    monkeypatch.setattr(probe, "_tls_context", lambda _path: _Context())
    monkeypatch.setattr(http.client, "HTTPConnection", _HttpConnection)

    connection = probe._verified_gateway_connection(
        identity_ipv4="192.0.2.10",
        port=8443,
        certificate_file=tmp_path / "server.crt",
    )

    assert events == [
        ("tcp", ("127.0.0.1", 8443), 10.0),
        ("wrap", raw_socket, "192.0.2.10"),
        ("http", "192.0.2.10", 8443, 10.0),
    ]
    assert connection.sock is verified_socket


def test_gateway_connection_closes_socket_when_tls_identity_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """证书身份握手失败时关闭底层连接，不返回未验证的 HTTP 通道。"""

    closed: list[bool] = []

    class _Socket:
        def close(self) -> None:
            closed.append(True)

    class _Context:
        def wrap_socket(self, _socket: object, *, server_hostname: str) -> object:
            assert server_hostname == "192.0.2.10"
            raise ssl.SSLCertVerificationError("synthetic")

    monkeypatch.setattr(socket, "create_connection", lambda *_args, **_kwargs: _Socket())
    monkeypatch.setattr(probe, "_tls_context", lambda _path: _Context())

    with pytest.raises(ssl.SSLCertVerificationError):
        probe._verified_gateway_connection(
            identity_ipv4="192.0.2.10",
            port=8443,
            certificate_file=tmp_path / "server.crt",
        )

    assert closed == [True]


def _certificate(
    private_key: rsa.RSAPrivateKey,
    *,
    start: datetime,
    end: datetime,
    additional_san: x509.GeneralName | None = None,
) -> x509.Certificate:
    """签发仅供证书材料边界使用的合成 IP SAN 证书。

    参数:
        private_key（rsa.RSAPrivateKey）表示证书公钥来源与签名私钥。
        start（datetime）表示证书生效时间。
        end（datetime）表示证书失效时间。
        additional_san（x509.GeneralName | None）表示用于验证 SAN 闭集拒绝的可选额外身份。

    返回:
        x509.Certificate: 绑定文档示例 IPv4 SAN 的自签名测试证书。
    """

    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "synthetic")])
    names: list[x509.GeneralName] = [
        x509.IPAddress(ipaddress.IPv4Address("192.0.2.10"))
    ]
    if additional_san is not None:
        names.append(additional_san)
    return (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(start)
        .not_valid_after(end)
        .add_extension(
            x509.SubjectAlternativeName(names),
            critical=False,
        )
        .sign(private_key, hashes.SHA256())
    )


def test_tls_material_status_closes_validity_key_and_ipv4_identity(
    tmp_path: Path,
) -> None:
    """证书有效期、私钥对应关系和公共身份 IPv4 SAN 必须分别闭合。"""

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(UTC)
    certificate_file = tmp_path / "server.crt"
    private_key_file = tmp_path / "server.key"
    certificate_file.write_bytes(
        _certificate(
            private_key,
            start=now - timedelta(days=1),
            end=now + timedelta(days=90),
        ).public_bytes(serialization.Encoding.PEM)
    )
    private_key_file.write_bytes(
        private_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )

    matching = tls_material_status.material_status(
        certificate_file, private_key_file, ("192.0.2.10",)
    )
    mismatching = tls_material_status.material_status(
        certificate_file, private_key_file, ("192.0.2.11",)
    )
    assert matching["identity_matches"] is True
    assert matching["key_matches"] is True
    assert matching["effective"] is True
    assert mismatching["identity_matches"] is False

    certificate_file.write_bytes(_certificate(
        private_key, start=now - timedelta(days=1), end=now + timedelta(days=90),
        additional_san=x509.IPAddress(ipaddress.IPv4Address("192.0.2.11")),
    ).public_bytes(serialization.Encoding.PEM))
    assert tls_material_status.material_status(
        certificate_file, private_key_file, ("192.0.2.11", "192.0.2.10"),
    )["identity_matches"] is True
    assert tls_material_status.material_status(
        certificate_file, private_key_file, ("192.0.2.10",),
    )["identity_matches"] is False
    with pytest.raises(ValueError, match="公共身份"):
        tls_material_status.material_status(certificate_file, private_key_file, ())

    certificate_file.write_bytes(
        _certificate(
            private_key,
            start=now - timedelta(days=1),
            end=now + timedelta(days=90),
            additional_san=x509.DNSName("edge.invalid"),
        ).public_bytes(serialization.Encoding.PEM)
    )
    assert tls_material_status.material_status(
        certificate_file,
        private_key_file,
        ("192.0.2.10",),
    )["identity_matches"] is False

    other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_key_file.write_bytes(
        other_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    assert tls_material_status.material_status(
        certificate_file, private_key_file, ("192.0.2.10",)
    )["key_matches"] is False

    for start, end in (
        (now - timedelta(days=2), now - timedelta(days=1)),
        (now + timedelta(days=1), now + timedelta(days=2)),
    ):
        certificate_file.write_bytes(
            _certificate(private_key, start=start, end=end).public_bytes(
                serialization.Encoding.PEM
            )
        )
        private_key_file.write_bytes(
            private_key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        assert tls_material_status.material_status(
            certificate_file, private_key_file, ("192.0.2.10",)
        )["effective"] is False


def test_edge_probe_tls_context_enforces_identity_and_tls_versions(
    tmp_path: Path,
) -> None:
    """客户端只信任登记叶证书并强制主机名与 TLS 1.2/1.3。"""

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(UTC)
    certificate_file = tmp_path / "server.crt"
    certificate_file.write_bytes(
        _certificate(
            private_key,
            start=now - timedelta(days=1),
            end=now + timedelta(days=1),
        ).public_bytes(serialization.Encoding.PEM)
    )

    context = probe._tls_context(certificate_file)

    assert context.check_hostname is True
    assert context.verify_mode is ssl.CERT_REQUIRED
    assert context.minimum_version is ssl.TLSVersion.TLSv1_2
    assert context.maximum_version is ssl.TLSVersion.TLSv1_3


@pytest.mark.parametrize(("identities", "error"), [
    pytest.param((), "TLS 公共身份必须是非空 IPv4 数组", id="empty-registry"),
    pytest.param(("192.0.2.11",), "TLS 探针身份必须属于登记集合", id="unregistered-identity"),
])
def test_tls_probe_rejects_unregistered_identity_before_certificate_read(
    tmp_path: Path, identities: tuple[str, ...], error: str,
) -> None:
    """空集合或未登记身份在读取证书文件前拒绝。"""
    with pytest.raises(ValueError, match=error):
        probe.probe(registered_ipv4s=identities, tls_identity_ipv4="192.0.2.10", gateway_port=8080,
                    certificate_file=tmp_path / "missing.crt", public_port=8443,
                    backend_host="backend", backend_port=8000)


def test_tls_probe_requires_complete_registered_sans(tmp_path: Path) -> None:
    """叶证书缺少已登记 SAN 时在网络请求前拒绝。"""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(UTC)
    path = tmp_path / "server.crt"
    path.write_bytes(_certificate(key, start=now - timedelta(days=1), end=now + timedelta(days=1))
                     .public_bytes(serialization.Encoding.PEM))
    with pytest.raises(ValueError, match="TLS 证书 SAN 必须与登记身份集合准确一致"):
        probe.probe(
            registered_ipv4s=("192.0.2.10", "192.0.2.11"),
            tls_identity_ipv4="192.0.2.10",
            gateway_port=8080,
            certificate_file=path,
            public_port=8443,
            backend_host="backend",
            backend_port=8000,
        )
