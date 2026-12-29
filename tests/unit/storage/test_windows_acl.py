"""Windows 备份密钥 DACL 的纯策略与真实文件权限验证。"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from app.filesystem.windows_acl import (
    WindowsAclRule,
    WindowsAclSnapshot,
    WindowsAclValidationError,
    validate_windows_private_acl_snapshot,
    validate_windows_private_file_acl,
)
from app.infrastructure.storage.errors import StorageBackupConfigurationError
from app.infrastructure.storage.keys import load_backup_key

_CURRENT_SID = "S-1-5-21-1000"
pytestmark = pytest.mark.platform_windows


def _snapshot(
    *,
    owner_sid: str = _CURRENT_SID,
    protected: bool = True,
    rules: tuple[WindowsAclRule, ...] | None = None,
) -> WindowsAclSnapshot:
    """构造最小权限或定向异常的 ACL 策略快照。

    参数:
        owner_sid（str）表示ACL 快照声明的 Windows 所有者 SID。
        protected（bool）表示ACL 是否关闭继承并处于受保护状态。
        rules（tuple[WindowsAclRule, ...] | None）表示ACL 快照中的显式访问规则；为空时使用当前用户最小权限规则。

    返回:
        WindowsAclSnapshot: 构造最小权限或定向异常的 ACL 策略快照。
    """

    active_rules = rules or (
        WindowsAclRule(_CURRENT_SID, "Allow", 1, False),
        WindowsAclRule("S-1-5-18", "Allow", 2_032_127, False),
        WindowsAclRule("S-1-5-32-544", "Allow", 2_032_127, False),
    )
    return WindowsAclSnapshot(
        owner_sid=owner_sid,
        current_user_sid=_CURRENT_SID,
        inheritance_protected=protected,
        rules=active_rules,
    )


def test_windows_private_acl_accepts_only_user_and_privileged_system_trustees() -> None:
    """关闭继承后仅当前用户、LocalSystem 和管理员的 Allow 规则应通过。"""

    validate_windows_private_acl_snapshot(_snapshot())


@pytest.mark.parametrize(
    "snapshot, message",
    (
        (_snapshot(protected=False), "关闭继承"),
        (_snapshot(owner_sid="S-1-5-21-2000"), "owner"),
        (
            _snapshot(
                rules=(
                    WindowsAclRule(_CURRENT_SID, "Allow", 1, False),
                    WindowsAclRule("S-1-1-0", "Allow", 1, False),
                )
            ),
            "额外主体",
        ),
        (_snapshot(rules=(WindowsAclRule(_CURRENT_SID, "Deny", 1, False),)), "当前服务用户"),
    ),
)
def test_windows_private_acl_rejects_inheritance_owner_broad_access_and_missing_user(
    snapshot: WindowsAclSnapshot,
    message: str,
) -> None:
    """继承、异常 owner、Everyone Allow 和缺少当前用户 Allow 都必须失败关闭。"""

    with pytest.raises(WindowsAclValidationError, match=message):
        validate_windows_private_acl_snapshot(snapshot)


def test_windows_private_acl_ignores_deny_and_zero_right_rules_for_other_trustees() -> None:
    """其他主体的 Deny 或零权限占位不扩大可读面，不应误判为开放。"""

    validate_windows_private_acl_snapshot(
        _snapshot(
            rules=(
                WindowsAclRule(_CURRENT_SID, "Allow", 1, False),
                WindowsAclRule("S-1-1-0", "Deny", 1, False),
                WindowsAclRule("S-1-5-11", "Allow", 0, False),
            )
        )
    )


@pytest.mark.skipif(os.name != "nt", reason="原生 ACL 查询需要 Windows")
def test_windows_acl_query_fails_closed_without_exposing_native_error(tmp_path: Path) -> None:
    """不存在的目标必须返回固定异常，不能把原生错误和私密路径串入异常链。"""

    with pytest.raises(WindowsAclValidationError, match="无法读取备份密钥 Windows ACL") as captured:
        validate_windows_private_file_acl(tmp_path / "private-target.key")
    assert "private-target" not in str(captured.value)
    assert captured.value.__cause__ is None
    assert captured.value.__suppress_context__


@pytest.mark.skipif(os.name != "nt", reason="原生 ACL 查询需要 Windows")
def test_windows_acl_query_does_not_replace_a_denied_thread_token_with_process_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """拒绝访问线程令牌时必须失败关闭，不得转用权限更高的进程身份。"""

    import pywintypes
    import win32security
    import winerror

    def deny_thread_token(*_args: object) -> None:
        """模拟当前有效线程令牌无法查询。"""
        raise pywintypes.error(winerror.ERROR_ACCESS_DENIED, "OpenThreadToken", "private identity")

    def forbid_process_token(*_args: object) -> None:
        """身份查询失败不允许改查进程令牌。"""
        pytest.fail("线程令牌拒绝访问后不得降级到进程令牌")

    monkeypatch.setattr(win32security, "OpenThreadToken", deny_thread_token)
    monkeypatch.setattr(win32security, "OpenProcessToken", forbid_process_token)
    with pytest.raises(WindowsAclValidationError, match="无法读取") as captured:
        validate_windows_private_file_acl(tmp_path / "private-target.key")
    assert "private identity" not in str(captured.value)
    assert captured.value.__suppress_context__


@pytest.mark.skipif(os.name != "nt", reason="原生 ACL 查询需要 Windows")
@pytest.mark.parametrize("raw", (None, (), ((0, 0), 1), ((0, 0), True, None), ((0, False), 1, None),
                                 ((5, 0), 1, None), ((9, 0), 1, None)),
                         ids=("missing", "empty", "short", "boolean-rights", "boolean-flags", "object", "callback"))
def test_windows_acl_rejects_unrecognized_native_aces(raw: object) -> None:
    """未知和不完整 ACE 不得在私密权限裁决中被静默丢弃。"""

    from app.filesystem.windows_acl import _parse_native_acl_rule

    with pytest.raises(ValueError, match="ACE"):
        _parse_native_acl_rule(raw)


@pytest.mark.skipif(os.name != "nt", reason="原生 ACL 查询需要 Windows")
@pytest.mark.parametrize("null_dacl", (False, True), ids=("empty-dacl", "null-dacl"))
def test_windows_acl_rejects_empty_and_null_dacl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, null_dacl: bool,
) -> None:
    """空 DACL 缺少当前用户授权，NULL DACL 无限制授权，两种边界都必须拒绝。"""

    import win32security

    from app.filesystem.windows_acl import _query_windows_acl

    target = tmp_path / "private-target.key"
    target.write_bytes(b"permission probe")
    current_sid = _query_windows_acl(target).current_user_sid
    descriptor = win32security.SECURITY_DESCRIPTOR()
    descriptor.SetSecurityDescriptorOwner(win32security.ConvertStringSidToSid(current_sid), False)
    if not null_dacl:
        descriptor.SetSecurityDescriptorDacl(True, win32security.ACL(), False)
    descriptor.SetSecurityDescriptorControl(win32security.SE_DACL_PROTECTED, win32security.SE_DACL_PROTECTED)
    monkeypatch.setattr(win32security, "GetNamedSecurityInfo", lambda *_args: descriptor)
    with pytest.raises(WindowsAclValidationError, match="无法读取" if null_dacl else "当前服务用户"):
        validate_windows_private_file_acl(target)


@pytest.mark.skipif(os.name != "nt", reason="线程有效身份验证需要 Windows")
def test_windows_acl_queries_the_current_impersonation_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实线程模拟期间必须读取线程令牌，不能无条件使用进程用户。"""

    import win32api
    import win32con
    import win32security

    from app.filesystem.windows_acl import _query_windows_acl

    target = tmp_path / "identity-only.key"
    target.write_bytes(b"identity probe")
    process_token = win32security.OpenProcessToken(
        win32api.GetCurrentProcess(), win32con.TOKEN_QUERY | win32con.TOKEN_DUPLICATE,
    )
    try:
        thread_token = win32security.DuplicateToken(process_token, win32security.SecurityImpersonation)
    finally:
        win32api.CloseHandle(process_token)

    def forbid_process_token(*_args: object) -> None:
        """真实线程令牌可用时禁止读取进程令牌。"""
        pytest.fail("模拟线程必须使用有效线程身份")

    try:
        win32security.SetThreadToken(win32api.GetCurrentThread(), thread_token)
        monkeypatch.setattr(win32security, "OpenProcessToken", forbid_process_token)
        expected_sid = win32security.ConvertSidToStringSid(
            win32security.GetTokenInformation(thread_token, win32security.TokenUser)[0],
        )
        assert _query_windows_acl(target).current_user_sid == expected_sid
    finally:
        win32security.RevertToSelf()
        win32api.CloseHandle(thread_token)


