"""工作台 HTTPS 来源、监听地址与请求授权。"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request

from app.composition.workbench.installation import WorkbenchInstallation
from app.schemas.workbench import require_https_origin
from business_workbench import transport
from business_workbench.accounts import CSRF_HEADER, SESSION_COOKIE, AccountError, AccountService, AccountSession
from business_workbench.security import authorize_request, request_session
from business_workbench.transport import BUSINESS_WORKBENCH_ACCOUNT_PATH
from tests.unit.lyraflock_server.installation_support import installation_configuration, installation_for


@pytest.mark.parametrize("origin", [
    pytest.param("https://@workbench.example", id="empty-user"),
    pytest.param("https://:@workbench.example", id="empty-user-and-password"),
    pytest.param("https://fixture@workbench.example", id="userinfo"),
    pytest.param("https://:fixture@workbench.example", id="password-without-user"),
    pytest.param("https://workbench.example:443", id="explicit-default-port"),
    pytest.param("https://workbench.example:08443", id="padded-port"),
    pytest.param("https://workbench.example:", id="empty-port"),
    pytest.param("https://127.1", id="short-ipv4"),
    pytest.param("https://0x7f000001", id="hex-ipv4"),
    pytest.param("https://[2001:0db8::1]", id="noncanonical-ipv6"),
    pytest.param("https://bücher.example", id="unicode-host"),
    pytest.param("https://%77orkbench.example", id="encoded-host"),
    pytest.param("https://WORKBENCH.example", id="uppercase-host"),
    pytest.param("https://workbench.example ", id="host-space"),
    pytest.param("https://workbench.example/", id="root-path"),
    pytest.param("https://workbench.example/./", id="normalized-path"),
    pytest.param("https://workbench.example?", id="empty-query"),
    pytest.param("https://workbench.example#", id="empty-fragment"),
    pytest.param("https://workbench.example?fixture=1", id="query"),
    pytest.param("https://workbench.example#fixture", id="fragment"),
    pytest.param("http://workbench.example", id="plain-http"),
    pytest.param("https://workbench.example:0", id="zero-port"),
    pytest.param("https://workbench.example:65536", id="oversize-port"),
    pytest.param("https://workbench.example:invalid", id="invalid-port"),
])
def test_installation_rejects_non_origin_or_noncanonical_input(tmp_path: Path, origin: str) -> None:
    """浏览器会改写的地址在唯一配置边界拒绝；不能等到登录时才表现为 origin_rejected。"""
    with pytest.raises(ValueError):
        require_https_origin(origin)
    with pytest.raises(ValueError):
        WorkbenchInstallation.model_validate(installation_configuration(tmp_path, public_origin=origin))
    assert not (tmp_path / "data").exists()


@pytest.mark.parametrize(
    "origin,authority",
    [
        ("https://workbench.example", "workbench.example"),
        ("https://workbench.example:8443", "workbench.example:8443"),
        ("https://localhost", "localhost"),
        ("https://127.0.0.1", "127.0.0.1"),
        ("https://[::1]", "[::1]"),
        ("https://[2001:db8::1]:8443", "[2001:db8::1]:8443"),
        ("https://xn--bcher-kva.example", "xn--bcher-kva.example"),
    ],
)
@pytest.mark.anyio
async def test_accepted_origin_matches_the_actual_authorization_boundary(
    tmp_path: Path,
    authorized_session: tuple[AccountService, AccountSession, str, AsyncMock],
    origin: str,
    authority: str,
) -> None:
    """合法域名、端口和 IP 保持精确文本；同源写请求通过，另一来源仍拒绝，后台读取不续期。"""
    installation = installation_for(tmp_path, public_origin=origin)
    assert installation.public_origin == origin
    assert require_https_origin(origin) == authority
    accounts, session, token, reader = authorized_session

    def request(request_origin: str) -> Request:
        return Request(
            {
                "type": "http",
                "method": "POST",
                "scheme": "https",
                "path": f"{BUSINESS_WORKBENCH_ACCOUNT_PATH}/activity",
                "query_string": b"",
                "headers": [
                    (b"host", authority.encode()),
                    (b"origin", request_origin.encode()),
                    (b"cookie", f"{SESSION_COOKIE}={token}".encode()),
                    (CSRF_HEADER.lower().encode(), session.csrf_token.encode()),
                ],
            }
        )

    allowed = request(origin)
    await authorize_request(allowed, accounts, installation.public_origin)
    assert request_session(allowed) == session
    reader.assert_awaited_once_with(token=token)
    reader.reset_mock()
    denied = request("https://other-workbench.example")
    with pytest.raises(AccountError, match="^origin_rejected$"):
        await authorize_request(denied, accounts, installation.public_origin)
    with pytest.raises(AccountError, match="^login_required$"):
        request_session(denied)
    reader.assert_not_awaited()


@pytest.mark.parametrize(
    "case",
    [
        "non_ascii_csrf",
        "missing_csrf",
        "wrong_csrf",
        "duplicate_csrf",
        "duplicate_host",
        "duplicate_origin",
        "missing_host",
        "missing_origin",
    ],
)
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.anyio
async def test_authorization_rejects_malformed_security_headers(
    authorized_session: tuple[AccountService, AccountSession, str, AsyncMock],
    case: str,
    reverse: bool,
) -> None:
    """按真实 ASGI 原始头验证拒绝路径；多值头不因顺序不同选择不同授权事实。"""
    accounts, session, token, reader = authorized_session
    base_url = "https://workbench.example"
    headers = [
        (b"host", b"workbench.example"),
        (b"origin", base_url.encode()),
        (b"cookie", f"{SESSION_COOKIE}={token}".encode()),
        (CSRF_HEADER.lower().encode(), session.csrf_token.encode()),
    ]
    field = case.rsplit("_", 1)[1]
    name = CSRF_HEADER.lower().encode() if field == "csrf" else field.encode()
    reason = "csrf_rejected" if field == "csrf" else "origin_rejected"
    if case.startswith("missing"):
        headers = [(key, value) for key, value in headers if key != name]
    elif case.startswith("duplicate"):
        headers.append((name, b"conflicting_value"))
    else:
        value = b"\xff" if case == "non_ascii_csrf" else b"invalid"
        headers = [(key, value if key == name else original) for key, original in headers]
    if reverse:
        headers.reverse()
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "scheme": "https",
            "path": f"{BUSINESS_WORKBENCH_ACCOUNT_PATH}/activity",
            "query_string": b"",
            "headers": headers,
        }
    )
    with pytest.raises(AccountError, match=f"^{reason}$") as failure:
        await authorize_request(request, accounts, base_url)
    assert failure.value.status == 403
    with pytest.raises(AccountError, match="login_required"):
        request_session(request)
    if field == "csrf":
        reader.assert_awaited_once_with(token=token)
    else:
        reader.assert_not_awaited()


@pytest.mark.parametrize("key", ["official_origin", "official_https_listen_host", "official_https_listen_port"])
def test_second_http_surface_is_not_an_installation_option(tmp_path: Path, key: str) -> None:
    """单一来源模式拒绝第二个监听器，也不应合并重复来源。"""
    values = installation_configuration(tmp_path, public_origin="https://192.0.2.20:45443", https_listen_port=45401)
    assert WorkbenchInstallation.model_validate(values).https_listen_port == 45401
    with pytest.raises(ValueError, match="extra_forbidden"):
        WorkbenchInstallation.model_validate({**values, key: values["public_origin"]})


def test_parse_failure_does_not_expose_the_input_in_its_public_reason() -> None:
    """解析器的详细输入错误不直接变成工作台配置边界消息。"""
    raw = "https://fixture-user:fixture-password@workbench.example:invalid"
    with pytest.raises(ValueError) as failure:
        require_https_origin(raw)
    assert "fixture-user" not in str(failure.value)
    assert "fixture-password" not in str(failure.value)


def test_route_metadata_does_not_load_the_url_validation_dependency() -> None:
    """路由投影仍可独立读取；配置校验器的复用不能把运行依赖传给纯元数据消费者。"""
    package_root = Path(transport.__file__).resolve().parents[1]
    script = """
import sys
sys.path.insert(0, sys.argv[1])
class NoValidationRuntime:
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "pydantic":
            raise ModuleNotFoundError("route_metadata_loaded_validation_runtime")
sys.meta_path.insert(0, NoValidationRuntime())
from business_workbench.transport import BUSINESS_WORKBENCH_API_ROOT
assert BUSINESS_WORKBENCH_API_ROOT == "/business-workbench-api"
assert "pydantic" not in sys.modules
"""
    result = subprocess.run(
        [sys.executable, "-B", "-S", "-c", script, str(package_root)],
        capture_output=True, text=True, timeout=5, check=False,
    )
    assert result.returncode == 0, result.stderr
