"""PG 管理 CLI 只接受显式登记配置；解析失败不会猜测活动实例或回显凭据。"""

import argparse
import asyncio
import hashlib
import io
import json
import sys
from contextlib import nullcontext, suppress
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent_contracts.deployment.storage.generation import StorageGenerationCommand
from app.infrastructure.async_io import BoundedBlockingIoRunner
from app.infrastructure.postgres import PostgresDatabase, PostgresProfile
from scripts.operations.storage_generation import cli
from scripts.operations.storage_generation.cli import build_parser, load_generation_binding
from scripts.operations.storage_generation.models import StorageGenerationState


def _configuration(tmp_path: Path) -> tuple[Path, Path, dict[str, object]]:
    binding, registry = tmp_path / "generation.json", tmp_path / "resources.json"
    value: dict[str, object] = {
        "format": "lyraflockPostgresGeneration/v2", "instance_id": "pg-candidate",
        "resources_manifest": str(registry), "profile_file": str(tmp_path / "migration.json"),
        "control_root": str(tmp_path / "control"), "operation_lock": str(tmp_path / "operation.lock"),
        "operation_lock_gid": 10001, "deployment_kind": "production", "upload_root": str(tmp_path / "uploads"),
        "roles": {"app_core": "synthetic_core", "wb_identity": "synthetic_identity"},
        "governance": {name: str(tmp_path / name) for name in ("deletion_ledger", "revocation_ledger", "key_file")},
    }
    raw = json.dumps(value).encode()
    binding.write_bytes(raw)
    binding.chmod(0o600)
    registry.write_text(json.dumps({
        "instance_id": "pg-candidate",
        "storage_generation_binding": {"path": str(binding), "sha256": hashlib.sha256(raw).hexdigest()},
    }))
    registry.chmod(0o600)
    return binding, registry, value


@pytest.mark.parametrize("command", tuple(StorageGenerationCommand))
def test_every_registered_command_has_explicit_binding_and_revision(command: StorageGenerationCommand) -> None:
    argv = ["--binding", "/explicit/candidate.json", command.value]
    if command is not StorageGenerationCommand.STATUS:
        argv += ["--expected-revision", "4"]
    if command is StorageGenerationCommand.ADOPT_RESTORE:
        argv += ["--source-digest", "a" * 64]
    parsed = build_parser().parse_args(argv)
    assert parsed.binding == Path("/explicit/candidate.json") and parsed.command == command.value


@pytest.mark.usefixtures("prevalidated_windows_private_acl")
def test_registered_private_binding_round_trip(tmp_path: Path) -> None:
    binding, _, expected = _configuration(tmp_path)
    assert load_generation_binding(binding) == expected


@pytest.mark.usefixtures("prevalidated_windows_private_acl")
@pytest.mark.parametrize(
    "defect,reason",
    [
        ("missing", "PostgreSQL 候选配置不存在或不可检查"),
        ("identity", "PostgreSQL 候选配置与资源清单不符"),
        ("digest", "PostgreSQL 候选配置与资源清单不符"),
        ("path", "PostgreSQL 候选配置与资源清单不符"),
        ("relative", "受管路径必须绝对且无重定向"),
        ("unregistered_field", "PostgreSQL 候选配置字段非法"),
    ],
    ids=("missing", "identity", "digest", "path", "relative", "unregistered_field"),
)
def test_binding_cannot_fall_back_or_change_registered_resources(tmp_path: Path, defect: str, reason: str) -> None:
    """每项缺陷触发对应的配置拒绝，权限读取故障不能替代目标分支。"""
    binding, registry, value = _configuration(tmp_path)
    if defect == "missing":
        binding.unlink()
    elif defect in {"identity", "digest", "path"}:
        registration = json.loads(registry.read_text())
        if defect == "identity":
            registration["instance_id"] = "active-instance"
        else:
            registration["storage_generation_binding"][defect if defect == "path" else "sha256"] = "unrelated"
        registry.write_text(json.dumps(registration))
    else:
        if defect == "relative":
            value["operation_lock"] = "active-default.lock"
        else:
            value["fallback"] = "/active"
        binding.write_text(json.dumps(value))
    with pytest.raises(ValueError, match=f"^{reason}$"):
        load_generation_binding(binding)


@pytest.mark.parametrize("case", ("unknown-option", "unknown-command", "invalid-integer", "abbreviated-option"))
def test_parser_failure_does_not_echo_secret(case: str, capsys: pytest.CaptureFixture[str]) -> None:
    """拒绝未知参数、无效数值和缩写时不回显凭据或终端控制字符。"""
    secret = "synthetic-credential-invalid-\x1b[31m"
    suffix = {
        "unknown-option": ("status", "--" + secret),
        "unknown-command": (secret,),
        "invalid-integer": ("prepare-empty", "--expected-revision", secret),
        "abbreviated-option": ("prepare-empty", "--expected-rev", secret),
    }[case]
    with pytest.raises(SystemExit) as caught:
        build_parser().parse_args(("--binding", "/candidate", *suffix))
    output = capsys.readouterr().err
    assert caught.value.code == 2
    assert "synthetic-credential" not in output
    assert "\x1b" not in output


