"""应用 PG 部署合同：角色隔离、供给链闭包和生产/候选资源不得互相代替。"""

import asyncio
import hashlib
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Literal, cast
from unittest.mock import Mock

import pytest

import deploy.application_postgres as postgres
import deploy.application_postgres_installation as installation
from agent_contracts.deployment.configuration import (
    DEPLOYMENT_SECRET_BINDINGS,
    deployment_input_specs_by_derived_value_kind,
)
from agent_contracts.deployment.container import APPLICATION_POSTGRES_IMAGE, APPLICATION_POSTGRES_IMAGE_KEY
from agent_contracts.deployment.postgres_roles import application_role_contracts
from agent_contracts.deployment.runtime_layout import LOCAL_CONTROL_PATH, STORAGE_TOMBSTONE_LEDGER_PATH
from agent_contracts.deployment.storage.generation import StorageGenerationCommand
from agent_contracts.deployment.supply_chain import parse_supply_chain_lock_document
from app.composition.workbench.installation import WorkbenchInstallation
from app.filesystem.runtime_volume_locks import validate_runtime_lock_descriptor
from app.infrastructure.postgres import PostgresDatabase
from deploy.application_postgres import (
    ApplicationPostgresBinding,
    application_backup_policy,
    application_postgres_binding_path,
    application_postgres_compose,
)
from deploy.control_plane.state_store import install_storage_expected_binding
from deploy.workbench_host.application_database import require_postgres_installation_binding
from host_filesystem.trusted_posix_path import open_approved_isolated_root_v1, read_trusted_root_regular_v1
from scripts.common.python_layout import repository_python_module_command
from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.operations.runtime import application_postgres as runtime_postgres
from scripts.operations.runtime import application_postgres_install as install
from scripts.operations.runtime.application_postgres import (
    ApplicationPostgresRolePlan,
    application_grant_statements,
    plan_application_roles,
)
from scripts.operations.runtime.application_postgres_assets import (
    materialize_application_postgres_assets,
    render_application_postgres_assets,
    render_replication_hba,
)
from scripts.operations.runtime.application_postgres_capacity import render_capacity_sampling_assets
from scripts.postgres_backup import config as backup_config


def _plan(kind: Literal["production", "workbench"] = "production") -> ApplicationPostgresRolePlan:
    return plan_application_roles(
        deployment_kind=kind,
        instance_id="instance_production",
        database_id="database_production",
        storage_generation="generation_production",
        database_name="application_production",
        host="localhost",
        hostaddr="127.0.0.1",
        port=25432,
        sslmode="disable",
    )


@pytest.mark.requires_root
@pytest.mark.skipif(os.name != "posix" or os.geteuid() != 0, reason="核验真实 root 安装文件的权限与所有权")
@pytest.mark.parametrize("mask", (0o022, 0o077), ids=("022", "077"))
def test_installation_files_keep_consumer_permissions_under_umask(mask: int) -> None:
    """安装文件保留声明权限，严格 umask 下仍可被运维锁和维护入口的真实消费者接受。"""
    with tempfile.TemporaryDirectory(prefix="lyraflock-pg-mode-", dir="/tmp") as directory:
        root = Path(directory)
        os.chown(root, 0, 0)
        root.chmod(0o700)
        lock = root / "operation.lock"
        helper = root / "maintenance"
        registration = root / "registration.json"
        artifacts = {helper: b"#!/bin/sh\nexit 0\n", registration: b"{}\n"}
        previous = os.umask(mask)
        try:
            install._new_private_file(lock, b"", mode=0o640)
            materialize_application_postgres_assets(artifacts, maintenance_helper=helper)
        finally:
            os.umask(previous)
        with lock.open("rb") as stream:
            validate_runtime_lock_descriptor(stream.fileno(), owner_uid=0, owner_gid=0)
        with open_approved_isolated_root_v1(root) as approved:
            for path, mode in ((helper, 0o750), (registration, 0o600)):
                assert read_trusted_root_regular_v1(
                    path, mode=mode, maximum_bytes=16_384, approved_root=approved,
                ) == artifacts[path]


