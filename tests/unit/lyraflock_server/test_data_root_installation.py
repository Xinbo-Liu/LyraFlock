"""工作台首装只修复专用数据父目录的遍历权和知识维护目录身份。"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from tests.unit.lyraflock_server.installation_support import installation_for

if TYPE_CHECKING:
    import pwd

pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or os.geteuid() != 0,
    reason="宿主目录所有权与非 root 遍历须在 Linux root 测试进程中验证",
)


def _service_account(root: Path) -> pwd.struct_passwd:
    """按安装声明构造数值读者；实际降权不依赖宿主已创建同名账号。"""
    import pwd

    resources = installation_for(root).application_instance_resources
    return pwd.struct_passwd((
        resources.service("backend")[1], "x", resources.backend_uid, resources.backend_gid, "", "/nonexistent", "",
    ))


def _private_test_root() -> tempfile.TemporaryDirectory[str]:
    return tempfile.TemporaryDirectory(prefix="lyraflock-workbench-data-parent-", dir="/run")


@pytest.mark.parametrize(
    "scenario", ["missing-parent", "fresh-private-parent", "interrupted-root-private", "interrupted-group-private",
                 "interrupted-root-data"],
)
@pytest.mark.requires_root
def test_first_install_repairs_only_dedicated_parent_and_service_can_enter_data(
    scenario: str,
) -> None:
    """新父目录、私有父目录和中断留下的空数据根均符合服务与知识维护边界。"""
    from deploy.workbench_host.install_linux import _preflight_data_root_parent, _prepare_data_root
    from knowledge_base.adapters.governance.application_binding import _open_member

    with _private_test_root() as directory:
        shared = Path(directory)
        account = _service_account(shared)
        shared.chmod(0o755)
        parent = shared / "lyraflock-ai-workbench"
        if scenario != "missing-parent":
            parent.mkdir(mode=0o700)
            if scenario == "interrupted-group-private":
                os.chown(parent, 0, account.pw_gid)
                parent.chmod(0o710)
        data_root = parent / "data"
        if scenario.startswith("interrupted-"):
            data_root.mkdir(mode=0o700)
            if scenario != "interrupted-root-data":
                os.chown(data_root, account.pw_uid, account.pw_gid)
        assert _preflight_data_root_parent(
            data_root, account_uid=account.pw_uid,
        )
        can_enter_parent = subprocess.run(
            ("/usr/bin/test", "-x", str(parent)),
            user=account.pw_uid, group=account.pw_gid, extra_groups=(), check=False, timeout=10,
        ).returncode == 0
        assert can_enter_parent == (scenario == "interrupted-group-private")
        if scenario == "interrupted-group-private":
            with ExitStack() as resources:
                shared_descriptor = os.open(shared, os.O_RDONLY | os.O_DIRECTORY)
                resources.callback(os.close, shared_descriptor)
                with pytest.raises(ValueError, match="application_runtime_directory_invalid"):
                    _open_member(
                        resources, [], shared_descriptor, parent.name, directory=True,
                        directory_owners=frozenset({(0, 0), (account.pw_uid, account.pw_gid)}),
                    )

        _prepare_data_root(data_root, account=account)

        parent_info, data_info = parent.stat(), data_root.stat()
        assert (parent_info.st_uid, parent_info.st_gid, stat.S_IMODE(parent_info.st_mode)) == (
            0, 0, 0o711,
        )
        assert (data_info.st_uid, data_info.st_gid, stat.S_IMODE(data_info.st_mode)) == (
            account.pw_uid, account.pw_gid, 0o700,
        )
        assert stat.S_IMODE(shared.stat().st_mode) == 0o755
        assert subprocess.run(
            ("/usr/bin/test", "-x", str(data_root)),
            user=account.pw_uid, group=account.pw_gid, extra_groups=(), check=False, timeout=10,
        ).returncode == 0
        assert subprocess.run(
            ("/usr/bin/test", "-r", str(parent)),
            user=account.pw_uid, group=account.pw_gid, extra_groups=(), check=False, timeout=10,
        ).returncode != 0
        with ExitStack() as resources:
            shared_descriptor = os.open(shared, os.O_RDONLY | os.O_DIRECTORY)
            resources.callback(os.close, shared_descriptor)
            parent_descriptor = _open_member(
                resources, [], shared_descriptor, parent.name, directory=True,
                directory_owners=frozenset({(0, 0), (account.pw_uid, account.pw_gid)}),
            )
            assert os.fstat(parent_descriptor).st_gid == 0
            data_descriptor = _open_member(
                resources, [], parent_descriptor, data_root.name, directory=True,
                directory_owners=frozenset({(0, 0), (account.pw_uid, account.pw_gid)}),
            )
            assert os.fstat(data_descriptor).st_uid == account.pw_uid


@pytest.mark.requires_root
def test_preflight_rejects_private_parent_with_unrelated_content_before_changing_it() -> None:
    """不能将共享的 root 私有父目录开放给工作台服务。"""
    from deploy.workbench_host.install_linux import _preflight_data_root_parent

    with _private_test_root() as directory:
        shared = Path(directory)
        account = _service_account(shared)
        shared.chmod(0o755)
        parent = shared / "other-private"
        parent.mkdir(mode=0o700)
        unrelated = parent / "other-service.data"
        unrelated.write_bytes(b"preserve")

        with pytest.raises(ValueError, match="workbench_data_parent_not_dedicated"):
            _preflight_data_root_parent(
                parent / "data", account_uid=account.pw_uid,
            )

        assert stat.S_IMODE(parent.stat().st_mode) == 0o700
        assert parent.stat().st_gid == 0
        assert unrelated.read_bytes() == b"preserve"
        assert not (parent / "data").exists()


@pytest.mark.requires_root
def test_install_does_not_change_shared_traversable_parent() -> None:
    """可进入的共享祖先保持原 owner/mode，只创建账户独占数据根。"""
    from deploy.workbench_host.install_linux import _prepare_data_root

    with _private_test_root() as directory:
        shared = Path(directory)
        account = _service_account(shared)
        shared.chmod(0o755)
        unrelated = shared / "other-service.data"
        unrelated.write_bytes(b"preserve")
        before = shared.stat()

        data_root = shared / "data"
        _prepare_data_root(data_root, account=account)

        after = shared.stat()
        assert (after.st_uid, after.st_gid, stat.S_IMODE(after.st_mode)) == (
            before.st_uid, before.st_gid, stat.S_IMODE(before.st_mode),
        )
        assert unrelated.read_bytes() == b"preserve"
        assert (data_root.stat().st_uid, stat.S_IMODE(data_root.stat().st_mode)) == (
            account.pw_uid, 0o700,
        )


@pytest.mark.parametrize("fault", ["private", "writable", "non-root"])
@pytest.mark.requires_root
def test_preflight_rejects_untrusted_ancestor_before_any_creation(fault: str) -> None:
    """安装器不改变共享祖先来绕开原有不可遍历、可写或错误所有者状态。"""
    from deploy.workbench_host.install_linux import _preflight_data_root_parent

    with _private_test_root() as directory:
        ancestor = Path(directory)
        account = _service_account(ancestor)
        if fault == "private":
            ancestor.chmod(0o700)
        elif fault == "writable":
            ancestor.chmod(0o777)
        else:
            ancestor.chmod(0o755)
            os.chown(ancestor, account.pw_uid, account.pw_gid)
        parent = ancestor / "lyraflock-ai-workbench"

        with pytest.raises(ValueError, match="workbench_data_ancestor_not_traversable"):
            _preflight_data_root_parent(
                parent / "data", account_uid=account.pw_uid,
            )

        assert not parent.exists()


@pytest.mark.parametrize("fault", ["file", "wrong-owner", "root-nonempty", "root-wrong-gid", "root-wrong-mode"])
@pytest.mark.requires_root
def test_preflight_rejects_unrelated_data_root_before_changing_parent(fault: str) -> None:
    """私有父目录可修复，不代表可以接管其他类型或其他所有者的数据根。"""
    from deploy.workbench_host.install_linux import _preflight_data_root_parent

    with _private_test_root() as directory:
        shared = Path(directory)
        account = _service_account(shared)
        shared.chmod(0o755)
        parent = shared / "lyraflock-ai-workbench"
        parent.mkdir(mode=0o700)
        data_root = parent / "data"
        if fault == "file":
            data_root.write_bytes(b"unrelated")
        else:
            data_root.mkdir(mode=0o700)
            if fault == "wrong-owner":
                os.chown(data_root, account.pw_uid + 1, account.pw_gid)
            elif fault == "root-nonempty":
                (data_root / "unrelated").write_bytes(b"preserve")
            elif fault == "root-wrong-gid":
                os.chown(data_root, 0, account.pw_gid)
            elif fault == "root-wrong-mode":
                data_root.chmod(0o750)
        before = data_root.lstat()

        with pytest.raises(ValueError, match="workbench_data_root_untrusted"):
            _preflight_data_root_parent(
                data_root, account_uid=account.pw_uid,
            )

        assert (parent.stat().st_uid, parent.stat().st_gid, stat.S_IMODE(parent.stat().st_mode)) == (0, 0, 0o700)
        after = data_root.lstat()
        assert (after.st_uid, after.st_gid, stat.S_IMODE(after.st_mode)) == (
            before.st_uid, before.st_gid, stat.S_IMODE(before.st_mode),
        )
        if fault == "root-nonempty":
            assert (data_root / "unrelated").read_bytes() == b"preserve"


@pytest.mark.requires_root
def test_install_preserves_existing_application_data_root_contents() -> None:
    """已有应用账户数据根可归一组和权限，不能丢失其内容。"""
    from deploy.workbench_host.install_linux import _prepare_data_root

    with _private_test_root() as directory:
        shared = Path(directory)
        account = _service_account(shared)
        shared.chmod(0o755)
        data_root = shared / "data"
        data_root.mkdir(mode=0o750)
        os.chown(data_root, account.pw_uid, 0)
        marker = data_root / "existing.data"
        marker.write_bytes(b"preserve")

        _prepare_data_root(data_root, account=account)

        assert (data_root.stat().st_uid, data_root.stat().st_gid, stat.S_IMODE(data_root.stat().st_mode)) == (
            account.pw_uid, account.pw_gid, 0o700,
        )
        assert marker.read_bytes() == b"preserve"
        assert stat.S_IMODE(shared.stat().st_mode) == 0o755