@pytest.mark.parametrize("failure", (None, "operation", "write", "flush"))
def test_state_receipt_output_failure_does_not_repeat_or_misclassify_operation(
    failure: str | None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """状态已形成后的写入和刷新失败单独报告；操作不重跑，也不要求真实数据库或 root 锁。"""
    class Output(io.StringIO):
        def write(self, value: str) -> int:
            if failure == "write":
                raise OSError("synthetic private output failure")
            return super().write(value)

        def flush(self) -> None:
            if failure == "flush":
                raise BrokenPipeError("synthetic private output failure")

    receipt = {"revision": 4, "phase": "active"}
    operation = AsyncMock(
        return_value=receipt,
        side_effect=RuntimeError("synthetic private operation failure") if failure == "operation" else None,
    )
    output, diagnostics = Output(), io.StringIO()
    monkeypatch.setattr(cli, "load_generation_binding", lambda _path: {
        "operation_lock": str(tmp_path / "operation.lock"), "operation_lock_gid": 10001,
    })
    monkeypatch.setattr(cli, "hold_bound_operation_lock", lambda *_args, **_kwargs: nullcontext())
    monkeypatch.setattr(cli, "_run", operation)
    monkeypatch.setattr(sys, "stdout", output)
    monkeypatch.setattr(sys, "stderr", diagnostics)

    exit_code = cli.main(("--binding", str(tmp_path / "binding"), "promote", "--expected-revision", "3"))

    operation.assert_awaited_once()
    if failure is None:
        assert exit_code == 0 and json.loads(output.getvalue()) == receipt
        assert diagnostics.getvalue() == ""
    elif failure == "operation":
        assert exit_code == 2 and output.getvalue() == ""
        assert json.loads(diagnostics.getvalue()) == {
            "result": "failed_closed", "error_code": "POSTGRES_GENERATION_OPERATION_FAILED",
        }
    else:
        assert exit_code == 3 and output.closed
        assert json.loads(diagnostics.getvalue()) == {
            "result": "result_unavailable", "error_code": "POSTGRES_GENERATION_RESULT_EMISSION_FAILED",
        }


@pytest.mark.parametrize("failure", ("ordinary", "control-group", "runner-failure", "observer-runner-failure"))
def test_database_close_failure_still_closes_owned_file_runner(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: str,
) -> None:
    """CLI 关闭保留主体控制组，并将真实 runner 关闭失败与主体或观察者取消一并交付。"""
    profile = PostgresProfile(
        "candidate", "database", "generation-1", "app_ops", "localhost", "127.0.0.1", 5432,
        "application", "migrator", "synthetic-only-password", sslmode="disable", purpose="migration", max_size=1,
    )
    error: BaseException = (
        BaseExceptionGroup("database close", [ValueError("ordinary"), asyncio.CancelledError("original")])
        if failure == "control-group"
        else asyncio.CancelledError("original") if failure == "runner-failure"
        else OSError("synthetic database close failure")
    )
    error.__cause__ = ValueError("synthetic database close cause")
    close_error = OSError("synthetic runner close failure") if failure.endswith("runner-failure") else None
    cause = error.__cause__
    value: dict[str, object] = {
        "profile_file": str(tmp_path / "profile"), "instance_id": "candidate", "governance": {
            name: str(tmp_path / name) for name in ("deletion_ledger", "revocation_ledger", "key_file")
        }, "deployment_kind": "production", "control_root": str(tmp_path / "control"),
        "upload_root": str(tmp_path / "uploads"),
        "roles": {},
    }

    async def scenario() -> None:
        database = PostgresDatabase(profile)
        monkeypatch.setattr(database, "_pool", SimpleNamespace(close=AsyncMock(side_effect=error)))
        runner = BoundedBlockingIoRunner(max_workers=1)
        original_shutdown = runner._executor.shutdown
        owner = asyncio.current_task()
        assert owner is not None
        shutdown_calls = 0

        def shutdown(*, wait: bool = True, cancel_futures: bool = False) -> None:
            nonlocal shutdown_calls
            original_shutdown(wait=wait, cancel_futures=cancel_futures)
            shutdown_calls += 1
            if failure != "ordinary":
                owner.cancel("runner close cancellation")
            if close_error is not None:
                raise close_error

        monkeypatch.setattr(runner._executor, "shutdown", shutdown)
        monkeypatch.setattr(cli, "load_postgres_profile", lambda _path: profile)
        def open_database(registered: PostgresProfile) -> PostgresDatabase:
            assert registered == profile
            return database

        monkeypatch.setattr(cli, "PostgresDatabase", open_database)
        monkeypatch.setattr(cli, "BoundedBlockingIoRunner", lambda **_options: runner)
        monkeypatch.setattr(cli, "StorageGenerationService", lambda **options: SimpleNamespace(
            database=options["database"],
            promote_prepared=AsyncMock(return_value=StorageGenerationState.initial()),
        ))
        try:
            with pytest.raises(BaseExceptionGroup if close_error is not None else type(error)) as caught:
                await cli._run(argparse.Namespace(command="promote", expected_revision=0), value)
            if close_error is None:
                assert caught.value is error and caught.value.__cause__ is cause
            else:
                assert isinstance(caught.value, BaseExceptionGroup)
                control, reported_close = caught.value.exceptions
                if failure == "runner-failure":
                    assert control is error and control.__cause__ is cause
                else:
                    assert isinstance(control, asyncio.CancelledError)
                    assert control.args == ("runner close cancellation",)
                    assert caught.value.__context__ is error and not caught.value.__suppress_context__
                assert reported_close is close_error and reported_close.__cause__ is None
            assert shutdown_calls == 1
        finally:
            with suppress(OSError):
                await runner.aclose()

    asyncio.run(scenario())
