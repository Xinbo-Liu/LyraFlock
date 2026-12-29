"""验证正式 TLS 边缘探针的受限容器命令与结果闭包。"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from deploy.control_plane.contracts import CompletedCommand
from deploy.edge_probe_control import (
    EdgeProbeError,
    EdgeProbeFailureKind,
    EdgeProbeRequest,
    run_tls_edge_probe,
)
from tests.unit.deployment.support import StaticCommandRunner

ROOT = Path(__file__).resolve().parents[3]
_SUCCESS_DOCUMENT = json.dumps(
    {
        "schema": "lyraflockTlsEdgeProbe/v1",
        "tls_identity": "verified",
        "backend_route": "verified",
        "authentication_boundary": "enforced",
    }
)


def _request(tmp_path: Path) -> EdgeProbeRequest:
    """构造不访问真实证书的绝对路径探针请求。

    参数:
        tmp_path（Path）表示 pytest 分配的隔离临时目录。

    返回:
        EdgeProbeRequest: 使用合成登记对象的边缘探针请求。
    """

    return EdgeProbeRequest(
        operations_image="sha256:" + "a" * 64,
        operations_image_release_root=ROOT,
        gateway_container_id="b" * 64,
        certificate_file=tmp_path / "server.crt",
        tls_identity_ipv4="198.51.100.30",
        registered_ipv4s=("198.51.100.30",),
        gateway_port=8080,
        public_port=8443,
        backend_host="backend",
        backend_port=8000,
    )


def test_edge_probe_runs_restricted_container_without_credentials(
    tmp_path: Path,
) -> None:
    """容器只挂载叶证书，并以固定安全选项执行目标镜像内探针。"""

    runner = StaticCommandRunner(
        {},
        fallback=CompletedCommand((), 0, _SUCCESS_DOCUMENT, ""),
    )

    result = run_tls_edge_probe(_request(tmp_path), run_container=runner.run)

    command = runner.commands[0]
    assert command[:5] == (
        "docker",
        "create",
        "--rm",
        "--network",
        "container:" + "b" * 64,
    )
    for required in ("--read-only", "--cap-drop", "ALL", "no-new-privileges:true"):
        assert required in command
    assert "scripts.operations.runtime.tls_edge_probe" in command
    assert command[command.index("--tls-identity-ipv4") + 1] == "198.51.100.30"
    assert command[command.index("--gateway-port") + 1] == "8080"
    assert command[command.index("--public-port") + 1] == "8443"
    assert command[command.index("--backend-host") + 1 : command.index("--backend-port") + 2] == (
        "backend",
        "--backend-port",
        "8000",
    )
    assert not any("token" in argument.lower() or "authorization" in argument.lower() for argument in command)
    assert result == {
        "schema": "lyraflockTlsEdgeProbe/v1",
        "tls_identity": "verified",
        "backend_route": "verified",
        "authentication_boundary": "enforced",
    }


def test_edge_probe_rejects_missing_role_contract_before_container_run(
    tmp_path: Path,
) -> None:
    """冻结 release 缺少 operations 入口合同时不得到达 Docker 副作用边界。"""

    called = False

    def must_not_run(_command: object) -> CompletedCommand:
        nonlocal called
        called = True
        raise AssertionError("runtime module 合同失败后不得执行容器")

    with pytest.raises(EdgeProbeError) as captured:
        run_tls_edge_probe(
            replace(_request(tmp_path), operations_image_release_root=tmp_path),
            run_container=must_not_run,
        )

    assert captured.value.kind is EdgeProbeFailureKind.INPUT
    assert called is False


@pytest.mark.parametrize(
    ("request_mutation", "returncode", "stdout", "kind"),
    (
        ("relative-certificate", 0, "{}", EdgeProbeFailureKind.INPUT),
        ("unverified-image", 0, "{}", EdgeProbeFailureKind.INPUT),
        ("unverified-gateway", 0, "{}", EdgeProbeFailureKind.INPUT),
        ("invalid-public-port", 0, "{}", EdgeProbeFailureKind.INPUT),
        ("invalid-tls-identity", 0, "{}", EdgeProbeFailureKind.INPUT),
        ("invalid-gateway-port", 0, "{}", EdgeProbeFailureKind.INPUT),
        ("invalid-backend", 0, "{}", EdgeProbeFailureKind.INPUT),
        (None, 2, "{}", EdgeProbeFailureKind.EXECUTION),
        (None, 0, "{}", EdgeProbeFailureKind.DOCUMENT),
    ),
)
def test_edge_probe_fails_closed_by_boundary(
    tmp_path: Path,
    request_mutation: str | None,
    returncode: int,
    stdout: str,
    kind: EdgeProbeFailureKind,
) -> None:
    """输入、进程与机器文档失败保持独立稳定分类。"""

    request = _request(tmp_path)
    if request_mutation == "relative-certificate":
        request = replace(request, certificate_file=Path("server.crt"))
    elif request_mutation == "unverified-image":
        request = replace(request, operations_image="operations:latest")
    elif request_mutation == "unverified-gateway":
        request = replace(request, gateway_container_id="gateway")
    elif request_mutation == "invalid-public-port":
        request = replace(request, public_port=65536)
    elif request_mutation == "invalid-tls-identity":
        request = replace(request, tls_identity_ipv4="127.0.0.1")
    elif request_mutation == "invalid-gateway-port":
        request = replace(request, gateway_port=0)
    elif request_mutation == "invalid-backend":
        request = replace(request, backend_host="backend.example")

    with pytest.raises(EdgeProbeError) as captured:
        run_tls_edge_probe(
            request,
            run_container=lambda command: CompletedCommand(tuple(command), returncode, stdout, ""),
        )

    assert captured.value.kind is kind
