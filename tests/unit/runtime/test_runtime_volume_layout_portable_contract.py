"""验证运行卷目录合同的跨平台纯解析与 CLI 调度边界。"""

from __future__ import annotations

import os
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest

from app.filesystem import runtime_volume_locks
from app.filesystem.posix_directories import RuntimeVolumeLayoutError
from scripts.operations.runtime import volume_layout
from scripts.operations.runtime.volume_layout import RuntimeDirectoryRequirement


def _requirement(
    path: str,
    *,
    uid: int = 0,
    gid: int = 0,
    mode: int = 0o700,
) -> RuntimeDirectoryRequirement:
    """构造一个合成运行目录合同。

    参数:
        path（str）表示 POSIX 相对目录。
        uid（int）表示目录 owner UID。
        gid（int）表示目录 owner GID。
        mode（int）表示目录权限模式。

    返回:
        RuntimeDirectoryRequirement: 指定字段的合成合同。
    """

    return RuntimeDirectoryRequirement(
        PurePosixPath(path),
        uid,
        gid,
        mode,
    )


def test_requirement_normalization_rejects_each_identity_and_order_violation() -> None:
    """目录合同拒绝绝对/重复/越级路径及非法 UID、GID、mode。"""

    parent = _requirement("parent")
    child = _requirement("parent/child")
    assert volume_layout._validated_requirements((parent, child)) == (
        parent,
        child,
    )

    invalid_sets = (
        (_requirement("/absolute"),),
        (_requirement("."),),
        (parent, parent),
        (child,),
        (_requirement("negative-uid", uid=-1),),
        (_requirement("negative-gid", gid=-1),),
        (_requirement("negative-mode", mode=-1),),
        (_requirement("oversized-mode", mode=0o1000),),
        (_requirement("group-write", mode=0o720),),
        (_requirement("owner-incomplete", mode=0o600),),
    )
    for requirements in invalid_sets:
        with pytest.raises(RuntimeVolumeLayoutError):
            volume_layout._validated_requirements(requirements)


