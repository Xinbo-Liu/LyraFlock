"""本地业务工作台 Python 入口的物理路径归属测试。"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from collections.abc import Callable, Coroutine
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Never

import pytest

from agent_contracts.deployment.runtime_layout import (
    CONTAINER_SECRET_ROOT_PATH,
    HOST_SUDO_EXECUTABLE_PATH,
    KNOWLEDGE_ACCESS_CHANGE_TASK_ROOT_PATH,
    KNOWLEDGE_CANONICAL_ROOT_PATH,
    KNOWLEDGE_CAS_ROOT_PATH,
    KNOWLEDGE_CONTENT_TASK_BROKER_ROOT_PATH,
    KNOWLEDGE_DATA_ROOT_PATH,
    KNOWLEDGE_KBCTL_CONTEXT_ROOT_PATH,
    KNOWLEDGE_KBCTL_REQUEST_ROOT_PATH,
    KNOWLEDGE_LIBEXEC_ROOT_PATH,
    KNOWLEDGE_MANAGED_SERVICE_PATTERN_V1,
    KNOWLEDGE_MANAGED_UNIT_PREFIX_V1,
    KNOWLEDGE_PERSISTENT_SERVICE_PATTERN_V1,
    KNOWLEDGE_PERSISTENT_SERVICE_UNITS_V1,
    KNOWLEDGE_QDRANT_TASK_ROOT_PATH,
    KNOWLEDGE_RUNTIME_DIRECTORY_PATHS_V1,
    KNOWLEDGE_RUNTIME_ROOT_PATH,
    KNOWLEDGE_SECRET_TMPFS_ROOT_PATH,
    KNOWLEDGE_SNAPSHOT_STAGING_BUILD_ROOT_PATH,
    KNOWLEDGE_SYSTEMD_TARGET_UNIT_V1,
    KNOWLEDGE_TASK_BROKER_ROOT_PATH,
    KNOWLEDGE_TASK_BROKER_STATE_ROOT_PATH,
    KNOWLEDGE_TASK_INPUT_ROOT_PATH,
    KNOWLEDGE_TASK_RESULT_ROOT_PATH,
    KNOWLEDGE_VERSION_BASELINE_RUNTIME_PATH,
    SUDOERS_DROPIN_ROOT_PATH,
    SYSTEMD_CONFIG_ROOT_PATH,
    SYSTEMD_UNIT_ROOT_PATH,
    TMPFILES_CONFIG_ROOT_PATH,
    WORKBENCH_CONFIG_ROOT_PATH,
    WORKBENCH_DIAGNOSTICS_HELPER_PATH,
    WORKBENCH_EVALUATION_PREPARATION_KIND_V1,
    WORKBENCH_EVALUATION_PREPARATION_UNIT_PREFIX_V1,
    WORKBENCH_INSTALLATION_PATH,
    WORKBENCH_LIBEXEC_ROOT_PATH,
    WORKBENCH_MAINTENANCE_HELPER_PATH,
    WORKBENCH_OPERATION_HELPER_PATH,
    WORKBENCH_SERVICE_UNITS_V1,
    workbench_frontend_artifact_path_v1,
)
from agent_contracts.observability.runtime_logs import RUNTIME_LOG_UNITS_V1, RuntimeLogQueryV1, RuntimeOverviewV1
from app.composition.workbench import installation
from app.composition.workbench.installation import WorkbenchInstallation
from app.infrastructure.async_io import BoundedBlockingIoRunner
from app.infrastructure.postgres import PostgresDatabase, PostgresProfile
from business_workbench.management_contracts import KnowledgeManagementError
from business_workbench.ocr.journal import OcrDeletionJournal
from business_workbench.ocr.store import OcrStore
from business_workbench.preview_io import MaterialContentReadError
from deploy.knowledge_base import install_linux
from deploy.workbench_host import manage_linux, native_installation
from knowledge_base.workers import one_shot_files
from lyraflock_server.native import material_reader as preview_io
from lyraflock_server.native import operation_runtime
from lyraflock_server.native.diagnostic_reader import HostDiagnosticReader
from lyraflock_server.native.import_preparation_client import LocalImportPreparation
from tests.unit.lyraflock_server.installation_support import (
    installation_configuration,
    installation_for,
    postgres_installation_for,
)


def test_lyraflock_server_help_needs_no_runtime_and_creates_no_state(tmp_path: Path) -> None:
    """从空目录直接启动模块，在只有标准库和入口源码时也能读取中文帮助。"""
    root = Path(__file__).resolve().parents[3]
    outside = tmp_path / "outside checkout"
    outside.mkdir()
    completed = subprocess.run(
        [sys.executable, "-BS", "-m", "lyraflock_server.native", "--help"],
        cwd=outside,
        env={**os.environ, "PYTHONIOENCODING": "utf-8",
             "PYTHONPATH": str(root / "src")},
        capture_output=True, text=True, encoding="utf-8", timeout=10,
    )
    assert completed.returncode == 0, completed.stderr
    assert "用法:" in completed.stdout and "选项:" in completed.stdout
    assert "reset-password" in completed.stdout and "show-config" in completed.stdout
    assert "init-admin" not in completed.stdout
    assert not list(outside.iterdir())


@pytest.mark.parametrize(
    ("launcher", "package_path"),
    [
        ("install_workbench_linux.py", "src/business_workbench"),
        ("install_knowledge_linux.py", "deploy/knowledge_base"),
    ],
)
@pytest.mark.parametrize("python_flags", ["-IB", "-BS"], ids=("isolated-with-site", "no-site-with-environment"))
def test_fresh_install_launcher_finds_checkout_without_pth(
    tmp_path: Path,
    launcher: str,
    package_path: str,
    python_flags: str,
) -> None:
    """两个首装入口隔离定位 bootstrap，完整转交复杂参数、输出和失败状态，不注入正式源码。"""
    source_root = Path(__file__).resolve().parents[3]
    checkout = tmp_path / "checkout with spaces"
    script = checkout / "scripts" / launcher
    script.parent.mkdir(parents=True)
    script.write_bytes((source_root / "scripts" / launcher).read_bytes())
    package = checkout / package_path
    package.mkdir(parents=True)
    if launcher == "install_knowledge_linux.py":
        (checkout / "deploy/__init__.py").write_text("", encoding="utf-8")
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "install_linux.py").write_text(
        "import json, sys\ndef main():\n    print(json.dumps(sys.argv[1:]))\n    return 0\n",
        encoding="utf-8",
    )
    common = checkout / "scripts/common"
    common.mkdir()
    (checkout / "scripts/__init__.py").write_text("", encoding="utf-8")
    (common / "__init__.py").write_text("", encoding="utf-8")
    (common / "install_candidate.py").write_text(
        "import json, sys\n"
        "def main(role, source_root):\n"
        "    assert sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode\n"
        "    assert role in {'workbench', 'knowledge'}\n"
        "    assert not any(p.endswith('/src') or p.endswith('\\\\src') for p in sys.path)\n"
        "    print(json.dumps(sys.argv[1:]))\n"
        "    if '--fail' in sys.argv:\n"
        "        print('candidate bootstrap refused', file=sys.stderr)\n"
        "        return 23\n"
        "    return 0\n",
        encoding="utf-8",
    )
    (common / "instance_management.py").write_text(
        "from scripts.common.install_candidate import main\n"
        "def manage_instance(root, args):\n"
        "    import sys\n"
        "    assert args == sys.argv[1:]\n"
        "    return main('workbench', root)\n",
        encoding="utf-8",
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "pathlib.py").write_text("raise RuntimeError('caller pathlib entered bootstrap')\n", encoding="utf-8")
    (outside / "runpy.py").write_text("raise RuntimeError('caller runpy entered bootstrap')\n", encoding="utf-8")
    (outside / "subprocess.py").write_text(
        "raise RuntimeError('caller subprocess entered bootstrap')\n", encoding="utf-8"
    )
    environment = {**os.environ, "PYTHONPATH": str(outside)}
    completed = subprocess.run(
        [sys.executable, python_flags, str(script), "--config", "/example/install.json"],
        cwd=outside,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == '["--config", "/example/install.json"]'
    assert completed.stderr == ""
    arguments = ["--config", 'C:\\directory with spaces\\quote"value\\', "中文路径", "", "--fail"]
    failed = subprocess.run(
        [sys.executable, python_flags, str(script), *arguments],
        cwd=outside,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
        check=False,
    )
    assert failed.returncode == 23, failed.stderr
    assert json.loads(failed.stdout) == arguments
    assert failed.stderr.strip() == "candidate bootstrap refused"


def test_installation_separates_data_from_source_and_requires_https(tmp_path: Path) -> None:
    """安装入口拒绝仓库内数据与无 TLS 来源，不依赖操作者当前目录。"""
    data = installation_configuration(
        tmp_path, public_origin="https://kb.internal:8443"
    )
    installation = WorkbenchInstallation.model_validate(data)
    assert (
        installation.static_root
        == installation.application_instance_resources.host_path(
            workbench_frontend_artifact_path_v1(
                "a" * 40,
                "sha256:" + "b" * 64,
            )
        )
        / "site"
    )
    assert not installation.static_root.is_relative_to(installation.repository_root)
    with pytest.raises(ValueError, match="仓库外"):
        WorkbenchInstallation.model_validate({**data, "data_root": tmp_path / "source/state"})
    with pytest.raises(ValueError, match="HTTPS"):
        WorkbenchInstallation.model_validate({**data, "public_origin": "http://kb.internal"})


@pytest.mark.integration
def test_storage_lifespan_rejects_missing_admin_and_closes_domain_pools(
    tmp_path: Path,
    postgres_test_databases: dict[str, PostgresDatabase],
) -> None:
    """服务开放前核当前管理员；失败关闭所有真实 PG 池，域内不生成任何账户。"""
    from business_workbench.accounts import AccountError, AccountStore
    from business_workbench.uploads import UploadStore
    from lyraflock_server.runtime_storage import WorkbenchStorageLifecycle

    database = postgres_test_databases["wb_identity"]
    uploads = postgres_test_databases["wb_upload"]
    installation = postgres_installation_for(tmp_path, database)
    (tmp_path / "uploads").mkdir(mode=0o700)
    runner = BoundedBlockingIoRunner(max_workers=1)
    ocr_database = postgres_test_databases["wb_ocr"]
    ocr = OcrStore(ocr_database, OcrDeletionJournal(tmp_path / "ledger", tmp_path / "key", runner,
        database_id=ocr_database.profile.database_id, storage_generation=ocr_database.profile.storage_generation))
    lifecycle = WorkbenchStorageLifecycle(
        installation, AccountStore(database), UploadStore(tmp_path / "uploads", uploads), ocr, runner
    )

    async def scenario() -> None:
        with pytest.raises(AccountError, match="account_not_initialized"):
            await lifecycle.astart()
        assert database.pool_statistics() == uploads.pool_statistics() == ocr_database.pool_statistics() == {}
        await database.astart()
        try:
            async with database.transaction() as tx:
                row = await tx.fetch_one("SELECT COUNT(*) AS count FROM account")
                assert row is not None and row["count"] == 0
        finally:
            await database.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("failure_phase", ("startup", "shutdown"))
def test_storage_control_survives_cancellation_during_pool_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_phase: str,
) -> None:
    """真实 lifespan 保留启动或关闭退出叶并回收各职责池；池和查询端口替身不要求 PostgreSQL 服务。"""
    from dataclasses import replace

    from fastapi import FastAPI

    from app.main import build_runtime_lifespan
    from business_workbench.accounts import AccountStore
    from business_workbench.uploads import UploadStore
    from lyraflock_server.runtime_storage import WorkbenchStorageLifecycle

    profile = PostgresProfile(
        "test-workbench", "database", "generation", "wb_identity", "localhost", "127.0.0.1", 5432,
        "fixture", "runtime", "synthetic-password", sslmode="disable", max_size=1,
    )
    accounts_database = PostgresDatabase(profile)
    upload_database = PostgresDatabase(replace(profile, domain="wb_upload"))
    runner = BoundedBlockingIoRunner(max_workers=1)
    ocr_database = PostgresDatabase(replace(profile, domain="wb_ocr"))
    ocr = OcrStore(ocr_database, OcrDeletionJournal(tmp_path / "ledger", tmp_path / "key", runner,
        database_id=ocr_database.profile.database_id, storage_generation=ocr_database.profile.storage_generation))
    lifecycle = WorkbenchStorageLifecycle(
        postgres_installation_for(tmp_path, accounts_database),
        AccountStore(accounts_database), UploadStore(tmp_path, upload_database), ocr, runner,
    )
    original_exit = SystemExit(f"original_{failure_phase}_exit")
    original = BaseExceptionGroup("storage_failure", [
        ValueError("ordinary"), BaseExceptionGroup("nested", [original_exit]),
    ])
    closing, release = asyncio.Event(), asyncio.Event()
    closed: list[str] = []
    http_opened = False

    async def start(database: PostgresDatabase) -> None:
        async def close() -> None:
            domain = database.profile.domain
            if failure_phase == "shutdown" and domain == "wb_upload":
                closed.append(domain)
                raise original
            if domain == ("wb_upload" if failure_phase == "startup" else "wb_identity"):
                closing.set()
                await release.wait()
            closed.append(domain)

        monkeypatch.setattr(database, "_pool", SimpleNamespace(close=close))

    async def schema(database: PostgresDatabase, **_parameters: object) -> None:
        assert database._pool is not None

    async def admin(_accounts: AccountStore) -> None:
        if failure_phase == "startup":
            raise original

    monkeypatch.setattr(PostgresDatabase, "astart", start)
    monkeypatch.setattr(PostgresDatabase, "validate_schema", schema)
    monkeypatch.setattr(AccountStore, "require_initialized_admin", admin)

    async def observe() -> BaseException:
        nonlocal http_opened
        try:
            async with build_runtime_lifespan((lifecycle,))(FastAPI()):
                http_opened = True
        except BaseException as error:
            return error
        raise AssertionError("资源生命周期失败不得返回成功")

    async def scenario() -> None:
        task = asyncio.create_task(observe())
        try:
            await asyncio.wait_for(closing.wait(), 1)
            task.cancel("later_lifespan_cancel")
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        finally:
            release.set()
        delivered = await task
        assert http_opened is (failure_phase == "shutdown")
        assert closed == ["wb_ocr", "wb_upload", "wb_identity"]
        assert (accounts_database.pool_statistics() == upload_database.pool_statistics()
                == ocr_database.pool_statistics() == {})
        assert isinstance(delivered, BaseExceptionGroup)
        assert delivered.subgroup(lambda error: error is original_exit) is not None

    asyncio.run(scenario())


def test_serve_always_loads_identity_and_upload_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """所有启动都要解析账号和上传绑定，不允许绕过工作台。"""
    from lyraflock_server import combined_application, runtime_settings, runtime_storage
    from lyraflock_server.native import __main__ as entry

    with pytest.raises(ValueError, match="extra_forbidden"):
        installation_for(tmp_path, workbench_enabled=False)
    installation = installation_for(tmp_path)
    opened: list[str] = []

    def open_database(_installation: object, name: str) -> object:
        opened.append(name)
        from unittest.mock import Mock

        return Mock()

    monkeypatch.setattr(runtime_storage, "runtime_database", open_database)
    monkeypatch.setitem(sys.modules, "uvicorn", SimpleNamespace(run=lambda *_args, **_kwargs: None))
    monkeypatch.setattr(runtime_settings, "load_shared_runtime_settings", lambda _installation: (object(), object()))
    monkeypatch.setattr("app.observability.logger.configure_logging", lambda _level: None)
    monkeypatch.setattr("app.policies.material_readiness.load_default_material_readiness_registry", lambda: object())
    captured: dict[str, object] = {}

    def combined(**kwargs: object) -> object:
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(combined_application, "create_combined_application", combined)
    assert entry._run_action(installation, "serve") == 0
    assert captured["account_store"] is not None and captured["upload_store"] is not None
    assert opened == ["wb_identity", "wb_upload"]


def test_workbench_host_layout_has_one_contract_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """配置、helper 与服务同属指定实例；未知角色无法借全局安装位置回退。"""
    configured = installation_for(tmp_path)
    resources = configured.application_instance_resources
    assert configured.installation_path == resources.config_root / "installation.json"
    assert native_installation.maintenance_helper(configured).is_relative_to(resources.runtime_root)
    helper = resources.host_path(WORKBENCH_OPERATION_HELPER_PATH)
    commands: list[tuple[str, ...]] = []

    class HelperObserved(Exception):
        """截住真实调用边界，测试不能启动宿主 helper。"""

    async def observe_helper(*arguments: str, **_options: object) -> Never:
        commands.append(arguments)
        raise HelperObserved

    monkeypatch.setattr(asyncio, "create_subprocess_exec", observe_helper)
    with pytest.raises(HelperObserved):
        asyncio.run(operation_runtime.invoke_operation_helper(("maintenance",), helper_path=helper))
    assert commands == [(str(HOST_SUDO_EXECUTABLE_PATH), "-n", "--", str(helper), "maintenance")]
    assert resources.service("backend") != resources.service("gateway")
    assert all(
        command.executable.as_posix().startswith(resources.runtime_root.as_posix())
        for command in resources.sudo_commands
    )


@pytest.mark.parametrize(("helper_name", "error_type", "reason"), (
    ("read-preview", MaterialContentReadError, "source_preview_content_unavailable"),
    ("wake-operation", OSError, "management_followup_unavailable"),
    ("prepare-import", KnowledgeManagementError, "upload_handoff_unavailable"),
    ("read-diagnostics", OSError, "diagnostics_source_unavailable"),
))
@pytest.mark.parametrize("invalid_role", [False, True])
def test_host_helpers_require_bound_role_and_recheck_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    helper_name: str, error_type: type[Exception], reason: str, symlink_path: Callable[[Path, Path], None],
    invalid_role: bool,
) -> None:
    """helper 仅接受已绑定角色，每次启动前拒绝被替换为链接的安装路径。"""
    runtime_root = tmp_path / "runtime"
    helper = runtime_root / "libexec" / ("curl" if invalid_role else helper_name)
    helper.parent.mkdir(parents=True)
    helper.touch(mode=0o750)
    invoke: Callable[[], Coroutine[Any, Any, object]]
    if helper_name == "read-preview":
        invoke = partial(preview_io._launch_reader, "space-ref", helper_path=helper)
    elif helper_name == "wake-operation":
        invoke = partial(operation_runtime.invoke_operation_helper, ("maintenance",), helper_path=helper)
    elif helper_name == "prepare-import":
        invoke = partial(LocalImportPreparation(helper_path=helper).prepare, "upload-ref")
    else:
        invoke = partial(
            HostDiagnosticReader(helper_path=helper).read, "overview", RuntimeOverviewV1, RuntimeLogQueryV1(),
        )
    commands: list[tuple[str, ...]] = []

    class HelperObserved(Exception):
        """只观察已通过路径检查的启动参数，不执行宿主命令。"""

    async def observe_helper(*arguments: str, **_options: object) -> Never:
        commands.append(arguments)
        raise HelperObserved

    monkeypatch.setattr(asyncio, "create_subprocess_exec", observe_helper)
    if invalid_role:
        with pytest.raises(ValueError, match="helper_path_invalid"):
            asyncio.run(invoke())
        assert commands == []
        return
    with pytest.raises(HelperObserved):
        asyncio.run(invoke())
    relocated = tmp_path / "relocated-runtime"
    runtime_root.rename(relocated)
    symlink_path(runtime_root, relocated)
    with pytest.raises(error_type, match=reason):
        asyncio.run(invoke())
    assert len(commands) == 1 and str(helper) in commands[0]


def test_knowledge_systemd_target_matches_deployment_contract() -> None:
    """知识服务目标名称符合正式部署合同。"""

    assert KNOWLEDGE_SYSTEMD_TARGET_UNIT_V1 == "lyraflock-workbench-knowledge.target"


def test_host_control_plane_paths_match_layout_contract() -> None:
    """正式系统目录及 helper 位置符合宿主布局合同。"""

    assert SYSTEMD_UNIT_ROOT_PATH == SYSTEMD_CONFIG_ROOT_PATH / "system"
    assert SUDOERS_DROPIN_ROOT_PATH.as_posix() == "/etc/sudoers.d"
    assert TMPFILES_CONFIG_ROOT_PATH.as_posix() == "/etc/tmpfiles.d"
    assert WORKBENCH_CONFIG_ROOT_PATH.as_posix() == "/etc/lyraflock-workbench"
    assert WORKBENCH_LIBEXEC_ROOT_PATH.as_posix() == "/usr/local/libexec/lyraflock-workbench"
    assert KNOWLEDGE_LIBEXEC_ROOT_PATH.as_posix() == "/usr/local/libexec/lyraflock-kb"
    assert CONTAINER_SECRET_ROOT_PATH.as_posix() == "/run/secrets"
    assert WORKBENCH_INSTALLATION_PATH.parent == WORKBENCH_CONFIG_ROOT_PATH
    assert WORKBENCH_DIAGNOSTICS_HELPER_PATH.parent == WORKBENCH_LIBEXEC_ROOT_PATH
    assert WORKBENCH_MAINTENANCE_HELPER_PATH.parent == WORKBENCH_LIBEXEC_ROOT_PATH
    assert WORKBENCH_OPERATION_HELPER_PATH.parent == WORKBENCH_LIBEXEC_ROOT_PATH


def test_knowledge_systemd_units_match_runtime_consumers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """持久单元、维护任务及日志范围与实际管理入口一致。"""

    persistent = tuple(unit for _code, unit in KNOWLEDGE_PERSISTENT_SERVICE_UNITS_V1)
    assert persistent == manage_linux._PERSISTENT
    assert tuple(
        install_linux._persistent_service_unit(code) for code, _unit in KNOWLEDGE_PERSISTENT_SERVICE_UNITS_V1
    ) == (persistent)
    from deploy.workbench_host import operation_entry

    configured = installation_for(tmp_path)
    monkeypatch.setattr(installation, "load_bound_installation", lambda _path: configured)
    operation_ref = "0195b623-2a7e-7001-8000-000000000001"
    started_units: list[str] = []
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(sys, "argv", ["wake-operation", WORKBENCH_EVALUATION_PREPARATION_KIND_V1, operation_ref])
    monkeypatch.setattr(operation_entry, "_start_fixed_unit", started_units.append)
    assert operation_entry.wake_main(installation_file=configured.installation_path) == 0
    assert started_units == [
        f"{configured.application_instance_resources.evaluation_unit_prefix}{operation_ref}.service"
    ]
    from knowledge_base.adapters.execution import linux_launcher as linux_launcher_adapter
    from knowledge_base.domain.governance.control import InternalDueTaskSetV1

    assert (
        KNOWLEDGE_MANAGED_UNIT_PREFIX_V1 + InternalDueTaskSetV1.QDRANT_CONTROL.unit_code + ".service"
    ) == linux_launcher_adapter._MAINTENANCE_UNIT
    assert (
        *WORKBENCH_SERVICE_UNITS_V1,
        KNOWLEDGE_PERSISTENT_SERVICE_PATTERN_V1,
        KNOWLEDGE_MANAGED_SERVICE_PATTERN_V1,
        WORKBENCH_EVALUATION_PREPARATION_UNIT_PREFIX_V1 + "*.service",
    ) == RUNTIME_LOG_UNITS_V1


def test_knowledge_runtime_directories_match_layout_contract() -> None:
    """宿主临时目录与各任务子目录共享相同运行根。"""

    assert KNOWLEDGE_RUNTIME_ROOT_PATH.as_posix() == "/run/lyraflock-kb"
    assert KNOWLEDGE_RUNTIME_DIRECTORY_PATHS_V1 == (
        KNOWLEDGE_KBCTL_REQUEST_ROOT_PATH,
        KNOWLEDGE_KBCTL_CONTEXT_ROOT_PATH,
        KNOWLEDGE_SECRET_TMPFS_ROOT_PATH,
        KNOWLEDGE_TASK_INPUT_ROOT_PATH,
        KNOWLEDGE_TASK_RESULT_ROOT_PATH,
        KNOWLEDGE_QDRANT_TASK_ROOT_PATH,
        KNOWLEDGE_ACCESS_CHANGE_TASK_ROOT_PATH,
        KNOWLEDGE_TASK_BROKER_ROOT_PATH,
        KNOWLEDGE_TASK_BROKER_STATE_ROOT_PATH,
        KNOWLEDGE_CONTENT_TASK_BROKER_ROOT_PATH,
    )
    assert KNOWLEDGE_VERSION_BASELINE_RUNTIME_PATH.parent == KNOWLEDGE_RUNTIME_ROOT_PATH


def test_knowledge_deletion_paths_match_filesystem_layout() -> None:
    """删除目标来自对应的正式资料子目录。"""

    assert KNOWLEDGE_CANONICAL_ROOT_PATH == KNOWLEDGE_DATA_ROOT_PATH / "canonical"
    assert KNOWLEDGE_CAS_ROOT_PATH == KNOWLEDGE_DATA_ROOT_PATH / "cas"
    assert KNOWLEDGE_SNAPSHOT_STAGING_BUILD_ROOT_PATH == KNOWLEDGE_DATA_ROOT_PATH / "snapshot-staging" / "build"


def test_one_shot_worker_protocol_paths_match_runtime_root() -> None:
    """公共一次性任务文件位于统一运行根。"""

    expected_root = Path(KNOWLEDGE_RUNTIME_ROOT_PATH)
    assert expected_root / "input.json" == one_shot_files.ONE_SHOT_INPUT_PATH_V1
    assert expected_root / "producer-context.json" == one_shot_files.ONE_SHOT_PRODUCER_CONTEXT_PATH_V1
    assert (
        expected_root / "authoritative-observation-request.json"
    ) == one_shot_files.ONE_SHOT_OBSERVATION_REQUEST_PATH_V1