@pytest.mark.parametrize(
    ("entry", "include_devtools", "source_root", "devtools_root"),
    (
        ("module", False, "src", "fixtures/src"),
        ("module", True, "src", "fixtures/src"),
        ("module", False, "core/python", "internal/python"),
        ("module", True, "core/python", "internal/python"),
        ("application_maintenance", False, "core/python", "internal/python"),
        ("evaluation_postgres", False, "core/python", "internal/python"),
        ("capacity", False, "core/python", "internal/python"),
        ("capacity", True, "core/python", "internal/python"),
    ),
)
def test_managed_module_execution_keeps_explicit_import_roots_and_arguments(
    tmp_path: Path, entry: str, include_devtools: bool, source_root: str, devtools_root: str,
) -> None:
    """维护命令与固定助手随声明迁移；隔离子进程保留参数，生产不加载工作台或遗留目录。"""
    root = tmp_path / "source 'quoted'"
    source = root / source_root
    devtools = root / devtools_root
    inherited = tmp_path / "inherited"
    for directory in (source, devtools, inherited):
        directory.mkdir(parents=True)
    # 合成维护根只提供本用例要执行的模块；布局声明仍由仓库的真实 TOML 投影。
    layout = (REPOSITORY_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    layout = layout.replace('"src"', f'"{source_root}"').replace('"src/', f'"{source_root}/')
    layout += (
        '\n[[tool.lyraflock.repository-layout]]\nimport_name = "sample_fixture"\n'
        f'source_path = "{devtools_root}/sample_fixture"\n'
        'lifecycle = "devtools"\ndistribution = "none"\n'
    )
    (root / "pyproject.toml").write_text(layout, encoding="utf-8")
    (devtools / "fixture_only.py").write_text("ORIGIN = 'declared-source'\n", encoding="utf-8")
    (inherited / "inherited_only.py").write_text("", encoding="utf-8")
    (source / "command_probe.py").write_text(
        "import importlib.util,json,sys\n"
        "workbench = importlib.util.find_spec('fixture_only')\n"
        "print(json.dumps({'arguments':sys.argv[1:],"
        "'workbench':importlib.import_module('fixture_only').ORIGIN if workbench else None,"
        "'inherited':importlib.util.find_spec('inherited_only') is not None}))\n", encoding="utf-8",
    )
    if source_root != "src":
        (root / "src").mkdir()
        (root / "src/command_probe.py").write_text(
            "raise RuntimeError('undeclared source selected')\n", encoding="utf-8",
        )
    if devtools_root != "fixtures/src":
        (root / "fixtures/src").mkdir(parents=True)
        (root / "fixtures/src/fixture_only.py").write_text("ORIGIN = 'undeclared-source'\n", encoding="utf-8")
    arguments: tuple[str, ...] = ("--value", "中文 'value' with spaces")
    if entry == "module":
        command = repository_python_module_command(
            Path(sys.executable), root, "command_probe", *arguments, include_devtools=include_devtools,
        )
    elif entry == "capacity":
        arguments = ()
        module = root / "scripts/operations/runtime"
        module.mkdir(parents=True)
        for directory in (root / "scripts", module.parent, module):
            (directory / "__init__.py").write_text("", encoding="utf-8")
        binding = tmp_path / "capacity 'quoted'.json"
        helper = tmp_path / "sample-capacity"
        (module / "application_postgres_capacity.py").write_text(
            "def main(argv):\n"
            f"    assert argv[:2] == ['--binding', {str(binding)!r}]\n"
            "    assert argv[2] == '--expected-digest' and len(argv[3]) == 64\n"
            "    import command_probe\n"
            "    return 0\n", encoding="utf-8",
        )
        wrapper = render_capacity_sampling_assets(
            {"instance_id": "one"}, binding_file=binding, helper_file=helper,
            service_file=tmp_path / "one.service", timer_file=tmp_path / "one.timer",
            python=Path(sys.executable), code_root=root,
            import_roots=(source, devtools, root) if include_devtools else None,
        )[helper]
        words = shlex.split(wrapper.decode().removeprefix("#!/bin/sh\n"))
        assert words[0] == "exec" and words[-1] == "$@"
        command = tuple(words[1:-1])
        rejected = subprocess.run((*command, "unexpected"), check=False, capture_output=True, text=True)
        assert rejected.returncode == 2 and rejected.stdout == ""
    else:
        from scripts.operations.application_maintenance import render_application_maintenance_wrapper
        from scripts.operations.evaluation_postgres import _helper_wrapper

        binding = tmp_path / "binding 'quoted'.json"
        function, keyword = ("main", "binding_file") if entry == "application_maintenance" else (
            "helper_main", "registration_file",
        )
        for directory in (root / "scripts", root / "scripts/operations"):
            directory.mkdir()
            (directory / "__init__.py").write_text("", encoding="utf-8")
        (root / "scripts/operations" / (entry + ".py")).write_text(
            f"def {function}(*, {keyword}):\n"
            f"    assert str({keyword}) == {str(binding)!r}\n"
            "    import command_probe\n"
            "    return 0\n", encoding="utf-8",
        )
        wrapper = (
            render_application_maintenance_wrapper(python=Path(sys.executable), code_root=root, binding=binding)
            if entry == "application_maintenance" else _helper_wrapper(Path(sys.executable), root, binding)
        )
        words = shlex.split(wrapper.decode().splitlines()[1])
        assert words[0] == "exec" and words[-1] == "$@"
        command = (*words[1:-1], *arguments)
    result = subprocess.run(
        command,
        env={"PYTHONPATH": str(inherited)}, check=False, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "arguments": list(arguments), "workbench": "declared-source" if include_devtools else None, "inherited": False,
    }
    assert not tuple(root.rglob("*.pyc"))


def test_production_roles_are_distinct_and_secrets_are_not_represented() -> None:
    plan = _plan()
    assert set(plan.roles) == {
        "app_core",
        "wb_identity", "wb_upload", "wb_ocr", "upload_maintenance", "ocr_maintenance",
        "migration",
        "backup",
        "core_maintenance",
        "core_reader",
        "identity_reader", "upload_reader", "ocr_reader",
    }
    assert len(set(plan.roles.values())) == len(plan.roles)
    for key, role in plan.roles.items():
        statement = next(sql for sql in plan.cluster_statements if sql.startswith(f"CREATE ROLE {role} "))
        assert (" REPLICATION " in statement) is (key == "backup")
    assert plan.profiles["migration"].purpose == "migration"
    assert plan.profiles["core_reader"].purpose == plan.profiles["identity_reader"].purpose == "read_only"
    assert plan.profiles["core_maintenance"].purpose == "maintenance"
    assert all(profile.password not in repr(plan) for profile in plan.profiles.values())
    assert all(
        "NOSUPERUSER" in sql and "NOCREATEDB" in sql for sql in plan.cluster_statements if sql.startswith("CREATE ROLE")
    )


def test_runtime_cannot_complete_physical_erasure_or_write_upload_maintenance() -> None:
    plan = _plan("workbench")
    grants = application_grant_statements("workbench", plan.roles)
    assert f"REVOKE UPDATE,DELETE ON app_core.physical_erasure_obligations FROM {plan.roles['app_core']}" in grants
    assert (
        "REVOKE INSERT,UPDATE,DELETE ON wb_upload.upload_cleanup,wb_upload.upload_maintenance "
        f"FROM {plan.roles['wb_upload']}"
    ) in grants
    for key in ("core_reader", "identity_reader", "upload_reader", "ocr_reader"):
        matching = [statement for statement in grants if statement.endswith("TO " + plan.roles[key])]
        assert matching and all(
            "INSERT" not in statement and "UPDATE" not in statement and "MAINTAIN" not in statement
            for statement in matching
        )


def test_physical_backup_requires_an_explicit_private_replication_source() -> None:
    """复制连接独立于普通 SQL HBA，只有登记的备份角色和私网段可通过 SCRAM 连接。"""
    text = render_replication_hba("app_backup", ["172.25.0.0/24", "127.0.0.1/32"]).decode()
    assert "host replication app_backup 172.25.0.0/24 scram-sha-256" in text
    assert "host replication app_backup 127.0.0.1/32 scram-sha-256" in text
    assert "host replication all" not in text
    for invalid in (None, [], ["0.0.0.0/0"], ["8.8.8.8/32"], ["172.25.0.1/24"], ["::1/128"]):
        with pytest.raises(ValueError):
            render_replication_hba("app_backup", invalid)


def test_unknown_or_reused_role_is_rejected_before_sql() -> None:
    plan = _plan()
    for roles in (
        {**plan.roles, "admin": "postgres"},
        {**plan.roles, "core_reader": plan.roles["app_core"]},
        {**plan.roles, "app_core": "runtime;DROP ROLE postgres"},
    ):
        with pytest.raises(ValueError):
            application_grant_statements("production", roles)


def test_schema_mounts_do_not_reintroduce_database_files() -> None:
    derived = deployment_input_specs_by_derived_value_kind()
    assert "storage_instance" not in derived
    assert derived["application_state"].name == "AI_APPLICATION_STATE_HOST_DIR"
    profiles = [binding for binding in DEPLOYMENT_SECRET_BINDINGS if binding.content_kind == "postgres_profile"]
    assert {binding.settings_field_name for binding in profiles} == {
        "conversation_postgres_secret_file",
        "wb_identity_postgres_secret_file", "wb_ocr_postgres_secret_file", "wb_upload_postgres_secret_file",
    }
    assert application_postgres_binding_path(Path("/app")) == Path("/app/.local_control/application-postgres.json")


def test_first_install_uses_production_identity_separate_from_candidate() -> None:
    candidate = {"generation_ref": "generation_candidate", "instance_ref": "instance_candidate"}
    production = {"generation_ref": "generation_production", "instance_ref": "instance_production"}
    assert install_storage_expected_binding({"candidate": candidate, "production_storage": production}) == (
        "generation_production",
        "instance_production",
    )
    with pytest.raises(RuntimeError):
        install_storage_expected_binding({"candidate": candidate})


def test_postgres_runtime_image_is_in_the_offline_supply_component_closure() -> None:
    root = Path(__file__).resolve().parents[3]
    document = json.loads((root / "release/supply-chain.lock.json").read_text(encoding="utf-8"))
    lock = parse_supply_chain_lock_document(document)
    assert lock.container_images[APPLICATION_POSTGRES_IMAGE_KEY] == APPLICATION_POSTGRES_IMAGE
    document["container_images"].pop(APPLICATION_POSTGRES_IMAGE_KEY)
    with pytest.raises(ValueError):
        parse_supply_chain_lock_document(document)


def _binding(tmp_path: Path) -> ApplicationPostgresBinding:
    """构造独立实例资源用于渲染测试。"""
    pgdata = tmp_path / "pgdata"
    pgdata.mkdir()
    metadata = pgdata.stat()
    return ApplicationPostgresBinding(
        path=tmp_path / "application.json",
        digest="a" * 64,
        instance_id="instance-one",
        database_id="database-one",
        storage_generation="generation-one",
        python_executable=tmp_path / "python",
        code_root=tmp_path / "code",
        generation_binding=tmp_path / "generation.json",
        backup_binding=tmp_path / "backup.json",
        profiles={},
        pgdata=pgdata,
        pgdata_device=metadata.st_dev,
        pgdata_inode=metadata.st_ino,
        state_root=tmp_path / "state",
        postgres_image=APPLICATION_POSTGRES_IMAGE,
        postgres_port=25432,
        postgres_bind_address="127.0.0.1",
        container_name="instance-one-postgres",
        cluster_password_file=tmp_path / "cluster-password",
        application_maintenance_binding=tmp_path / "maintenance.json",
        application_maintenance_helper=tmp_path / "helper",
        application_maintenance_binding_sha256="b" * 64,
        application_maintenance_helper_sha256="c" * 64,
    )


def test_backup_capacity_uses_bound_read_only_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """参数解析不读绑定；容量查询使用登记只读角色，查询后关闭；身份错配不得打开连接池。"""
    with monkeypatch.context() as input_patch:
        operation = Mock(side_effect=AssertionError("参数解析不得读取绑定或连接数据库"))
        input_patch.setattr(runtime_postgres, "inspect_backup_capacity", operation)
        input_patch.setattr(
            sys, "argv", ["application-postgres", "--binding", "/fixture/private.json", "PRIVATE_SENTINEL"],
        )
        with pytest.raises(SystemExit) as stopped:
            runtime_postgres.main()
        assert stopped.value.code == 2
        operation.assert_not_called()
        output = capsys.readouterr()
        assert output.out == "" and output.err and "PRIVATE_SENTINEL" not in output.err

    binding = replace(_binding(tmp_path), profiles={"core_reader": tmp_path / "reader.json"})
    profile = replace(_plan().profiles["core_reader"], instance_id=binding.instance_id,
                      database_id=binding.database_id, storage_generation=binding.storage_generation)
    backup = SimpleNamespace(instance_id=binding.instance_id, maximum_plaintext_bytes=100,
                             workspace_root=tmp_path, destination=SimpleNamespace(root=tmp_path),
                             restore=SimpleNamespace(root=tmp_path))
    monkeypatch.setattr(postgres, "load_application_postgres_binding", lambda _path: binding)
    monkeypatch.setattr(backup_config, "load_binding", lambda _path: backup)
    monkeypatch.setattr(runtime_postgres, "load_postgres_profile", lambda _path: profile)
    monkeypatch.setattr(shutil, "disk_usage", lambda _path: SimpleNamespace(free=1000))
    events: list[str] = []

    async def start(database: PostgresDatabase) -> None:
        assert database.profile is profile
        monkeypatch.setattr(database, "_pool", SimpleNamespace(close=close))
        events.append("start")

    async def close() -> None:
        events.append("close")

    async def read_size(query: str) -> dict[str, int]:
        assert query == "SELECT pg_database_size(current_database()) AS size"
        events.append("read")
        return {"size": 5}

    @asynccontextmanager
    async def transaction(_database: PostgresDatabase, *, read_only: bool) -> AsyncIterator[SimpleNamespace]:
        assert read_only
        yield SimpleNamespace(fetch_one=read_size)

    monkeypatch.setattr(PostgresDatabase, "astart", start)
    monkeypatch.setattr(PostgresDatabase, "transaction", transaction)
    monkeypatch.setattr(sys, "argv", ["application-postgres", "--binding", str(binding.path), "inspect-capacity"])
    assert runtime_postgres.main() == 0
    output = capsys.readouterr()
    assert output.err == ""
    result = json.loads(output.out)
    assert result["database_bytes"] == 5 and result["sufficient"] is True
    assert events == ["start", "read", "close"]
    profile = replace(profile, storage_generation="another_generation")
    with pytest.raises(ValueError, match="postgres_backup_reader_identity_mismatch"):
        asyncio.run(runtime_postgres.inspect_backup_capacity(binding.path))
    assert events == ["start", "read", "close"]


def test_postgres_compose_fixes_instance_limits_and_does_not_mount_runtime_roles(tmp_path: Path) -> None:
    """验证实例固定 2 CPU/4 GiB；PGDATA、私网绑定和管理员密码均来自显式登记。"""
    binding = _binding(tmp_path)
    document = application_postgres_compose(binding, project_name="instance-one-postgres")
    services = document["services"]
    assert isinstance(services, dict)
    postgres = services["application-postgres"]
    assert isinstance(postgres, dict)
    assert (postgres["cpus"], postgres["mem_limit"]) == (2, "4g")
    assert postgres["ports"][0]["host_ip"] == "127.0.0.1"
    assert postgres["volumes"][0]["source"] == str(binding.pgdata)
    assert postgres["secrets"] == ["postgres_cluster_password"]
    assert "wal_recycle=off" in postgres["command"]
    assert "--data-checksums" in postgres["environment"]["POSTGRES_INITDB_ARGS"]


def test_capacity_timer_binds_instance_configuration_and_rejects_shared_names(tmp_path: Path) -> None:
    """配置摘要嵌入不可变 wrapper，采样只能访问指定实例且频率小于运行时过期边界。"""

    arguments = {
        "binding_file": tmp_path / "capacity.json",
        "helper_file": tmp_path / "capacity-helper",
        "service_file": tmp_path / "instance-one-capacity.service",
        "timer_file": tmp_path / "instance-one-capacity.timer",
        "python": tmp_path / "python",
        "code_root": REPOSITORY_ROOT,
    }
    config = {"instance_id": "instance-one", "pgdata": str(tmp_path / "pgdata")}
    artifacts = render_capacity_sampling_assets(
        config,
        binding_file=arguments["binding_file"],
        helper_file=arguments["helper_file"],
        service_file=arguments["service_file"],
        timer_file=arguments["timer_file"],
        python=arguments["python"],
        code_root=arguments["code_root"],
    )
    helper = artifacts[arguments["helper_file"]].decode()
    assert hashlib.sha256(artifacts[arguments["binding_file"]]).hexdigest() in helper
    assert "len(sys.argv) != 1" in helper
    assert "OnUnitActiveSec=30s" in artifacts[arguments["timer_file"]].decode()
    assert "User=root" in artifacts[arguments["service_file"]].decode()
    with pytest.raises(ValueError, match="identity"):
        render_capacity_sampling_assets(
            config,
            binding_file=arguments["binding_file"],
            helper_file=arguments["helper_file"],
            service_file=tmp_path / "global.service",
            timer_file=arguments["timer_file"],
            python=arguments["python"],
            code_root=arguments["code_root"],
        )


def test_initialization_consumer_requires_frozen_new_instance_and_verifies_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """首次安装必须先执行显式冻结请求，再读回完整绑定；缺身份不能借用默认实例。"""
    from deploy.control_plane import storage

    events: list[str] = []

    def command(root: Path, *, expected_instance: str, expected_generation: str) -> tuple[str, ...]:
        assert (root, expected_instance, expected_generation) == (tmp_path, "instance-new", "generation-new")
        events.append("command")
        return (sys.executable, "fixed-install-module")

    def run(arguments: tuple[str, ...], **_kwargs: object) -> None:
        assert arguments == (sys.executable, "fixed-install-module")
        events.append("initialized")

    def load(_path: Path) -> SimpleNamespace:
        events.append("verify")
        return SimpleNamespace(instance_id="instance-new", storage_generation="generation-new")

    monkeypatch.setattr(storage, "managed_initialization_command", command)
    monkeypatch.setattr(storage, "load_application_postgres_binding", load)
    runner = SimpleNamespace(run=run)
    with pytest.raises(ValueError, match="binding_missing"):
        storage._ensure_application_postgres_initialized(tmp_path, runner)
    assert not events
    storage._ensure_application_postgres_initialized(
        tmp_path,
        runner,
        expected_instance="instance-new",
        expected_generation="generation-new",
    )
    assert events == ["command", "initialized", "verify"]


def test_capacity_activation_uses_registered_systemd_primitives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """资产摘要校验后由 systemd 首采，不能把 helper 当作未登记外部命令。"""

    from deploy import application_postgres as application
    from deploy.bounded_subprocess import BoundedProcessExecutable

    binding = _binding(tmp_path)
    paths = {
        "binding_file": tmp_path / "capacity.json",
        "helper_file": tmp_path / "sample-capacity",
        "service_file": Path("/etc/systemd/system/lyraflock-instance-one-capacity.service"),
        "timer_file": Path("/etc/systemd/system/lyraflock-instance-one-capacity.timer"),
    }
    raw = b"registered-asset"
    assets = {key: {"path": str(path), "sha256": hashlib.sha256(raw).hexdigest()}
              for key, path in paths.items()}
    monkeypatch.setattr(application, "_private_document", lambda path: (
        {"resources_manifest": str(tmp_path / "resources.json")} if path == binding.path
        else {"capacity_sampling": assets}, "a" * 64,
    ))
    monkeypatch.setattr(application, "_absolute_path", Path)
    monkeypatch.setattr(application, "validate_root_exclusive_directory_chain", lambda *_args: None)
    monkeypatch.setattr(application, "read_stable_bytes", lambda *_args, **_kwargs: raw)
    original_stat = Path.stat
    monkeypatch.setattr(Path, "stat", lambda path, **kwargs: (
        SimpleNamespace(st_uid=0, st_mode=0o600) if path in paths.values() else original_stat(path, **kwargs)
    ))
    commands = application.managed_capacity_start_commands(binding)
    assert all(BoundedProcessExecutable(command[0]) is BoundedProcessExecutable.SYSTEMCTL for command in commands)
    assert commands == (
        ("systemctl", "daemon-reload"),
        ("systemctl", "start", paths["service_file"].name),
        ("systemctl", "enable", "--now", paths["timer_file"].name),
    )
    assets["helper_file"]["sha256"] = "b" * 64
    with pytest.raises(ValueError, match="asset_drift"):
        application.managed_capacity_start_commands(binding)


def test_storage_promotion_keeps_systemd_control_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """首采的 systemd 命令不接收 Python 环境，generation 仍使用专用隔离环境。"""
    from agent_contracts.deployment.storage.generation import StorageGenerationCommand
    from deploy.control_plane import storage

    binding = _binding(tmp_path)
    monkeypatch.setattr(storage, "load_application_postgres_binding", lambda _path: binding)
    monkeypatch.setattr(storage, "managed_capacity_start_commands", lambda _binding: (
        ("systemctl", "daemon-reload"), ("systemctl", "start", "lyraflock-instance-one-capacity.service"),
    ))
    registered_python = tmp_path / "registered-python"
    monkeypatch.setattr(storage, "managed_generation_command", lambda *_args: (str(registered_python), "-I"))
    monkeypatch.setattr(storage, "parse_storage_generation_json_document", lambda _raw: {})
    monkeypatch.setattr(storage, "validate_storage_generation_command_document", lambda _cmd, value: value)
    calls = []

    def run(arguments: Sequence[str], *, env: Mapping[str, str] | None = None) -> SimpleNamespace:
        assert (env is None) is (arguments[0] == "systemctl")
        calls.append(arguments)
        return SimpleNamespace(stdout="{}")

    generation_name = deployment_input_specs_by_derived_value_kind()["storage_generation"].name
    storage._run_storage_command(
        instance=tmp_path, environment={generation_name: binding.storage_generation},
        runner=SimpleNamespace(run=run), command=StorageGenerationCommand.PROMOTE,
    )
    assert len(calls) == 3
    assert calls[-1] == (str(registered_python), "-I")


@pytest.mark.parametrize(("enabled", "collision"), (
    (False, None), (True, None), (False, "generation"), (True, "backup"),
    (False, "maintenance"), (False, "resources"),
))
def test_postgres_assets_keep_unique_paths_and_explicit_optional_backup(
    tmp_path: Path, enabled: bool, collision: str | None,
) -> None:
    """材料路径不得复用；关闭备份不生成目的、复制 HBA 或绑定，启用时要求完整登记。"""
    from agent_contracts.deployment.runtime_layout import LOCAL_STATE_PATH

    binding = _binding(tmp_path)
    plan = _plan()
    binding = replace(
        binding, path=application_postgres_binding_path(tmp_path), state_root=tmp_path / LOCAL_STATE_PATH,
        upload_root=tmp_path / LOCAL_STATE_PATH / "uploads", code_root=REPOSITORY_ROOT,
        backup_binding=binding.backup_binding if enabled else None,
        profiles={name: tmp_path / (name + ".json") for name in plan.roles},
    )
    resources_path = tmp_path / "resources.json"
    backup = {
        "instance_id": binding.instance_id, "resources_manifest": str(resources_path),
        "backup_profile_file": str(binding.profiles["backup"]),
        "writers": {"containers": [], "systemd_units": []},
    } if enabled else None
    governance = {
        "deletion_ledger": tmp_path / STORAGE_TOMBSTONE_LEDGER_PATH,
        "revocation_ledger": tmp_path / "revocations", "key_file": tmp_path / "key",
    }
    render = partial(
        render_application_postgres_assets,
        instance_root=tmp_path, resources_manifest=resources_path,
        resources={
            "instance_id": binding.instance_id, "replication_client_cidrs": ["127.0.0.1/32"] if enabled else None,
        },
        roles=plan.roles, operation_lock=tmp_path / "operation.lock", operation_lock_gid=10001,
        governance=governance,
        backup_document=backup,
        maintenance_document={
            "application_instance_id": binding.instance_id, "database_id": binding.database_id,
            "storage_generation": binding.storage_generation, "state_root": str(binding.state_root),
            "core_maintenance_profile": str(binding.profiles["core_maintenance"]),
            "governance_key_file": str(governance["key_file"]),
        },
        postgres_project_name="instance-one-postgres",
    )
    if collision is not None:
        if collision == "generation":
            binding = replace(binding, generation_binding=binding.path)
        elif collision == "backup":
            binding = replace(binding, backup_binding=binding.generation_binding)
        elif collision == "maintenance":
            binding = replace(binding, application_maintenance_helper=binding.application_maintenance_binding)
        with pytest.raises(ValueError, match="asset_path_reused"):
            render(binding, resources_manifest=binding.path if collision == "resources" else resources_path)
        return
    artifacts = render(binding)
    application = json.loads(artifacts[binding.path])
    resources = json.loads(artifacts[resources_path])
    hba = artifacts[Path(resources["postgres_hba"]["path"])].decode()
    assert ("host replication " in hba) is enabled
    assert application["backup_binding"] == (str(binding.backup_binding) if enabled else None)
    assert (resources["backup_binding"] is not None) is enabled
    assert (tmp_path / "backup.json" in artifacts) is enabled
    assert binding.generation_binding in artifacts
    assert binding.application_maintenance_helper in artifacts
    assert application_backup_policy(binding, generation=binding.storage_generation) == {
        "status": "enabled" if enabled else "disabled", "application_binding_digest": binding.digest,
    }
    with pytest.raises(ValueError, match="generation_mismatch"):
        application_backup_policy(binding, generation="another-generation")
    with pytest.raises(ValueError, match="asset_binding_invalid"):
        render(binding, governance={**governance, "deletion_ledger": tmp_path / "other"})
    with pytest.raises(ValueError, match="backup_asset_mismatch"):
        render(binding, backup_document=None if enabled else {})
    with pytest.raises(ValueError, match="maintenance_asset_mismatch"):
        render(binding, governance={**governance, "key_file": tmp_path / "another-key"})


def test_capacity_binding_cannot_share_its_helper_path(tmp_path: Path) -> None:
    """固定助手与其私密配置必须分别输出，不能由后写的 shell 字节覆盖配置。"""
    shared = tmp_path / "capacity"
    with pytest.raises(ValueError, match="asset_path_reused"):
        render_capacity_sampling_assets(
            {"instance_id": "one"}, binding_file=shared, helper_file=shared,
            service_file=tmp_path / "one.service", timer_file=tmp_path / "one.timer",
            python=Path(sys.executable), code_root=REPOSITORY_ROOT,
        )


def test_disabled_backup_command_never_reads_a_default_binding() -> None:
    """关闭备份后显式备份操作也失败，不能发现默认路径或返回虚假成功。"""
    from deploy.postgres_backup import managed_backup_command

    with pytest.raises(ValueError, match="postgres_backup_disabled"):
        managed_backup_command(None, "create")
    assert b"replication" not in render_replication_hba(None, None)
    with pytest.raises(ValueError, match="disabled_clients_present"):
        render_replication_hba(None, ["127.0.0.1/32"])


@pytest.mark.integration
@pytest.mark.anyio
async def test_workbench_grants_apply_to_native_schema_and_keep_maintenance_private(
    postgres_test_databases: dict[str, PostgresDatabase],
) -> None:
    """真实空库结构执行安装授权，防止不存在的表令首次安装停在未发布状态。"""
    from app.infrastructure.postgres.connection import open_installation_transaction
    from scripts.operations.runtime.application_postgres import grant_application_roles

    class RollbackProbe(Exception):
        """回滚本次临时角色和授权，不遗留集群级测试对象。"""

    admin = postgres_test_databases["admin"].profile
    roles = {key: postgres_test_databases["admin" if key == "migration" else key].profile.user
             for key in _plan("workbench").roles}
    with pytest.raises(RollbackProbe):
        async with open_installation_transaction(admin) as connection:
            await grant_application_roles(connection, deployment_kind="workbench", roles=roles)
            checks = (
                ("wb_upload", "wb_upload.upload_cleanup", "SELECT", True),
                ("wb_upload", "wb_upload.upload_cleanup", "INSERT", False),
                ("app_core", "app_core.physical_erasure_obligations", "UPDATE", False),
                ("identity_reader", "wb_identity.account", "SELECT", True),
                ("identity_reader", "wb_identity.account", "INSERT", False),
                ("upload_maintenance", "wb_upload.upload_cleanup", "MAINTAIN", True),
                ("core_maintenance", "app_ops.governance_receipts", "SELECT,INSERT,UPDATE", True),
                ("core_maintenance", "app_ops.governance_receipts", "DELETE", False),
                ("upload_maintenance", "app_ops.governance_receipts", "SELECT,INSERT,UPDATE", False),
                ("app_core", "app_ops.governance_receipts", "SELECT,INSERT,UPDATE", False),
                ("core_reader", "app_ops.governance_receipts", "SELECT,INSERT,UPDATE", False),
                ("backup", "app_ops.governance_receipts", "INSERT,UPDATE", False),
            )
            for key, table, privilege, expected in checks:
                row = await connection.fetch_one(
                    "SELECT has_table_privilege(%s,%s,%s) AS allowed", (roles[key], table, privilege),
                )
                assert row is not None and row["allowed"] is expected
            for key, column, expected in (
                ("core_maintenance", "state", True),
                ("core_maintenance", "instance_id", False),
                ("upload_maintenance", "state", False),
                ("app_core", "state", False),
            ):
                assert await connection.fetch_one(
                    "SELECT has_column_privilege(%s,'app_ops.database_identity',%s,'UPDATE') AS allowed",
                    (roles[key], column),
                ) == {"allowed": expected}
            raise RollbackProbe()


@pytest.mark.integration
@pytest.mark.anyio
async def test_workbench_pending_collaboration_blocks_maintenance(postgres_core_database: PostgresDatabase) -> None:
    """协作组已受理但未派发时没有任务行。停机检查要等到该组不再自动调度。"""
    from scripts.operations.workbench_compose.database import _pending_work

    async with postgres_core_database as db:
        async with db.transaction() as tx:
            await tx.execute(
                "INSERT INTO app_core.conversations (authorization_space_ref,conversation_id,context_snapshot_ref,"
                "context_snapshot_hash,audit_ref,created_at,updated_at,next_sequence) "
                "VALUES ('space','conversation','snapshot','digest','audit',1,1,0)"
            )
            await tx.execute(
                "INSERT INTO app_core.workspace_collaborations (group_ref,authorization_space_ref,principal_id,"
                "conversation_id,operation_id,request_digest,revision,record_json,next_tick,created_at) "
                "VALUES ('group','space','member','conversation','operation','digest',1,'{}',1,1)"
            )
        async with db.transaction(read_only=True) as tx:
            assert await tx.fetch_one("SELECT 1 FROM app_core.agent_tasks LIMIT 1") is None
            assert await _pending_work(tx)
        async with db.transaction() as tx:
            await tx.execute("UPDATE app_core.workspace_collaborations SET next_tick=NULL WHERE group_ref='group'")
        async with db.transaction(read_only=True) as tx:
            assert not await _pending_work(tx)


def test_workbench_assets_preserve_roles_and_leave_maintenance_with_workbench(tmp_path: Path) -> None:
    """工作台按职责合同生成角色绑定和代次入口，不生成生产维护代理或运行控制材料。"""
    config = tmp_path / "config"
    config.mkdir()
    source = _binding(tmp_path)
    plan = _plan("workbench")
    binding = replace(source, deployment_kind="workbench", runtime_uid=10411, runtime_gid=10411,
        path=application_postgres_binding_path(config), state_root=tmp_path / "data",
        upload_root=tmp_path / "data/uploads", backup_binding=None,
        application_maintenance_binding=None, application_maintenance_helper=None,
        application_maintenance_binding_sha256=None, application_maintenance_helper_sha256=None,
        profiles={name: config / "postgres" / (name + ".json") for name in plan.roles})
    resources_path = config / "resources.json"
    artifacts = render_application_postgres_assets(binding, instance_root=config,
        resources_manifest=resources_path, resources={"instance_id": binding.instance_id}, roles=plan.roles,
        operation_lock=config / "operation.lock", operation_lock_gid=10411,
        governance={"deletion_ledger": binding.state_root / STORAGE_TOMBSTONE_LEDGER_PATH,
                    "revocation_ledger": config / "revocations", "key_file": config / "key"},
        backup_document=None, maintenance_document=None, postgres_project_name="instance-one-postgres")
    document = json.loads(artifacts[binding.path])
    generation = json.loads(artifacts[binding.generation_binding])
    assert document["format"] == "lyraflockApplicationPostgres/v2"
    assert document["deployment_kind"] == generation["deployment_kind"] == "workbench"
    assert set(document["profiles"]) == set(application_role_contracts("workbench"))
    assert generation["upload_root"] == str(binding.upload_root)
    assert generation["control_root"].startswith(str(config / LOCAL_CONTROL_PATH))
    assert all(document[key] is None for key in (
        "application_maintenance_binding", "application_maintenance_helper",
        "application_maintenance_binding_sha256", "application_maintenance_helper_sha256"))
    assert source.application_maintenance_helper not in artifacts
    # 首装输入与生成绑定共享字段，工作台不能夹入生产维护路径或越出配置根的秘密。
    request = asdict(binding)
    for name in ("path", "digest", "application_maintenance_binding_sha256",
                 "application_maintenance_helper_sha256"):
        request.pop(name)
    request = json.loads(json.dumps(request, default=str))
    assert installation.planned_application_postgres_binding(request, config).runtime_uid == 10411
    with pytest.raises(ValueError, match="workbench_binding_invalid"):
        installation.planned_application_postgres_binding(
            {**request, "application_maintenance_helper": str(config / "helper")}, config)
    with pytest.raises(ValueError, match="production_binding_invalid"):
        installation.planned_application_postgres_binding({**request, "deployment_kind": "production"}, config)
    with pytest.raises(ValueError, match="workbench_binding_invalid"):
        installation.planned_application_postgres_binding(
            {**request, "profiles": {**request["profiles"], "backup": str(tmp_path / "outside")}}, config)


def test_workbench_upgrade_does_not_require_historical_installation_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """升级沿用数据库身份；历史源码缺失不阻止资源校验，但不能执行其代次命令。"""
    config = tmp_path / "config"
    config.mkdir()
    original = _binding(tmp_path)
    plan = _plan("workbench")
    binding = replace(original, deployment_kind="workbench", runtime_uid=10411, runtime_gid=10411,
        path=application_postgres_binding_path(config), state_root=tmp_path / "data",
        upload_root=tmp_path / "data/uploads", backup_binding=None,
        application_maintenance_binding=None, application_maintenance_helper=None,
        application_maintenance_binding_sha256=None, application_maintenance_helper_sha256=None,
        profiles={name: config / "postgres" / (name + ".json") for name in plan.roles})
    resources_path = config / "resources.json"
    artifacts = render_application_postgres_assets(binding, instance_root=config,
        resources_manifest=resources_path, resources={"instance_id": binding.instance_id}, roles=plan.roles,
        operation_lock=config / "operation.lock", operation_lock_gid=10411,
        governance={"deletion_ledger": binding.state_root / STORAGE_TOMBSTONE_LEDGER_PATH,
                    "revocation_ledger": config / "revocations", "key_file": config / "key"},
        backup_document=None, maintenance_document=None, postgres_project_name="instance-one-postgres")
    hba = binding.path.parent / "application-postgres-hba.conf"
    def private(path: Path) -> tuple[dict[str, object], str]:
        raw = artifacts[path]
        return json.loads(raw), hashlib.sha256(raw).hexdigest()

    original_lstat = Path.lstat
    def metadata(path: Path) -> object:
        if path == hba:
            return SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_nlink=1, st_uid=0)
        return original_lstat(path)

    monkeypatch.setattr(postgres, "_private_document", private)
    monkeypatch.setattr(postgres, "_validate_profile_files", lambda *_args: None)
    monkeypatch.setattr(postgres, "validate_root_exclusive_directory_chain", lambda *_args: None)
    monkeypatch.setattr(postgres, "read_stable_bytes", lambda path, **_kwargs: artifacts[path])
    monkeypatch.setattr(Path, "lstat", metadata)
    with pytest.raises(FileNotFoundError):
        postgres.load_application_postgres_binding(binding.path, expected_deployment_kind="workbench")
    loaded = postgres.load_application_postgres_binding(
        binding.path, expected_deployment_kind="workbench", require_host_execution=False)
    resources = SimpleNamespace(config_root=config, instance_id="workbench-service", backend_uid=10411,
        backend_gid=10411, postgres_data_root=binding.pgdata, postgres_data_device=binding.pgdata_device,
        postgres_data_inode=binding.pgdata_inode, data_root=binding.state_root)
    from app.composition.workbench.application_resources import WorkbenchPostgresSecrets

    secrets = WorkbenchPostgresSecrets(database_id=binding.database_id,
        **{name: binding.profiles[name] for name in WorkbenchPostgresSecrets.model_fields if name != "database_id"})
    # 故障注入替身：只提供安装绑定读取的字段，隔离真实工作台安装与宿主写入。
    current = cast(WorkbenchInstallation, SimpleNamespace(application_instance_resources=resources,
        application_postgres_secrets=secrets, storage_instance_id=binding.instance_id,
        storage_generation=binding.storage_generation,
        repository_root=tmp_path / "new-source"))
    require_postgres_installation_binding(current)
    with pytest.raises(FileNotFoundError):
        postgres.managed_generation_command(loaded, StorageGenerationCommand.PROMOTE)
    current.application_postgres_secrets = secrets.model_copy(update={"database_id": "different-database"})
    with pytest.raises(ValueError, match="workbench_postgres_installation_binding_mismatch"):
        require_postgres_installation_binding(current)
    with pytest.raises(ValueError, match="postgres_application_host_validation_invalid"):
        postgres.load_application_postgres_binding(binding.path, require_host_execution=False)


