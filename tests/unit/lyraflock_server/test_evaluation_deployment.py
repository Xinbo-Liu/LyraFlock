"""部署编排复用真实校准协议与候选预算；替换宿主执行，不将单测当成实机校准证据。"""

import json
import subprocess
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from deploy.workbench_host import evaluation_deployment, evaluation_readiness
from knowledge_base.evaluation.execution_input import CalibrationSelectionV1
from tests.repository_test_support import REPOSITORY_ROOT
from tests.unit.deployment._instance_test_support import WORKBENCH_RESOURCES


@pytest.mark.parametrize("outcome", ["ready", "unverified", "execution_failed"])
def test_calibration_uses_bound_selection_budget_and_independent_readback(
    monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    """探针只接冻结引用，执行失败不重试；返回码成功仍须独立核验发布记录。"""
    document = json.loads((REPOSITORY_ROOT / "docs/knowledge_base/contract/candidate-lock.json").read_text("utf-8"))
    document["fixed_policies"]["version_evaluation"]["execution"]["task_profile"]["maximum_runtime_seconds"] = 17
    paths = SimpleNamespace(host_path=lambda path: path, approved_root=None)
    monkeypatch.setattr(evaluation_deployment, "bind_isolated_deployment_paths_v1",
                        lambda **_kwargs: nullcontext(paths))
    monkeypatch.setattr(evaluation_deployment, "read_trusted_root_regular_v1",
                        lambda *_args, **_kwargs: json.dumps(document).encode())
    calls: list[dict[str, object]] = []
    checks: list[object] = []

    def execute(request: bytes, **kwargs: object) -> tuple[bytes, str]:
        """记录受控请求与继承的预算，模拟一次执行或执行失败。"""
        calls.append({"request": json.loads(request), **kwargs})
        if outcome == "execution_failed":
            raise RuntimeError("binding_probe_execution_failed")
        return b"{}", "sha256:" + "a" * 64

    def ready(installed: object) -> bool:
        """回读结果与执行返回码独立。"""
        checks.append(installed)
        return outcome == "ready"

    monkeypatch.setattr(evaluation_deployment, "run_binding_probe_v1", execute)
    monkeypatch.setattr(evaluation_deployment, "evaluation_calibration_ready", ready)
    reference = "01940000-0000-7000-8000-000000000001"
    selection = CalibrationSelectionV1(reference, reference, reference, "sha256:" + "b" * 64)
    installed = {"knowledge_root": str(Path("/isolated")), "knowledge_run_ref": reference,
                 "knowledge_instance_resources": WORKBENCH_RESOURCES.to_json_object()}
    if outcome == "ready":
        result = evaluation_deployment.prepare_evaluation(installed, selection)
        assert result == {"action": "prepare", "calibration_ready": True, "schedule_enabled": False}
    else:
        with pytest.raises((ValueError, RuntimeError), match="binding_probe_execution_failed|calibration_required"):
            evaluation_deployment.prepare_evaluation(installed, selection)
    assert len(calls) == 1 and calls[0]["timeout_seconds"] == 17
    assert calls[0]["request"] == {
        "procedure_id": document["derived_bindings"]["first-release-sufficiency-thresholds"]["procedure_id"],
        "calibration": selection.to_object(),
    }
    assert len(checks) == (0 if outcome == "execution_failed" else 1)


@pytest.mark.parametrize("failure", [None, FileNotFoundError, ValueError, subprocess.TimeoutExpired])
def test_evaluation_runtime_requires_registered_database_with_bounded_readonly_check(
    monkeypatch: pytest.MonkeyPatch, failure: type[Exception] | None,
) -> None:
    """暂存库缺件、登记失配和 helper 超时均阻止启用；不创建资源或泄露凭据。"""
    paths = SimpleNamespace(host_path=lambda path: path, approved_root=None)
    monkeypatch.setattr(evaluation_readiness, "bind_isolated_deployment_paths_v1",
                        lambda **_kwargs: nullcontext(paths))
    def read_secret(path: Path, **_kwargs: object) -> bytes:
        assert path == Path("/etc/lyraflock-kb/secrets/application_evaluation_postgres")
        return b"private"

    monkeypatch.setattr(evaluation_readiness, "read_trusted_root_regular_v1", read_secret)
    calls: list[float] = []

    def verify(bound: object, raw: bytes, *, timeout_seconds: float) -> None:
        assert bound is paths and raw == b"private"
        calls.append(timeout_seconds)
        if failure is subprocess.TimeoutExpired:
            raise subprocess.TimeoutExpired("helper", timeout_seconds)
        if failure is not None:
            raise failure("private failure")

    monkeypatch.setattr(evaluation_readiness, "require_registered_evaluation_postgres_secret", verify)
    installed = {"knowledge_root": "/isolated", "knowledge_run_ref": "01940000-0000-7000-8000-000000000001",
                 "knowledge_instance_resources": WORKBENCH_RESOURCES.to_json_object()}
    if failure is None:
        evaluation_readiness.require_evaluation_runtime_ready(installed)
    else:
        with pytest.raises(ValueError, match="^maintenance_evaluation_runtime_unavailable$"):
            evaluation_readiness.require_evaluation_runtime_ready(installed)
    assert calls == [5]


def test_expired_runtime_readiness_does_not_start_helper(monkeypatch: pytest.MonkeyPatch) -> None:
    """诊断用尽原总预算时不启动新核验，也不把一次采样延长为新的五秒窗口。"""
    monkeypatch.setattr(evaluation_readiness, "bind_isolated_deployment_paths_v1",
                        lambda **_kwargs: pytest.fail("expired readiness must not read or invoke"))
    with pytest.raises(ValueError, match="maintenance_evaluation_runtime_unavailable"):
        evaluation_readiness.require_evaluation_runtime_ready({}, timeout_seconds=0)
