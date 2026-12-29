"""本地运行目录真源、派生子路径与脚本投影测试。"""

from pathlib import Path, PurePosixPath

import pytest

from agent_contracts.deployment.runtime_layout import (
    CONTAINER_APPLICATION_ROOT,
    RUNTIME_DIRECTORY_SPECS,
    RUNTIME_ROOT_SPECS,
    STORAGE_TOMBSTONE_LEDGER_PATH,
    ComposeRuntimeSourceKind,
    RuntimeDirectoryRole,
    RuntimeDirectorySpec,
    RuntimeRootRole,
    compose_application_root_path,
    compose_runtime_directory_specs,
    runtime_root_path,
)
from app.infrastructure.storage.recovery import instance_tombstone_ledger_path
from scripts.common.repository_layout import (
    required_docker_context_ignore_entries,
    required_gitignore_directory_entries,
)
from scripts.operations.runtime.volume_layout import (
    runtime_directory_requirements,
)


def test_runtime_roots_are_unique_safe_relative_directory_names() -> None:
    """登记运行根必须唯一，且不能携带绝对锚点或点段。"""

    roots = tuple(spec.relative_path for spec in RUNTIME_ROOT_SPECS)

    assert len(roots) == len(set(roots))
    for root in roots:
        assert not root.is_absolute()
        assert len(root.parts) == 1


def test_runtime_directory_catalog_declares_nesting_and_compose_semantics() -> None:
    """宿主目录层级与 Compose source 必须由类型化目录项显式声明。"""

    by_role = {spec.role: spec for spec in RUNTIME_DIRECTORY_SPECS}
    assert len(by_role) == len(RUNTIME_DIRECTORY_SPECS)
    for spec in RUNTIME_DIRECTORY_SPECS:
        if spec.parent_role is None:
            assert len(spec.relative_path.parts) == 1
        else:
            assert spec.relative_path.parent == by_role[spec.parent_role].relative_path
        assert (spec.compose_source_kind is None) == (spec.compose_target is None)

    compose_specs = compose_runtime_directory_specs()
    assert compose_specs
    compose_bindings = tuple(spec.require_compose_binding() for spec in compose_specs)
    assert len({target for _source_kind, target in compose_bindings}) == len(compose_specs)
    assert compose_application_root_path() is CONTAINER_APPLICATION_ROOT
    assert all(
        target.is_relative_to(CONTAINER_APPLICATION_ROOT)
        for _source_kind, target in compose_bindings
    )


def test_synthetic_runtime_directory_propagates_without_consumer_lists() -> None:
    """合成目录项应直接进入权限与 Compose 投影，无需修改消费者目录闭集。"""

    synthetic = RuntimeDirectorySpec(
        RuntimeDirectoryRole.DEPLOYMENT_STORAGE,
        PurePosixPath("synthetic-runtime"),
        123,
        456,
        ComposeRuntimeSourceKind.INSTANCE_ROOT,
        CONTAINER_APPLICATION_ROOT / "synthetic-runtime",
    )

    assert compose_runtime_directory_specs((synthetic,)) == (synthetic,)
    assert synthetic.require_compose_binding() == (
        ComposeRuntimeSourceKind.INSTANCE_ROOT,
        CONTAINER_APPLICATION_ROOT / "synthetic-runtime",
    )
    requirements = runtime_directory_requirements((synthetic,))
    assert len(requirements) == 1
    assert requirements[0].relative_path == synthetic.relative_path
    assert requirements[0].owner_uid == synthetic.owner_uid
    assert requirements[0].owner_gid == synthetic.owner_gid

    non_compose = RuntimeDirectorySpec(
        RuntimeDirectoryRole.CONTROL,
        PurePosixPath("synthetic-control"),
        123,
        456,
    )
    with pytest.raises(ValueError, match="未登记 Compose 绑定"):
        non_compose.require_compose_binding()


def test_tombstone_ledger_path_requires_one_explicit_instance_root(tmp_path: Path) -> None:
    """墓碑账本只能由绝对实例根和完整相对合同组合，不能接收备份根或相对别名。"""

    instance_root = tmp_path.resolve()

    assert instance_tombstone_ledger_path(instance_root) == (instance_root / STORAGE_TOMBSTONE_LEDGER_PATH)
    with pytest.raises(ValueError, match="显式绝对路径"):
        instance_tombstone_ledger_path(Path("relative-instance"))


def test_tombstone_ledger_uses_the_registered_backup_root() -> None:
    """墓碑账本保留在正式实例的备份根下。"""

    ledger = PurePosixPath(STORAGE_TOMBSTONE_LEDGER_PATH)
    assert ledger.parent == runtime_root_path(RuntimeRootRole.BACKUP)
    assert all(
        ledger != spec.relative_path and ledger not in spec.relative_path.parents for spec in RUNTIME_DIRECTORY_SPECS
    )

    by_role = {spec.role: spec for spec in RUNTIME_DIRECTORY_SPECS}
    for left in RUNTIME_DIRECTORY_SPECS:
        for right in RUNTIME_DIRECTORY_SPECS:
            if left is right or left.relative_path != right.relative_path.parent:
                continue
            assert right.parent_role is left.role
            assert right.relative_path.parent == by_role[right.parent_role].relative_path


def test_repository_ignore_rules_cover_the_neutral_runtime_roots() -> None:
    """Git 与 Docker 排除集合必须从中立运行目录真源派生。"""

    runtime_roots = {spec.relative_path.as_posix() for spec in RUNTIME_ROOT_SPECS}
    git_entries = set(required_gitignore_directory_entries())
    docker_entries = set(required_docker_context_ignore_entries())

    assert {f"/{root}/" for root in runtime_roots} <= git_entries
    assert runtime_roots <= docker_entries
    assert {spec.relative_path.parts[0] for spec in compose_runtime_directory_specs()} <= docker_entries