@pytest.mark.parametrize("kind", ("production", "workbench"))
def test_install_request_requires_versioned_kind_protection_and_lifecycle_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    """请求不能省略部署类型或保护摘要；两种入口只接受自己拥有的生命周期资产。"""
    path = installation.installation_configuration_path(tmp_path)
    value = {"format": "lyraflockApplicationPostgresInstall/v2", "instance_root": str(tmp_path),
        "application": {"deployment_kind": kind}, "resources_manifest": str(tmp_path / "resources"),
        "resources": {}, "connection": {}, "governance": {}, "backup": None,
        "maintenance": {} if kind == "production" else None, "capacity": {} if kind == "production" else None,
        "operation_lock": str(tmp_path / "lock"), "operation_lock_gid": 10411,
        "postgres_project_name": "synthetic-postgres", "docker_executable": str(tmp_path / "docker"),
        "protected_instances_file": str(tmp_path / "protected.json"),
        "protected_instances_sha256": hashlib.sha256(b"synthetic").hexdigest()}
    monkeypatch.setattr(installation, "_private_document", lambda _path: (value, "a" * 64))
    assert installation.load_installation_configuration(path)[0] is value
    value["format"] = "lyraflockApplicationPostgresInstall/v1"
    with pytest.raises(ValueError, match="configuration_invalid"):
        installation.load_installation_configuration(path)
    value["format"] = "lyraflockApplicationPostgresInstall/v2"
    value["maintenance"] = None if kind == "production" else {}
    with pytest.raises(ValueError, match="lifecycle_owner_invalid"):
        installation.load_installation_configuration(path)
    value["maintenance"] = {} if kind == "production" else None
    value["protected_instances_sha256"] = "not-a-digest"
    with pytest.raises(ValueError, match="protection_digest_invalid"):
        installation.load_installation_configuration(path)