def test_runtime_volume_cli_has_one_read_only_and_one_confirmed_apply_path(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI 调度只允许无确认的只读检查或精确确认的初始化。"""

    observed: list[str] = []
    monkeypatch.setattr(
        volume_layout,
        "validate_deployment_root_layout",
        lambda *_args: observed.append("deployment"),
    )
    monkeypatch.setattr(
        volume_layout,
        "validate_runtime_volume_layout",
        lambda *_args: observed.append("runtime"),
    )
    monkeypatch.setattr(
        runtime_volume_locks,
        "validate_operation_lock_file",
        lambda *_args: observed.append("lock"),
    )
    monkeypatch.setattr(
        volume_layout,
        "initialize_runtime_volume_layout",
        lambda *_args: observed.append("initialize-runtime"),
    )
    monkeypatch.setattr(
        volume_layout,
        "initialize_operation_lock_file",
        lambda *_args: observed.append("initialize-lock"),
    )
    common = [
        "--source-root",
        "/fixture/PRIVATE_SENTINEL/source",
        "--instance-root",
        "/fixture/PRIVATE_SENTINEL/instance",
    ]

    with pytest.raises(SystemExit) as stopped:
        volume_layout.main([*common, "--app", "--confirm", volume_layout.APPLY_CONFIRMATION])
    assert stopped.value.code == 2
    assert observed == []
    output = capsys.readouterr()
    assert output.out == "" and output.err

    assert volume_layout.main(common) == 0
    assert observed == ["deployment", "runtime", "lock"]
    assert '"action": "validated"' in capsys.readouterr().out

    observed.clear()
    assert (
        volume_layout.main(
            [
                *common,
                "--apply",
                "--confirm",
                volume_layout.APPLY_CONFIRMATION,
            ]
        )
        == 0
    )
    assert observed == [
        "deployment",
        "initialize-runtime",
        "initialize-lock",
    ]
    assert '"action": "initialized"' in capsys.readouterr().out

    observed.clear()
    for arguments in (
        [*common, "--apply"],
        [*common, "--confirm", volume_layout.APPLY_CONFIRMATION],
    ):
        assert volume_layout.main(arguments) == 2
        assert observed == []
        captured = capsys.readouterr()
        assert '"success": false' in captured.err
        assert "PRIVATE_SENTINEL" not in captured.err

    monkeypatch.setattr(
        volume_layout,
        "validate_deployment_root_layout",
        lambda *_args: (_ for _ in ()).throw(
            RuntimeVolumeLayoutError("synthetic")
        ),
    )
    assert volume_layout.main(common) == 2
    assert "synthetic" in capsys.readouterr().err


def test_open_validated_runtime_directories_rechecks_every_binding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """运行目录上下文必须按父级顺序打开，并在退出前复核全部绑定。

    参数:
        tmp_path（Path）表示不触碰真实实例布局的合成根。
        monkeypatch（pytest.MonkeyPatch）表示注入跨平台文件描述符原语。
    """

    parent = _requirement("runtime")
    child = _requirement("runtime/cache")
    events: list[str] = []
    descriptors = iter((17, 18))
    chain = SimpleNamespace(
        target_fd=11,
        revalidate=lambda: events.append("revalidate-root"),
        close=lambda: events.append("close-root"),
    )
    monkeypatch.setattr(volume_layout, "require_posix_directory_fd_support", lambda: None)
    monkeypatch.setattr(
        volume_layout,
        "open_instance_root",
        lambda *_args, **_kwargs: chain,
    )
    monkeypatch.setattr(
        volume_layout,
        "open_child_directory",
        lambda *_args: next(descriptors),
    )
    monkeypatch.setattr(
        volume_layout,
        "validate_directory_binding",
        lambda binding: events.append(f"binding-{binding.descriptor}"),
    )
    monkeypatch.setattr(
        volume_layout,
        "_validate_requirement_fd",
        lambda descriptor, _requirement: events.append(f"directory-{descriptor}"),
    )
    monkeypatch.setattr(
        volume_layout,
        "validate_parent_directory_chain",
        lambda *_args, **_kwargs: events.append("validate-parent"),
    )
    monkeypatch.setattr(
        volume_layout,
        "validate_secure_directory_fd",
        lambda *_args, **_kwargs: events.append("validate-root"),
    )
    monkeypatch.setattr(
        volume_layout,
        "close_unique_fds",
        lambda descriptors_to_close: events.append(
            f"close-children-{','.join(str(item) for item in descriptors_to_close)}"
        ),
    )

    with volume_layout.open_validated_runtime_directories(
        tmp_path,
        requirements=(parent, child),
        instance_owner_uid=7,
        instance_owner_gid=8,
    ) as opened:
        assert opened == {
            PurePosixPath("."): 11,
            PurePosixPath("runtime"): 17,
            PurePosixPath("runtime/cache"): 18,
        }
        events.append("yield")

    assert events == [
        "binding-17",
        "directory-17",
        "binding-18",
        "directory-18",
        "yield",
        "revalidate-root",
        "validate-parent",
        "validate-root",
        "binding-17",
        "directory-17",
        "binding-18",
        "directory-18",
        "close-children-18,17",
        "close-root",
    ]


def test_open_validated_runtime_directories_rejects_unopened_parent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """即使调用边界被错误注入，未先打开父级的目录也必须失败关闭。

    参数:
        tmp_path（Path）表示合成实例根。
        monkeypatch（pytest.MonkeyPatch）表示注入越级合同以覆盖防御性分支。
    """

    closed: list[str] = []
    chain = SimpleNamespace(
        target_fd=11,
        close=lambda: closed.append("root"),
    )
    child = _requirement("runtime/cache")
    monkeypatch.setattr(volume_layout, "require_posix_directory_fd_support", lambda: None)
    monkeypatch.setattr(
        volume_layout,
        "_validated_requirements",
        lambda _requirements: (child,),
    )
    monkeypatch.setattr(
        volume_layout,
        "open_instance_root",
        lambda *_args, **_kwargs: chain,
    )
    monkeypatch.setattr(
        volume_layout,
        "close_unique_fds",
        lambda _descriptors: closed.append("children"),
    )

    with (
        pytest.raises(RuntimeVolumeLayoutError, match="父级尚未验证"),
        volume_layout.open_validated_runtime_directories(
            tmp_path,
            requirements=(child,),
        ),
    ):
        raise AssertionError("越级合同不得进入运行目录上下文")

    assert closed == ["children", "root"]


def test_runtime_volume_initializer_covers_existing_and_new_directories(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """初始化应验证既有目录，并仅为缺失目录执行创建、owner、mode 与父级同步。

    参数:
        tmp_path（Path）表示合成实例根。
        monkeypatch（pytest.MonkeyPatch）表示注入跨平台目录描述符原语。
    """

    parent = _requirement("runtime", uid=7, gid=8)
    events: list[str] = []
    chain = SimpleNamespace(
        target_fd=11,
        revalidate=lambda: events.append("revalidate-root"),
        close=lambda: events.append("close-root"),
    )
    open_attempts = iter((FileNotFoundError("missing"), 17))

    def open_child(*_args: object) -> int:
        """首次报告目录缺失，创建后返回已打开描述符。"""

        outcome = next(open_attempts)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(volume_layout, "_require_runtime_volume_initialization_support", lambda: None)
    monkeypatch.setattr(volume_layout, "effective_uid", lambda: 0)
    monkeypatch.setattr(
        volume_layout,
        "open_instance_root",
        lambda *_args, **_kwargs: chain,
    )
    monkeypatch.setattr(volume_layout, "open_child_directory", open_child)
    monkeypatch.setattr(
        os,
        "mkdir",
        lambda name, mode, **_kwargs: events.append(f"mkdir-{name}-{mode:o}"),
    )
    monkeypatch.setattr(
        volume_layout,
        "_change_fd_owner",
        lambda descriptor, uid, gid: events.append(f"owner-{descriptor}-{uid}-{gid}"),
    )
    monkeypatch.setattr(
        volume_layout,
        "_change_fd_mode",
        lambda descriptor, mode: events.append(f"mode-{descriptor}-{mode:o}"),
    )
    monkeypatch.setattr(
        os,
        "fsync",
        lambda descriptor: events.append(f"fsync-{descriptor}"),
    )
    monkeypatch.setattr(
        volume_layout,
        "_validate_requirement_fd",
        lambda descriptor, _requirement: events.append(f"directory-{descriptor}"),
    )
    monkeypatch.setattr(
        volume_layout,
        "validate_directory_binding",
        lambda binding: events.append(f"binding-{binding.descriptor}"),
    )
    monkeypatch.setattr(
        volume_layout,
        "validate_parent_directory_chain",
        lambda *_args, **_kwargs: events.append("validate-parent"),
    )
    monkeypatch.setattr(
        volume_layout,
        "validate_secure_directory_fd",
        lambda *_args, **_kwargs: events.append("validate-root"),
    )
    monkeypatch.setattr(
        volume_layout,
        "close_unique_fds",
        lambda descriptors: events.append(
            f"close-children-{','.join(str(item) for item in descriptors)}"
        ),
    )

    volume_layout.initialize_runtime_volume_layout(
        tmp_path,
        requirements=(parent,),
        instance_owner_uid=7,
        instance_owner_gid=8,
    )

    assert events == [
        "mkdir-runtime-700",
        "owner-17-7-8",
        "mode-17-700",
        "fsync-11",
        "directory-17",
        "revalidate-root",
        "validate-parent",
        "validate-root",
        "binding-17",
        "directory-17",
        "close-children-17",
        "close-root",
    ]


def test_runtime_volume_initializer_rejects_non_root_and_unopened_parent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """生产初始化强制 root，防御性边界仍拒绝父级未打开的合同。

    参数:
        tmp_path（Path）表示合成实例根。
        monkeypatch（pytest.MonkeyPatch）表示注入身份和越级合同。
    """

    monkeypatch.setattr(volume_layout, "_require_runtime_volume_initialization_support", lambda: None)
    monkeypatch.setattr(volume_layout, "effective_uid", lambda: 7)
    with pytest.raises(RuntimeVolumeLayoutError, match="必须由 root"):
        volume_layout.initialize_runtime_volume_layout(tmp_path)

    child = _requirement("runtime/cache")
    closed: list[str] = []
    chain = SimpleNamespace(
        target_fd=11,
        close=lambda: closed.append("root"),
    )
    monkeypatch.setattr(volume_layout, "effective_uid", lambda: 0)
    monkeypatch.setattr(
        volume_layout,
        "_validated_requirements",
        lambda _requirements: (child,),
    )
    monkeypatch.setattr(
        volume_layout,
        "open_instance_root",
        lambda *_args, **_kwargs: chain,
    )
    monkeypatch.setattr(
        volume_layout,
        "close_unique_fds",
        lambda _descriptors: closed.append("children"),
    )
    with pytest.raises(RuntimeVolumeLayoutError, match="父级顺序非法"):
        volume_layout.initialize_runtime_volume_layout(
            tmp_path,
            requirements=(child,),
        )

    assert closed == ["children", "root"]
