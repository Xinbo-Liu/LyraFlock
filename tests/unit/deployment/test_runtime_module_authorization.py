"""验证当前运行模块的静态闭包、入口授权与角色隔离。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_contracts.deployment.container import (
    DEPLOYMENT_BUILD_RECIPE_SPEC,
    deployment_image_specs_by_role,
)
from agent_contracts.deployment.release import DEPLOYMENT_RELEASE_INPUT_SPECS
from agent_contracts.deployment.runtime_modules import (
    RUNTIME_MODULE_CONTRACT_VERSION,
    parse_runtime_module_contract_json,
)
from deploy.runtime_module_authorization import (
    authorized_python_module_args,
    load_deployment_runtime_module_contract,
)
from scripts.common.repository_layout import REPOSITORY_ROOT


def _write_role_contract(
    release_root: Path,
    role: str,
    *,
    version: int,
    entries: tuple[str, ...],
) -> None:
    """按中央角色路径写入隔离 release 的 runtime module 合同。"""

    spec = deployment_image_specs_by_role()[role]
    assert spec.runtime_module_contract is not None
    path = release_root / spec.runtime_module_contract
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"version": version, "entry_modules": list(entries)}),
        encoding="utf-8",
    )
    for other_role, other_spec in deployment_image_specs_by_role().items():
        if other_role == role or other_spec.runtime_module_contract is None:
            continue
        other_path = release_root / other_spec.runtime_module_contract
        if other_path.exists():
            continue
        other_entries = (f"scripts.synthetic.{other_role}_entry",)
        other_path.parent.mkdir(parents=True, exist_ok=True)
        other_path.write_text(
            json.dumps(
                {"version": version, "entry_modules": list(other_entries)}
            ),
            encoding="utf-8",
        )


def test_role_runtime_contracts_are_build_inputs_and_authorize_registered_entries() -> None:
    """镜像实际接收的合同必须也是正式控制面唯一消费的角色入口闭集。"""

    specs = deployment_image_specs_by_role()
    recipe_paths = DEPLOYMENT_BUILD_RECIPE_SPEC.input_paths(
        tuple(specs.values()),
        DEPLOYMENT_RELEASE_INPUT_SPECS,
    )
    for role in ("backend", "operations"):
        spec = specs[role]
        assert spec.runtime_module_contract is not None
        assert spec.runtime_module_contract in recipe_paths
        contract = load_deployment_runtime_module_contract(REPOSITORY_ROOT, role)
        assert contract.version == RUNTIME_MODULE_CONTRACT_VERSION
        for module in contract.entry_modules:
            assert authorized_python_module_args(REPOSITORY_ROOT, role, module) == (
                "-m",
                module,
            )
    backend_health = specs["backend"].compose_runtime
    assert backend_health is not None and backend_health.healthcheck is not None
    health_command = backend_health.healthcheck.command
    module_index = health_command.index("-m") + 1
    assert authorized_python_module_args(
        REPOSITORY_ROOT,
        "backend",
        health_command[module_index],
    ) == ("-m", health_command[module_index])
    operations_runtime = specs["operations"].container_runtime
    assert operations_runtime is not None
    assert authorized_python_module_args(
        REPOSITORY_ROOT,
        "operations",
        operations_runtime.command[1],
    ) == operations_runtime.command[:2]


@pytest.mark.parametrize("suffix", ["", ".__main__", ".service"])
def test_container_role_rejects_host_storage_generation_commands(suffix: str) -> None:
    """PG 代次由受管宿主负责，包名、入口及内部模块都不能借 operations 容器执行。"""
    with pytest.raises(ValueError, match="未获角色入口合同授权"):
        authorized_python_module_args(REPOSITORY_ROOT, "operations", "scripts.operations.storage_generation" + suffix)


@pytest.mark.parametrize(
    ("role", "module"),
    (
        ("backend", "scripts.operations.runtime.tls_edge_probe"),
        ("operations", "scripts.operations.runtime.deployment_self_check"),
        ("operations", "scripts.operations.runtime.tls_material_status"),
    ),
)
def test_cross_role_runtime_module_request_is_rejected(role: str, module: str) -> None:
    """一个角色不得借共享 wheel 或 ``scripts`` 根执行另一角色的正式入口。"""

    with pytest.raises(ValueError, match="未获角色入口合同授权"):
        authorized_python_module_args(REPOSITORY_ROOT, role, module)


def test_v2_entries_are_globally_unique_across_image_roles(tmp_path: Path) -> None:
    """同一精确入口或 package alias 不得同时归属两个 v2 镜像角色。"""

    shared = "scripts.operations.runtime.shared_entry"
    _write_role_contract(
        tmp_path,
        "backend",
        version=RUNTIME_MODULE_CONTRACT_VERSION,
        entries=(shared,),
    )
    _write_role_contract(
        tmp_path,
        "operations",
        version=RUNTIME_MODULE_CONTRACT_VERSION,
        entries=(shared,),
    )
    with pytest.raises(ValueError, match="唯一镜像角色"):
        authorized_python_module_args(tmp_path, "backend", shared)

    _write_role_contract(
        tmp_path,
        "operations",
        version=RUNTIME_MODULE_CONTRACT_VERSION,
        entries=(f"{shared}.__main__",),
    )
    with pytest.raises(ValueError, match="唯一镜像角色"):
        authorized_python_module_args(tmp_path, "backend", shared)


@pytest.mark.parametrize(
    "document",
    (
        '{"version":1,"entry_modules":["scripts.valid"]}',
        '{"version":2,"version":2,"entry_modules":["scripts.valid"]}',
        '{"version":2,"entry_modules":["scripts.valid"],"extra":true}',
        '{"version":2,"entry_modules":["scripts.valid"],"support_modules":[]}',
        '{"version":NaN,"entry_modules":["scripts.valid"]}',
        '{"version":true,"entry_modules":["scripts.valid"]}',
        '{"version":2,"entry_modules":[]}',
        '{"version":2,"entry_modules":["scripts.valid","scripts.valid"]}',
        '{"version":2,"entry_modules":["deploy.invalid"]}',
    ),
)
def test_runtime_module_contract_parser_rejects_ambiguous_documents(
    document: str,
) -> None:
    """重复键、扩展字段、非标准常量和非闭合入口均失败关闭。"""

    with pytest.raises(ValueError):
        parse_runtime_module_contract_json(document)


def test_loader_rejects_contract_outside_registered_role_path(tmp_path: Path) -> None:
    """调用方不能通过临时同名文件或未知角色绕过镜像目录登记路径。"""

    (tmp_path / "deploy").mkdir()
    (tmp_path / "deploy" / "operations-runtime-modules.json").write_text(
        json.dumps(
            {
                "version": RUNTIME_MODULE_CONTRACT_VERSION,
                "entry_modules": ["scripts.operations.runtime.tls_edge_probe"],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="没有 runtime module"):
        load_deployment_runtime_module_contract(tmp_path, "unknown")
    with pytest.raises(ValueError, match="没有 runtime module"):
        load_deployment_runtime_module_contract(Path("relative-release"), "operations")
    with pytest.raises(FileNotFoundError):
        load_deployment_runtime_module_contract(tmp_path, "backend")
