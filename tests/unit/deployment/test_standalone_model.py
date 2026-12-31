"""单机容器的模型授权、私密投影与首次登记，测试不连接真实服务或数据库。"""

from __future__ import annotations

import asyncio
import io
import os
import sys
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from agent_contracts.runtime.model_configuration import TEXT_CHECK_MAX_SECONDS, TextCheckResult
from app.composition.workbench.oci_configuration import OciWorkbenchConfiguration
from app.filesystem.runtime_volume_locks import OperationLockMode
from app.settings.deployment import config_environment_name
from lyraflock_server.oci import standalone_model as runtime
from lyraflock_server.standalone_config import InstallationReceipt
from scripts.operations.workbench.initial_access import service_certificate
from scripts.operations.workbench_compose import model

_OLLAMA = [
    "--provider", "ollama", "--endpoint", "https://inference.example.test:11434", "--address", "172.25.0.5",
    "--model", "sample",
]
_VLLM = ["--provider", "vllm", "--endpoint", "https://10.0.0.2", "--model", "sample", "--context-length", "8192"]
_PROVIDER = config_environment_name("model_gateway_provider_ref")
_CREDENTIAL_FILE = config_environment_name("model_gateway_credential_file")


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> OciWorkbenchConfiguration:
    """将所有文件重定向到独立测试目录，隔离仅支持 POSIX 的属主核验与运维锁。"""
    instance = OciWorkbenchConfiguration(
        schema_version=1, storage_instance_id="test", storage_generation="generation", database_id="database",
        public_origin="https://127.0.0.1:9443", knowledge_network=None,
    )
    monkeypatch.setattr(OciWorkbenchConfiguration, "data_root", tmp_path)
    monkeypatch.setattr(OciWorkbenchConfiguration, "load", lambda: instance)
    monkeypatch.setattr(model, "_TARGET", tmp_path / "model.json")
    monkeypatch.setattr(model, "hold_bound_operation_lock", Mock(return_value=nullcontext()))
    monkeypatch.setattr(runtime, "read_exact_regular_file_v1", lambda path, **_kwargs: path.read_bytes())
    monkeypatch.setattr(os, "environ", {})

    def publish(path: Path, data: bytes, *, owner: int) -> None:
        """模拟只允许新增文件的安装发布，替换动作仍由实际业务代码完成。"""
        assert owner == 10001
        with path.open("xb") as stream:
            stream.write(data)

    monkeypatch.setattr(model, "publish", publish)
    return instance


@pytest.fixture
def isolated(config: OciWorkbenchConfiguration, monkeypatch: pytest.MonkeyPatch) -> OciWorkbenchConfiguration:
    """模拟业务库初始为空。默认禁止访问外部网络，成功与失败由各用例明确选择。"""
    monkeypatch.setattr(model, "inspect_usage", AsyncMock(return_value=(False, False)))
    monkeypatch.setattr(runtime, "_active", AsyncMock(return_value=None))
    monkeypatch.setattr(runtime, "SafeUpstreamJsonClient", MagicMock())
    monkeypatch.setattr(runtime, "check_text", AsyncMock(side_effect=AssertionError("意外探测")))
    monkeypatch.setattr(runtime, "manage_bound_models", AsyncMock(side_effect=AssertionError("意外登记")))
    return config