@pytest.mark.platform_windows
@pytest.mark.skipif(os.name != "nt", reason="真实 DACL 验证需要 Windows 文件权限接口")
def test_windows_load_backup_key_accepts_private_dacl_and_rejects_everyone_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """以 ACL 读取的固定命令形状设置真实私密 DACL，并验证 Everyone 读取被阻断。"""

    key_file = tmp_path / "storage-backup.key"
    key_file.write_bytes(b"k" * 32)
    private_acl_script = r"""
$ErrorActionPreference = 'Stop'
$target = [Environment]::GetEnvironmentVariable('LYRAFLOCK_TEST_PRIVATE_ACL_TARGET')
if ([string]::IsNullOrWhiteSpace($target)) { throw 'missing target' }
$identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
$acl = [System.Security.AccessControl.FileSecurity]::new()
$acl.SetOwner($identity.User)
$acl.SetAccessRuleProtection($true, $false)
$rule = [System.Security.AccessControl.FileSystemAccessRule]::new(
    $identity.User,
    [System.Security.AccessControl.FileSystemRights]::FullControl,
    [System.Security.AccessControl.AccessControlType]::Allow
)
$acl.AddAccessRule($rule)
[System.IO.File]::SetAccessControl($target, $acl)
"""
    private_acl_environment = os.environ.copy()
    private_acl_environment["LYRAFLOCK_TEST_PRIVATE_ACL_TARGET"] = str(key_file)
    private_acl = subprocess.run(
        [
            "powershell.exe",
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            private_acl_script,
        ],
        check=False,
        capture_output=True,
        env=private_acl_environment,
        timeout=15,
    )
    assert private_acl.returncode == 0
    def forbid_subprocess(*_args: object, **_kwargs: object) -> None:
        """文件读取与 ACL 校验必须在当前进程完成，不能再次启动 PowerShell。"""
        pytest.fail("原生 ACL 查询不得启动子进程")

    with monkeypatch.context() as native_boundary:
        native_boundary.setattr(subprocess, "run", forbid_subprocess)
        assert load_backup_key(key_file) == b"k" * 32

    broad_acl = subprocess.run(
        ["icacls.exe", str(key_file), "/grant", "*S-1-1-0:(R)"],
        check=False,
        capture_output=True,
        timeout=5,
    )
    assert broad_acl.returncode == 0
    with pytest.raises(StorageBackupConfigurationError, match="文件身份或权限不符"):
        load_backup_key(key_file)
