"""宿主运行目录、租约与初始化边界的安全合同测试。"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path, PurePosixPath

import pytest

from agent_contracts.deployment.runtime_layout import (
    LOCAL_CONTROL_PATH,
    LOCAL_STATE_PATH,
    OPERATION_LOCK_FILE_NAME,
    RUNTIME_DIRECTORY_SPECS,
)
from app.filesystem.posix_directories import RuntimeVolumeLayoutError
from app.filesystem.runtime_volume_locks import (
    OperationLockMode,
    hold_bound_operation_lock,
    hold_instance_operation_lock,
    validate_operation_lock_file,
)
from scripts.operations.runtime.volume_layout import (
    RUNTIME_DIRECTORY_REQUIREMENTS,
    RuntimeDirectoryRequirement,
    initialize_operation_lock_file,
    initialize_runtime_volume_layout,
    validate_deployment_root_layout,
    validate_runtime_volume_layout,
)
from scripts.operations.runtime.volume_layout import (
    main as runtime_volume_main,
)

pytestmark = [
    pytest.mark.platform_linux,
    pytest.mark.skipif(os.name != "posix", reason="安全目录文件描述符合同在 Ubuntu CI 真实执行"),
]


def test_deployment_runtime_layout_includes_registered_application_state() -> None:
    """部署初始化覆盖应用状态根，并完整采用登记的运行目录合同。"""

    paths = {requirement.relative_path.as_posix() for requirement in RUNTIME_DIRECTORY_REQUIREMENTS}
    expected_paths = {
        spec.relative_path.as_posix() for spec in RUNTIME_DIRECTORY_SPECS
    }

    assert LOCAL_STATE_PATH in paths
    assert paths == expected_paths


def _effective_uid() -> int:
    """读取 POSIX 测试进程有效 UID。

    返回:
        int: 读取 POSIX 测试进程有效 UID。
    """

    return int(getattr(os, "get" + "euid")())


def _effective_gid() -> int:
    """读取 POSIX 测试进程有效 GID。

    返回:
        int: 读取 POSIX 测试进程有效 GID。
    """

    return int(getattr(os, "get" + "egid")())


def _current_identity_requirements() -> tuple[RuntimeDirectoryRequirement, ...]:
    """从生产目录全集派生归属当前测试身份的等价合同。

    返回:
        tuple[RuntimeDirectoryRequirement, ...]: 从生产目录全集派生归属当前测试身份的等价合同。
    """

    uid = _effective_uid()
    gid = _effective_gid()
    return tuple(
        RuntimeDirectoryRequirement(
            requirement.relative_path,
            uid,
            gid,
            requirement.mode,
        )
        for requirement in RUNTIME_DIRECTORY_REQUIREMENTS
    )


def _initialize_test_layout(root: Path) -> tuple[RuntimeDirectoryRequirement, ...]:
    """在隔离目录初始化当前身份可验证的运行布局。

    参数:
        root（Path）表示要初始化运行卷目录、权限与身份合同的隔离实例根目录。

    返回:
        tuple[RuntimeDirectoryRequirement, ...]: 在隔离目录初始化当前身份可验证的运行布局。
    """

    requirements = _current_identity_requirements()
    initialize_runtime_volume_layout(
        root,
        requirements=requirements,
        require_root=False,
        instance_owner_uid=_effective_uid(),
        instance_owner_gid=_effective_gid(),
    )
    return requirements


def _create_explicit_deployment_layout(root: Path) -> tuple[Path, Path]:
    """创建相互隔离的显式实例根与源码根。

    参数:
        root（Path）表示 pytest 提供的隔离父目录。

    返回:
        tuple[Path, Path]: 依次为安全实例根和源码根绝对路径。
    """

    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    instance_root = root / "instance"
    source_root = root / "release-source"
    instance_root.mkdir(mode=0o700)
    source_root.mkdir(mode=0o700)
    return instance_root, source_root


def test_runtime_volume_initializer_creates_and_validates_exact_layout(tmp_path: Path) -> None:
    """初始化只创建固定 0700 目录，随后同一只读合同必须通过。"""

    requirements = _initialize_test_layout(tmp_path)

    validate_runtime_volume_layout(
        tmp_path,
        requirements=requirements,
        instance_owner_uid=_effective_uid(),
        instance_owner_gid=_effective_gid(),
    )
    for requirement in requirements:
        path = tmp_path.joinpath(*requirement.relative_path.parts)
        assert path.is_dir()
        assert path.stat().st_mode & 0o7777 == requirement.mode


def test_operation_lock_initializer_creates_single_private_file(tmp_path: Path) -> None:
    """测试身份下的等价锁初始化必须产生 0640 单链接文件并通过只读复核。"""

    _initialize_test_layout(tmp_path)
    uid = _effective_uid()
    gid = _effective_gid()

    initialize_operation_lock_file(
        tmp_path,
        control_owner_uid=uid,
        control_owner_gid=gid,
        lock_owner_uid=uid,
        lock_owner_gid=gid,
        require_root=False,
    )
    validate_operation_lock_file(
        tmp_path,
        control_owner_uid=uid,
        control_owner_gid=gid,
        lock_owner_uid=uid,
        lock_owner_gid=gid,
    )

    lock_path = tmp_path / LOCAL_CONTROL_PATH / OPERATION_LOCK_FILE_NAME
    assert lock_path.stat().st_mode & 0o7777 == 0o640
    assert lock_path.stat().st_nlink == 1


def test_operation_lock_initializer_refuses_hardlinked_existing_file(tmp_path: Path) -> None:
    """既有锁文件出现第二硬链接时不得被初始化入口修复或接受。"""

    _initialize_test_layout(tmp_path)
    control = tmp_path / LOCAL_CONTROL_PATH
    lock_path = control / OPERATION_LOCK_FILE_NAME
    lock_path.write_text("", encoding="utf-8")
    lock_path.chmod(0o640)
    os.link(lock_path, control / "operation.alias")
    uid = _effective_uid()
    gid = _effective_gid()

    with pytest.raises(RuntimeVolumeLayoutError, match="单硬链接"):
        initialize_operation_lock_file(
            tmp_path,
            control_owner_uid=uid,
            control_owner_gid=gid,
            lock_owner_uid=uid,
            lock_owner_gid=gid,
            require_root=False,
        )

    assert lock_path.stat().st_nlink == 2


@pytest.mark.parametrize("entry", ("bound", "instance"))
def test_operation_lock_rejects_fifo_before_waiting_for_writer(tmp_path: Path, entry: str) -> None:
    """锁的类型校验必须可达；真实无写端 FIFO 不得先阻塞在只读打开阶段。"""
    control = tmp_path / LOCAL_CONTROL_PATH
    control.mkdir(mode=0o700)
    os.mkfifo(control / OPERATION_LOCK_FILE_NAME, 0o640)
    worker = '''
import os
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from agent_contracts.deployment.runtime_layout import LOCAL_CONTROL_PATH, OPERATION_LOCK_FILE_NAME
from app.filesystem.posix_directories import RuntimeVolumeLayoutError
from app.filesystem.runtime_volume_locks import (
    OperationLockMode, hold_bound_operation_lock, validate_operation_lock_file,
)
root = Path(sys.argv[2])
try:
    if sys.argv[3] == "bound":
        with hold_bound_operation_lock(
            root / LOCAL_CONTROL_PATH / OPERATION_LOCK_FILE_NAME,
            mode=OperationLockMode.SHARED_RUNTIME,
            owner_uid=os.getuid(), owner_gid=os.getgid(), expected_effective_uid=os.geteuid(),
        ):
            raise AssertionError("FIFO accepted as a runtime lock")
    else:
        validate_operation_lock_file(
            root, control_owner_uid=os.getuid(), control_owner_gid=os.getgid(),
            lock_owner_uid=os.getuid(), lock_owner_gid=os.getgid(),
        )
except RuntimeVolumeLayoutError as error:
    assert "单硬链接普通文件" in str(error), str(error)
else:
    raise AssertionError("FIFO accepted as a runtime lock")
'''
    subprocess.run(
        [sys.executable, "-c", worker, str(Path(__file__).resolve().parents[3] / "src"), str(tmp_path), entry],
        check=True, capture_output=True, timeout=3,
    )


def test_backend_shared_lease_blocks_maintenance_until_runtime_releases(tmp_path: Path) -> None:
    """容器内共享运行租约存活时，实例排他维护租约必须在副作用前失败。"""

    _initialize_test_layout(tmp_path)
    uid = _effective_uid()
    gid = _effective_gid()
    initialize_operation_lock_file(
        tmp_path,
        control_owner_uid=uid,
        control_owner_gid=gid,
        lock_owner_uid=uid,
        lock_owner_gid=gid,
        require_root=False,
    )
    lock_path = tmp_path / LOCAL_CONTROL_PATH / OPERATION_LOCK_FILE_NAME

    with hold_bound_operation_lock(
        lock_path,
        mode=OperationLockMode.SHARED_RUNTIME,
        owner_uid=uid,
        owner_gid=gid,
        expected_effective_uid=uid,
    ):
        with pytest.raises(
            RuntimeVolumeLayoutError,
            match="排他维护租约",
        ), hold_instance_operation_lock(
            tmp_path,
            mode=OperationLockMode.EXCLUSIVE_MAINTENANCE,
            control_owner_uid=uid,
            control_owner_gid=gid,
            lock_owner_uid=uid,
            lock_owner_gid=gid,
            expected_effective_uid=uid,
        ):
            pytest.fail("共享运行租约存在时不得进入维护副作用区")
        with hold_instance_operation_lock(
            tmp_path,
            mode=OperationLockMode.SHARED_RUNTIME,
            control_owner_uid=uid,
            control_owner_gid=gid,
            lock_owner_uid=uid,
            lock_owner_gid=gid,
            expected_effective_uid=uid,
        ):
            pass

    with hold_instance_operation_lock(
        tmp_path,
        mode=OperationLockMode.EXCLUSIVE_MAINTENANCE,
        control_owner_uid=uid,
        control_owner_gid=gid,
        lock_owner_uid=uid,
        lock_owner_gid=gid,
        expected_effective_uid=uid,
    ):
        pass


def test_runtime_volume_initializer_refuses_existing_wrong_mode(tmp_path: Path) -> None:
    """既有目录权限不合规时不得被初始化入口静默修复。"""

    custom_runtime = tmp_path / "custom-runtime"
    custom_runtime.mkdir(mode=0o755)
    custom_runtime.chmod(0o755)
    requirements = (
        RuntimeDirectoryRequirement(
            PurePosixPath("custom-runtime"),
            _effective_uid(),
            _effective_gid(),
        ),
    )

    with pytest.raises(RuntimeVolumeLayoutError, match="权限不符合合同"):
        initialize_runtime_volume_layout(
            tmp_path,
            requirements=requirements,
            require_root=False,
            instance_owner_uid=_effective_uid(),
            instance_owner_gid=_effective_gid(),
        )

    assert custom_runtime.stat().st_mode & 0o7777 == 0o755


def test_runtime_volume_validator_refuses_symlink_component(tmp_path: Path) -> None:
    """运行目录最终组件为符号链接时必须失败关闭。"""

    target = tmp_path / "outside"
    target.mkdir(mode=0o700)
    (tmp_path / "custom-runtime").symlink_to(target, target_is_directory=True)
    requirement = RuntimeDirectoryRequirement(
        PurePosixPath("custom-runtime"),
        _effective_uid(),
        _effective_gid(),
    )

    with pytest.raises(RuntimeVolumeLayoutError, match="链接"):
        validate_runtime_volume_layout(
            tmp_path,
            requirements=(requirement,),
            instance_owner_uid=_effective_uid(),
            instance_owner_gid=_effective_gid(),
        )


def test_runtime_volume_cli_requires_confirmation_before_apply(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """修改模式缺少固定确认词时必须在任何目录写入前退出。"""

    result = runtime_volume_main(
        [
            "--source-root",
            str(tmp_path / "source"),
            "--instance-root",
            str(tmp_path),
            "--apply",
        ]
    )

    assert result == 2
    assert not (tmp_path / LOCAL_CONTROL_PATH).exists()
    assert "固定确认词" in capsys.readouterr().err


def test_deployment_layout_refuses_equal_roots(tmp_path: Path) -> None:
    """源码根等于实例根时必须拒绝共享生命周期边界。"""

    with pytest.raises(RuntimeVolumeLayoutError, match="互不包含"):
        validate_deployment_root_layout(
            tmp_path,
            tmp_path,
            source_owner_uid=_effective_uid(),
            source_owner_gid=_effective_gid(),
            instance_owner_uid=_effective_uid(),
            instance_owner_gid=_effective_gid(),
        )


@pytest.mark.parametrize("source_ref", ("current", "releases/release-20260712"))
def test_deployment_layout_accepts_explicit_independent_roots(
    tmp_path: Path,
    source_ref: str,
) -> None:
    """不同命名的显式源码根与独立实例根应通过同一物理合同。

    参数:
        tmp_path（Path）表示 pytest 提供的隔离父目录。
        source_ref（str）表示本轮验证的单层或两层源码位置；名称不参与安全结论。
    """

    instance_root = tmp_path / "instance"
    source_root = tmp_path.joinpath(*source_ref.split("/"))
    source_root.mkdir(mode=0o700, parents=True)
    instance_root.mkdir(mode=0o700)
    instance_root.chmod(0o700)

    validate_deployment_root_layout(
        source_root,
        instance_root,
        source_owner_uid=_effective_uid(),
        source_owner_gid=_effective_gid(),
        instance_owner_uid=_effective_uid(),
        instance_owner_gid=_effective_gid(),
    )


def test_deployment_layout_refuses_noncanonical_or_relative_instance_root(tmp_path: Path) -> None:
    """实例根必须由调用方提供绝对规范路径，不能由校验器补全或折叠。"""

    source_root = tmp_path / "source"
    for invalid_instance in (Path("relative-instance"), tmp_path / "instance" / ".."):
        with pytest.raises(RuntimeVolumeLayoutError, match="绝对规范"):
            validate_deployment_root_layout(
                source_root,
                invalid_instance,
                source_owner_uid=_effective_uid(),
                source_owner_gid=_effective_gid(),
                instance_owner_uid=_effective_uid(),
                instance_owner_gid=_effective_gid(),
        )


def test_deployment_layout_refuses_noncanonical_or_relative_source_root(tmp_path: Path) -> None:
    """源码根也必须由调用方提供绝对规范路径，校验器不得隐式补全。"""

    instance_root = tmp_path / "instance"
    instance_root.mkdir(mode=0o700)
    for invalid_source in (Path("relative-source"), tmp_path / "release" / ".."):
        with pytest.raises(RuntimeVolumeLayoutError, match="绝对规范"):
            validate_deployment_root_layout(
                invalid_source,
                instance_root,
                source_owner_uid=_effective_uid(),
                source_owner_gid=_effective_gid(),
                instance_owner_uid=_effective_uid(),
                instance_owner_gid=_effective_gid(),
            )


def test_deployment_layout_refuses_symlink_in_instance_parent_chain(tmp_path: Path) -> None:
    """实例根任一父级为符号链接时必须从 ``/`` 逐层打开阶段失败关闭。"""

    physical_parent = tmp_path / "physical"
    instance_root, source_root = _create_explicit_deployment_layout(physical_parent)
    alias_parent = tmp_path / "alias"
    alias_parent.symlink_to(physical_parent, target_is_directory=True)
    aliased_instance = alias_parent / instance_root.relative_to(physical_parent)
    aliased_source = alias_parent / source_root.relative_to(physical_parent)

    with pytest.raises(RuntimeVolumeLayoutError, match="父级使用链接"):
        validate_deployment_root_layout(
            aliased_source,
            aliased_instance,
            source_owner_uid=_effective_uid(),
            source_owner_gid=_effective_gid(),
            instance_owner_uid=_effective_uid(),
            instance_owner_gid=_effective_gid(),
        )


def test_deployment_layout_refuses_symlink_in_source_parent_chain(tmp_path: Path) -> None:
    """只有源码路径含父级链接时也必须失败，不能只保护实例目录链。"""

    physical_parent = tmp_path / "physical"
    instance_root, source_root = _create_explicit_deployment_layout(physical_parent)
    source_alias = tmp_path / "source-alias"
    source_alias.symlink_to(source_root.parent, target_is_directory=True)

    with pytest.raises(RuntimeVolumeLayoutError, match="源码根.*父级使用链接"):
        validate_deployment_root_layout(
            source_alias / source_root.name,
            instance_root,
            source_owner_uid=_effective_uid(),
            source_owner_gid=_effective_gid(),
            instance_owner_uid=_effective_uid(),
            instance_owner_gid=_effective_gid(),
        )


def test_deployment_layout_refuses_writable_instance_root(tmp_path: Path) -> None:
    """实例根允许组写入时不得被接受为部署控制面锚点。"""

    instance_root, source_root = _create_explicit_deployment_layout(tmp_path)
    instance_root.chmod(0o770)

    with pytest.raises(RuntimeVolumeLayoutError, match="不得允许组或其他用户写入"):
        validate_deployment_root_layout(
            source_root,
            instance_root,
            source_owner_uid=_effective_uid(),
            source_owner_gid=_effective_gid(),
            instance_owner_uid=_effective_uid(),
            instance_owner_gid=_effective_gid(),
        )


def test_deployment_layout_refuses_non_sticky_writable_parent(tmp_path: Path) -> None:
    """实例根上级可被普通用户换绑时必须在触碰运行目录前失败关闭。"""

    writable_parent = tmp_path / "writable-parent"
    writable_parent.mkdir(mode=0o700)
    writable_parent.chmod(0o777)
    instance_root, source_root = _create_explicit_deployment_layout(writable_parent)

    with pytest.raises(RuntimeVolumeLayoutError, match="非 sticky"):
        validate_deployment_root_layout(
            source_root,
            instance_root,
            source_owner_uid=_effective_uid(),
            source_owner_gid=_effective_gid(),
            instance_owner_uid=_effective_uid(),
            instance_owner_gid=_effective_gid(),
        )


def test_deployment_layout_refuses_non_sticky_writable_source_parent(tmp_path: Path) -> None:
    """源码根上级可被普通用户换绑时必须在任何运行目录写入前失败。"""

    instance_root = tmp_path / "instance"
    instance_root.mkdir(mode=0o700)
    writable_parent = tmp_path / "writable-source-parent"
    writable_parent.mkdir(mode=0o700)
    source_root = writable_parent / "release"
    source_root.mkdir(mode=0o700)
    writable_parent.chmod(0o777)

    with pytest.raises(RuntimeVolumeLayoutError, match="非 sticky"):
        validate_deployment_root_layout(
            source_root,
            instance_root,
            source_owner_uid=_effective_uid(),
            source_owner_gid=_effective_gid(),
            instance_owner_uid=_effective_uid(),
            instance_owner_gid=_effective_gid(),
        )


def test_deployment_layout_refuses_source_inside_instance_root(tmp_path: Path) -> None:
    """源码根位于实例根任意后代时必须拒绝生命周期重叠。"""

    instance_root = tmp_path / "instance"
    source_root = instance_root / LOCAL_STATE_PATH / "source"
    source_root.mkdir(mode=0o700, parents=True)
    instance_root.chmod(0o700)
    (instance_root / LOCAL_STATE_PATH).chmod(0o700)

    with pytest.raises(RuntimeVolumeLayoutError, match="互不包含"):
        validate_deployment_root_layout(
            source_root,
            instance_root,
            source_owner_uid=_effective_uid(),
            source_owner_gid=_effective_gid(),
            instance_owner_uid=_effective_uid(),
            instance_owner_gid=_effective_gid(),
        )


def test_deployment_layout_refuses_instance_inside_source_root(tmp_path: Path) -> None:
    """实例根位于源码根后代时必须阻止运行数据进入构建上下文。"""

    source_root = tmp_path / "release"
    instance_root = source_root / "runtime-instance"
    instance_root.mkdir(mode=0o700, parents=True)
    source_root.chmod(0o700)

    with pytest.raises(RuntimeVolumeLayoutError, match="互不包含"):
        validate_deployment_root_layout(
            source_root,
            instance_root,
            source_owner_uid=_effective_uid(),
            source_owner_gid=_effective_gid(),
            instance_owner_uid=_effective_uid(),
            instance_owner_gid=_effective_gid(),
        )


def test_deployment_layout_refuses_writable_source_root(tmp_path: Path) -> None:
    """源码根允许组写入时不得作为受控构建和运维代码来源。"""

    instance_root, source_root = _create_explicit_deployment_layout(tmp_path)
    source_root.chmod(0o770)

    with pytest.raises(RuntimeVolumeLayoutError, match="不得允许组或其他用户写入"):
        validate_deployment_root_layout(
            source_root,
            instance_root,
            source_owner_uid=_effective_uid(),
            source_owner_gid=_effective_gid(),
            instance_owner_uid=_effective_uid(),
            instance_owner_gid=_effective_gid(),
        )


def test_runtime_volume_cli_refuses_symlinked_instance_parent(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI 必须把父级链接视为物理布局失败，且诊断不回显绝对路径。"""

    physical_parent = tmp_path / "physical"
    instance_root, source_root = _create_explicit_deployment_layout(physical_parent)
    alias_parent = tmp_path / "alias"
    alias_parent.symlink_to(physical_parent, target_is_directory=True)
    aliased_instance = alias_parent / instance_root.relative_to(physical_parent)
    aliased_source = alias_parent / source_root.relative_to(physical_parent)

    result = runtime_volume_main(
        [
            "--source-root",
            str(aliased_source),
            "--instance-root",
            str(aliased_instance),
        ]
    )

    captured = capsys.readouterr()
    assert result == 2
    assert "父级使用链接" in captured.err
    assert str(tmp_path) not in captured.err