def test_initially_offline_then_interactive_candidate_is_local_only(
    isolated: OciWorkbenchConfiguration, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert model.status() == "unconfigured"
    with runtime.project_model(isolated, model._TARGET):
        assert _PROVIDER not in os.environ
    lock = Mock(return_value=nullcontext())
    monkeypatch.setattr(model, "hold_bound_operation_lock", lock)
    answers = iter(["ollama", "https://inference.example.test", "10.0.0.8", "my-model"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
    assert model.main([]) == 0
    assert model.status() == "pending"
    candidate, receipt = runtime.read_model(isolated, model._TARGET)
    assert candidate is not None and receipt is None
    assert candidate.service.network == "10.0.0.8/32"
    assert not candidate.service.tools and not candidate.service.structured_output
    assert candidate.service.credential is False
    lock.assert_called_once_with(
        model._LOCK, mode=OperationLockMode.EXCLUSIVE_MAINTENANCE, expected_effective_uid=0,
    )


@pytest.mark.parametrize("arguments", [
    _OLLAMA[:4] + _OLLAMA[6:], _VLLM[:-2], _OLLAMA + ["--context-length", "4096"],
    _OLLAMA + ["--address", "127.0.0.1"], _OLLAMA + ["--address", "169.254.169.254"],
    _OLLAMA + ["--address", "10.0.0.0/24"], _OLLAMA + ["--endpoint", "https://10.0.0.2"],
    _OLLAMA + ["--endpoint", "http://172.25.0.5"], _OLLAMA + ["--endpoint", "https://db"],
    _OLLAMA + ["--endpoint", "https://private@inference.example.test"],
    _OLLAMA + ["--endpoint", "https://inference.example.test?private"],
    _OLLAMA + ["--credential", "private"], _OLLAMA + ["--replace-pending"],
])
def test_rejects_unsafe_or_incomplete_authorization_without_echo(
    isolated: OciWorkbenchConfiguration, arguments: list[str], capsys: pytest.CaptureFixture[str],
) -> None:
    assert model.main(arguments) == 2
    capture = capsys.readouterr()
    assert "private" not in capture.err + capture.out
    assert not model._TARGET.exists()


def test_probe_failure_preserves_login_until_explicit_retry(
    isolated: OciWorkbenchConfiguration, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    assert model.main(_OLLAMA) == 0
    initial = model._TARGET.read_bytes()
    probe = AsyncMock(return_value=TextCheckResult.ACCESS)
    monkeypatch.setattr(runtime, "check_text", probe)
    for _ in range(2):
        with runtime.project_model(isolated, model._TARGET):
            assert _PROVIDER not in os.environ
        assert model.status() == "failed (authorization_failed)"
    probe.assert_awaited_once()
    assert 0 < probe.call_args.kwargs["timeout"] <= TEXT_CHECK_MAX_SECONDS
    assert model.main(_OLLAMA) == 2
    assert model.main(_VLLM[:-2] + ["--replace-pending"]) == 2
    assert model._TARGET.read_bytes() == initial
    assert model.main(_OLLAMA + ["--replace-pending"]) == 0
    assert model._TARGET.read_bytes() != initial and model.status() == "pending"
    capture = capsys.readouterr()
    assert "inference.example.test" not in capture.err + capture.out
    assert "sample" not in capture.err + capture.out


def test_real_ollama_probe_sends_only_synthetic_text_before_registration(
    config: OciWorkbenchConfiguration, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """只替代 HTTP 收发，检查正式编译器、固定请求和流式终帧如何衔接首次登记。"""
    monkeypatch.setattr(model, "inspect_usage", AsyncMock(return_value=(False, False)))
    assert model.main(_OLLAMA) == 0
    candidate, _ = runtime.read_model(config, model._TARGET)
    assert candidate is not None
    ref, env = candidate.compile(config)
    monkeypatch.setattr(runtime, "_active", AsyncMock(side_effect=[None, ref]))

    async def receive_text(
        url: str, body: dict[str, object], *,
        receive: Callable[[dict[str, object]], Awaitable[None]], **_kwargs: object,
    ) -> None:
        assert url == "https://inference.example.test:11434/api/chat"
        assert body["messages"] == [{"role": "user", "content": "Reply only OK."}]
        assert body["model"] == "sample" and body["stream"] is True and "tools" not in body
        assert _PROVIDER not in os.environ
        await receive({"model": "sample", "message": {"role": "assistant", "content": "OK"},
                       "done": True, "done_reason": "stop", "prompt_eval_count": 5, "eval_count": 1})

    post = AsyncMock(side_effect=receive_text)
    client = SimpleNamespace(post_ndjson_objects=post)
    monkeypatch.setattr(runtime, "SafeUpstreamJsonClient", Mock(return_value=nullcontext(client)))

    async def prepare(instance: OciWorkbenchConfiguration, action: str) -> dict[str, object]:
        assert instance is config and action == "prepare"
        post.assert_awaited_once()
        assert env.items() <= os.environ.items()
        return {"exit_code": 0}

    monkeypatch.setattr(runtime, "manage_bound_models", prepare)
    with runtime.project_model(config, model._TARGET):
        assert model.status() == "active"
        assert env.items() <= os.environ.items()
    assert env.keys().isdisjoint(os.environ)


def test_verified_candidate_recovers_lost_commit_receipt_without_resending(
    isolated: OciWorkbenchConfiguration, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert model.main(_VLLM) == 0
    current, _ = runtime.read_model(isolated, model._TARGET)
    assert current is not None
    ref, env = current.compile(isolated)
    probe = AsyncMock(return_value=TextCheckResult.VERIFIED)
    prepare = AsyncMock(side_effect=OSError("登记回复丢失"))
    monkeypatch.setattr(runtime, "check_text", probe)
    monkeypatch.setattr(runtime, "manage_bound_models", prepare)
    with pytest.raises(OSError, match="登记回复丢失"), runtime.project_model(isolated, model._TARGET):
        pytest.fail("未确认提交前不得提供服务")
    assert env.keys().isdisjoint(os.environ) and model.status() == "pending"
    monkeypatch.setattr(runtime, "_active", AsyncMock(return_value=ref))
    for _ in range(2):
        with runtime.project_model(isolated, model._TARGET):
            assert env.items() <= os.environ.items()
        assert env.keys().isdisjoint(os.environ) and model.status() == "active"
    prepare.assert_awaited_once_with(isolated, "prepare")
    probe.assert_awaited_once()
    assert model.main(_OLLAMA + ["--replace-pending"]) == 2
    model._TARGET.write_bytes(model._TARGET.read_bytes().replace(b"10.0.0.2", b"10.0.0.3"))
    assert model.status() == "invalid"
    with pytest.raises(ValueError, match="revision_mismatch"), runtime.project_model(isolated, model._TARGET):
        pytest.fail("禁止沿用原地址回执")


def test_preparation_requires_actual_database_selection(
    isolated: OciWorkbenchConfiguration, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert model.main(_OLLAMA) == 0
    candidate, _ = runtime.read_model(isolated, model._TARGET)
    assert candidate is not None
    ref, _ = candidate.compile(isolated)
    monkeypatch.setattr(runtime, "_active", AsyncMock(side_effect=[None, None, None, ref, None]))
    probe = AsyncMock(return_value=TextCheckResult.VERIFIED)
    monkeypatch.setattr(runtime, "check_text", probe)
    monkeypatch.setattr(runtime, "manage_bound_models", AsyncMock(return_value={"exit_code": 0}))
    with pytest.raises(ValueError, match="registration_failed"), runtime.project_model(isolated, model._TARGET):
        pytest.fail("数据库缺少选择")
    with runtime.project_model(isolated, model._TARGET):
        assert _PROVIDER in os.environ
    assert model.status() == "active"
    with pytest.raises(ValueError, match="selection_missing"), runtime.project_model(isolated, model._TARGET):
        pytest.fail("曾生效的选择丢失不应重新登记")
    probe.assert_awaited_once()


def test_rejects_existing_model_busy_database_and_uncontrolled_environment(
    isolated: OciWorkbenchConfiguration, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert model.main(_OLLAMA) == 0
    initial = model._TARGET.read_bytes()
    for usage in ((True, False), (False, True)):
        monkeypatch.setattr(model, "inspect_usage", AsyncMock(return_value=usage))
        assert model.main(_VLLM + ["--replace-pending"]) == 2
        assert model._TARGET.read_bytes() == initial
    monkeypatch.setenv(config_environment_name("model_gateway_additional_models"), "[]")
    with pytest.raises(ValueError, match="environment_forbidden"), runtime.project_model(isolated, model._TARGET):
        pytest.fail("拒绝环境绕过")


def test_secret_stays_in_private_files_and_never_enters_status_or_logs(
    isolated: OciWorkbenchConfiguration, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    token = "fixture-private-value"
    args = _VLLM + ["--credential-stdin"]
    for value in (b"", b"two\nlines", b"x" * 8193):
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(value), isatty=lambda: False))
        assert model.main(args) == 2
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(token.encode() + b"\n"), isatty=lambda: False))
    monkeypatch.setattr(OciWorkbenchConfiguration, "backup_key_file", isolated.data_root / "storage_backup_key")
    monkeypatch.setattr(runtime, "registration_for_installation", lambda _: (("sample-ref", None, None),))
    assert model.main(args) == 0
    candidate, _ = runtime.read_model(isolated, model._TARGET)
    assert candidate is not None and token not in repr(candidate) + candidate.model_dump_json()
    monkeypatch.setattr(runtime, "_active", AsyncMock(side_effect=[None, "sample-ref"]))
    monkeypatch.setattr(runtime, "profile_for_probe", Mock(return_value=SimpleNamespace(timeout_seconds=10)))
    monkeypatch.setattr(runtime, "check_text", AsyncMock(return_value=TextCheckResult.VERIFIED))
    monkeypatch.setattr(runtime, "manage_bound_models", AsyncMock(return_value={"exit_code": 0}))
    with runtime.project_model(isolated, model._TARGET):
        target = Path(os.environ[_CREDENTIAL_FILE])
        assert target.read_bytes() == token.encode() and token not in str(os.environ)
    assert not target.exists() and model.status() == "active"
    capture = capsys.readouterr()
    assert token not in capture.out + capture.err + runtime._receipt_path(isolated).read_text(encoding="utf-8")


def test_usage_check_rejects_stale_receipts_and_reports_pending_work(
    config: OciWorkbenchConfiguration, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes

    _, pem = service_certificate()
    receipt = InstallationReceipt(
        instance_id=config.storage_instance_id, database_id=config.database_id,
        storage_generation=config.storage_generation, system_identifier="42", commit="a" * 40, port=9443,
        certificate_sha256=x509.load_pem_x509_certificate(pem).fingerprint(hashes.SHA256()).hex(),
    ).model_dump_json().encode()
    monkeypatch.setenv("LYFK_PORT", "9443")
    monkeypatch.setenv("LYRAFLOCK_AI_BUILD_COMMIT", "a" * 40)
    monkeypatch.setattr(model, "read_trusted_root_regular_v1",
                        lambda path, **_kwargs: pem if path.name == "site.crt" else receipt)
    monkeypatch.setattr(model, "read_exact_regular_file_v1", Mock(return_value=config.storage_instance_id.encode()))
    monkeypatch.setattr(model, "read_secret", Mock(return_value=b"other"))
    intent = SimpleNamespace(system_id="41")
    cluster = AsyncMock(return_value=(intent, SimpleNamespace(profiles={"app_core": "profile"})))
    monkeypatch.setattr(model, "cluster", cluster)
    with pytest.raises(ValueError, match="installation_mismatch"):
        asyncio.run(model.inspect_usage(config))
    cluster.assert_not_awaited()
    monkeypatch.setattr(model, "read_secret", Mock(return_value=receipt))
    with pytest.raises(ValueError, match="cluster_mismatch"):
        asyncio.run(model.inspect_usage(config))
    intent.system_id = "42"
    db = MagicMock()
    tx = db.transaction.return_value.__aenter__.return_value
    tx.fetch_one = AsyncMock(side_effect=[{"model_ref": "existing"}, {"found": 1}, None, None])
    monkeypatch.setattr(model, "PostgresDatabase", Mock(return_value=nullcontext(db)))
    monkeypatch.setattr(model, "require_database_binding", Mock())
    assert asyncio.run(model.inspect_usage(config)) == (True, True)
    assert asyncio.run(model.inspect_usage(config)) == (False, False)
    db.transaction.assert_called_with(read_only=True)
