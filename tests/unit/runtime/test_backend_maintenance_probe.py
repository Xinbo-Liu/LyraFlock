"""工作台维护命令只通过回环探测存活及就绪，禁止带入用户身份。"""

from __future__ import annotations

import http.client
import json
from unittest.mock import MagicMock

import pytest

from agent_contracts.release_identity import APPLICATION_VERSION
from agent_contracts.runtime.readiness import PROCESS_HEALTH_PATH, STORAGE_READINESS_PATH
from agent_contracts.runtime_topology import load_frozen_runtime_topology
from safe_upstream.loopback_probe import read_loopback_probe, read_workbench_probe
from scripts.operations.runtime import backend_maintenance_probe as probe

_COMMIT = "a" * 40
_STAMP = "2026-08-13T00:00:00Z"
_ARGS = ("--expected-version", APPLICATION_VERSION, "--expected-build-commit", _COMMIT)


def _health(**changes: object) -> bytes:
    """生成受控的最小存活响应。"""
    return json.dumps({
        "service": "lyraflock", "version": APPLICATION_VERSION, "build_commit": _COMMIT[:12],
        "build_time": "", "status": "ok", "checked_at": _STAMP, **changes,
    }).encode()


def _ready(status: str = "ready") -> bytes:
    """生成具有一致聚合状态的依赖响应。"""
    return json.dumps({
        "status": status, "checked_at": _STAMP, "checks": [{
            "check_ref": "storage", "status": status, "required": status != "degraded",
            "reason_code": "STORAGE_CHECK",
        }],
    }).encode()