@pytest.mark.requires_root
@pytest.mark.skipif(sys.platform != "linux" or os.geteuid() != 0, reason="核验首装真实 root 文件及可信父链")
@pytest.mark.parametrize("defect", (None, "existing_lock", "lock_path", "ledger_path", "capacity", "parent", "source"))
def test_install_preflight_rejects_conflicts_before_commands_or_writes(
    monkeypatch: pytest.MonkeyPatch, defect: str | None,
) -> None:
    """坏锁、路径复用和不可信父链在查询 Docker 或创建任何安装文件前拒绝。"""
    from agent_contracts.deployment.runtime_layout import LOCAL_STATE_PATH

    with tempfile.TemporaryDirectory(prefix="lyraflock-pg-preflight-", dir="/run") as directory:
        root = Path(directory)
        os.chown(root, 0, 0)
        root.chmod(0o700)
        source = _binding(root)
        profiles = {name: root / "profiles" / (name + ".json") for name in _plan().roles}
        for secret in DEPLOYMENT_SECRET_BINDINGS:
            if secret.postgres_profile_role is not None:
                profiles[secret.postgres_profile_role] = secret.host_path(instance_root=root)
        binding = replace(source, path=application_postgres_binding_path(root), code_root=REPOSITORY_ROOT,
            state_root=root / LOCAL_STATE_PATH, upload_root=root / LOCAL_STATE_PATH / "uploads",
            backup_binding=None, profiles=profiles)
        governance = {"key_file": root / "governance.key", "revocation_ledger": root / "revocations",
                      "deletion_ledger": root / STORAGE_TOMBSTONE_LEDGER_PATH}
        parents = {binding.path.parent, governance["deletion_ledger"].parent,
                   *(path.parent for path in profiles.values())}
        for parent in sorted(parents, key=lambda path: len(path.parts)):
            parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        docker = root / "docker"
        docker.write_bytes(b"external command boundary\n")
        docker.chmod(0o700)
        protection = root / "protected.json"
        protection_raw = b'{"schema":"lyraflockProtectedInstances/v1","instances":[]}'
        protection.write_bytes(protection_raw)
        os.chown(protection, 0, 0)
        protection.chmod(0o644)
        capacity = {"binding_file": root / "capacity.json", "helper_file": root / "sample-capacity",
                    "service_file": root / "instance-one.service", "timer_file": root / "instance-one.timer"}
        lock = root / "operation.lock"
        if defect == "existing_lock":
            # 真实 root:root 文件与声明的正 GID 不符；不依赖宿主预置或映射其他组。
            lock.write_bytes(b"not an operation lock")
            os.chown(lock, 0, 0)
            lock.chmod(0o600)
        elif defect == "lock_path":
            lock = governance["key_file"]
        elif defect == "ledger_path":
            governance["revocation_ledger"] = governance["key_file"]
        elif defect == "capacity":
            capacity["helper_file"] = binding.generation_binding
        elif defect == "parent":
            lock = root / "unprotected" / "operation.lock"
            lock.parent.mkdir()
            lock.parent.chmod(0o777)
        elif defect == "source":
            lock = protection
        application = asdict(binding)
        for field in ("path", "digest", "application_maintenance_binding_sha256",
                      "application_maintenance_helper_sha256"):
            application.pop(field)
        request = {
            "format": "lyraflockApplicationPostgresInstall/v2",
            "instance_root": root,
            "application": application,
            "resources_manifest": root / "resources.json",
            "resources": {"instance_id": binding.instance_id, "containers": [binding.container_name]},
            "connection": {
                "database_name": "application_case",
                "host": "localhost",
                "hostaddr": "127.0.0.1",
                "port": binding.postgres_port,
                "sslmode": "disable",
                "sslrootcert": "",
            },
            "governance": governance,
            "backup": None,
            "capacity": capacity,
            "maintenance": {
                "application_instance_id": binding.instance_id,
                "database_id": binding.database_id,
                "storage_generation": binding.storage_generation,
                "state_root": binding.state_root,
                "core_maintenance_profile": profiles["core_maintenance"],
                "governance_key_file": governance["key_file"],
            },
            "operation_lock": lock,
            "operation_lock_gid": 1,
            "postgres_project_name": "instance-one-project",
            "docker_executable": docker,
            "protected_instances_file": protection,
            "protected_instances_sha256": hashlib.sha256(protection_raw).hexdigest(),
        }
        configuration = installation.installation_configuration_path(root)
        raw = json.dumps(request, default=str).encode()
        configuration.write_bytes(raw)
        configuration.chmod(0o600)
        before = set(root.rglob("*"))
        commands = []

        class QueriesStarted(Exception):
            """有效输入到达外部查询后停止，验收不创建集群。"""

        def command(**arguments: object) -> SimpleNamespace:
            operation = arguments["operation"]
            commands.append(operation)
            if defect is None:
                raise QueriesStarted
            assert operation in {"inspect", "version"}
            return SimpleNamespace(returncode=1 if operation == "inspect" else 0)

        monkeypatch.setattr(install, "_run_postgres_install_command", command)
        with pytest.raises(QueriesStarted if defect is None else (ValueError, OSError)):
            install.initialize_application_postgres(configuration, expected_digest=hashlib.sha256(raw).hexdigest())
        assert commands == (["inspect"] if defect is None else [])
        assert set(root.rglob("*")) == before