@pytest.mark.parametrize("path", ["/", "/healthz/", "/readyz?q=1", "//other", "http://localhost/healthz"])
def test_unregistered_path_never_opens_a_connection(path: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """维护命令不能被用作任意地址或路径的代理。"""
    connection = MagicMock()
    monkeypatch.setattr(http.client, "HTTPConnection", connection)
    with pytest.raises(ValueError):
        read_loopback_probe(path)
    connection.assert_not_called()


@pytest.mark.parametrize("defect", [
    "", "status", "missing_length", "empty", "large", "truncated", "extra", "mime", "encoding",
    "chunked", "invalid_header", "redirect", "timeout", "transport",
])
def test_local_transport_is_bounded_and_always_closes(defect: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """回环连接限制长度、编码、跳转和超时，成功与失败均关闭连接。"""
    factory = MagicMock()
    connection = factory.return_value
    response = connection.getresponse.return_value.__enter__.return_value
    body = _health()
    response.status = {"status": 503, "redirect": 302}.get(defect, 200)
    response.length = {"missing_length": None, "empty": 0, "large": 32769, "truncated": len(body) + 1,
                       "extra": len(body) - 1}.get(defect, len(body))
    headers = {"Content-Type": "application/json"}
    headers.update({
        "mime": {"Content-Type": "text/html"}, "encoding": {"Content-Encoding": "gzip"},
        "chunked": {"Transfer-Encoding": "chunked"}, "invalid_header": {"Content-Type": "application/json, text/html"},
        "redirect": {"Location": "https://example.test/"},
    }.get(defect, {}))
    response.getheader.side_effect = headers.get
    response.read.return_value = body
    if defect in {"timeout", "transport"}:
        connection.getresponse.side_effect = TimeoutError() if defect == "timeout" else http.client.HTTPException()
    monkeypatch.setattr(http.client, "HTTPConnection", factory)
    if defect:
        with pytest.raises(ValueError):
            read_loopback_probe(PROCESS_HEALTH_PATH)
    else:
        assert read_loopback_probe(PROCESS_HEALTH_PATH) == body
        response.read.assert_called_once_with(32769)
    factory.assert_called_once_with(
        "127.0.0.1", load_frozen_runtime_topology().backend.internal_http_port, timeout=10,
    )
    connection.request.assert_called_once_with(
        "GET", PROCESS_HEALTH_PATH, headers={"Connection": "close", "Accept": "application/json"},
    )
    connection.close.assert_called_once_with()


@pytest.mark.parametrize("mode", ("health", "ready", "degraded"))
def test_commands_separate_process_liveness_and_runtime_readiness(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode: str,
) -> None:
    """存活检查静默退出，全量维护校验构建身份和依赖状态。"""
    calls: list[str] = []

    def read(path: str) -> bytes:
        calls.append(path)
        return _health() if path == PROCESS_HEALTH_PATH else _ready(mode)

    monkeypatch.setattr(probe, "read_loopback_probe", read)
    assert probe.main(["--health-only"] if mode == "health" else list(_ARGS)) == 0
    output = capsys.readouterr()
    assert not output.err
    if mode == "health":
        assert calls == [PROCESS_HEALTH_PATH] and not output.out
    else:
        assert calls == [PROCESS_HEALTH_PATH, STORAGE_READINESS_PATH]
        result = json.loads(output.out)
        assert set(result) == {"health", "readiness"}
        assert result["health"]["build_commit"] == _COMMIT[:12]
        assert result["readiness"]["status"] == mode


@pytest.mark.parametrize(("body", "readiness", "args"), [
    (_health(), _ready(), ()), (_health(), _ready(), ("--health-only", *_ARGS)),
    (_health(), _ready(), (*_ARGS[:-1], "not-a-commit")),
    (_health(build_commit="b" * 12), _ready(), _ARGS), (_health(version="0.0.1"), _ready(), _ARGS),
    (_health(status="ready"), _ready(), _ARGS), (_health(extra="private-detail"), _ready(), _ARGS),
    (_health(checked_at="invalid"), _ready(), _ARGS),
    (_health().replace(b'"status":', b'"status":"private-detail","status":'), _ready(), _ARGS),
    (b"[]", _ready(), _ARGS), (b"\xff", _ready(), _ARGS), (_health(), b"{}", _ARGS),
    (_health(), _ready("not_ready"), _ARGS), (_health(), _ready("unknown"), _ARGS),
])
def test_probe_failure_is_redacted_and_nonzero(
    body: bytes, readiness: bytes, args: tuple[str, ...],
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """非法身份、未知字段或未就绪都必须失败，诊断不得包含响应内容。"""
    monkeypatch.setattr(probe, "read_loopback_probe", lambda path: body if path == PROCESS_HEALTH_PATH else readiness)
    assert probe.main(list(args)) == 2
    output = capsys.readouterr()
    assert output.out == "" and output.err == "[失败] 本机维护探测未通过\n"


@pytest.mark.parametrize("defect", ["port", "path", "redirect", "storage_unready", "ok"])
def test_workbench_probe_pins_address_and_uses_site_certificate(
    defect: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """工作台只访问本站的两个只读探针，允许就绪探针返回受限的故障摘要。"""
    import ssl
    from pathlib import Path

    factory = MagicMock()
    context = MagicMock()
    monkeypatch.setattr(http.client, "HTTPSConnection", factory)
    monkeypatch.setattr(ssl, "create_default_context", context)
    certificate = Path("site.crt")
    if defect in {"port", "path"}:
        with pytest.raises(ValueError):
            read_workbench_probe("/other" if defect == "path" else PROCESS_HEALTH_PATH,
                                 port=443 if defect == "port" else 8443, certificate=certificate)
        factory.assert_not_called()
        return
    connection = factory.return_value
    response = connection.getresponse.return_value.__enter__.return_value
    response.status = {"storage_unready": 503, "redirect": 302}.get(defect, 200)
    response.length = 2
    response.read.return_value = b"{}"
    response.getheader.side_effect = {"Content-Type": "application/json"}.get
    if defect == "redirect":
        with pytest.raises(ValueError):
            read_workbench_probe(STORAGE_READINESS_PATH, port=8443, certificate=certificate)
    else:
        result = read_workbench_probe(STORAGE_READINESS_PATH, port=8443, certificate=certificate)
        assert result == (response.status, b"{}")
    context.assert_called_once_with(cafile=str(certificate))
    factory.assert_called_once_with("127.0.0.1", 8443, context=context.return_value, timeout=10)
    connection.close.assert_called_once()
