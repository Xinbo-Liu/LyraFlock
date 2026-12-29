"""本机账户命令不依赖Web与聊天文件；身份恢复仍使用真实PG账号事务。"""

from __future__ import annotations

import asyncio
import getpass
import io
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from agent_contracts.deployment.application_data import ApplicationDataLayout
from app.infrastructure.postgres import PostgresDatabase
from business_workbench.accounts import AccountError, AccountStore, verify_password
from lyraflock_server.native import __main__ as command
from lyraflock_server.native import application_database
from tests.unit.lyraflock_server.installation_support import installation_for, postgres_installation_for

pytestmark = [pytest.mark.integration, pytest.mark.platform_linux,
              pytest.mark.skipif(sys.platform != "linux", reason="工作台账户命令限定 Linux")]
_PASSWORD = "synthetic command password long enough"
_COMMAND = r'''
import importlib.abc
import json
import sys
assert sys.flags.no_site
sys.path[:0] = json.loads(sys.argv[1])
class NoWeb(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname in {"deploy", "scripts", "uvicorn", "business_workbench.application",
                        "business_workbench.upload_routes",
                        "business_workbench.uploads", "app.composition.runtime"}:
            raise ModuleNotFoundError("web_dependency_reached:" + fullname)
sys.meta_path.insert(0, NoWeb())
from lyraflock_server.native import __main__ as command
sys.argv = ["lyraflock_server", *json.loads(sys.argv[2])]
raise SystemExit(command.main())
'''


def _invoke(arguments: list[str]) -> subprocess.CompletedProcess[str]:
    """独立解释器禁止加载服务依赖；真实配置权限和有效UID均不替换。"""
    return subprocess.run(
        [sys.executable, "-B", "-S", "-c", _COMMAND, json.dumps(sys.path), json.dumps(arguments)],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10, check=False,
    )


@pytest.fixture
def command_root() -> Iterator[Path]:
    """使用受信root父目录测试真实固定安装路径，不把/tmp放宽为产品可信根。"""
    if os.geteuid() != 0:
        pytest.skip("真实 root 祖先链和入口身份需要 root 进程")
    with tempfile.TemporaryDirectory(prefix="lyraflock-account-command-", dir="/run") as directory:
        yield Path(directory)


def _installation(root: Path) -> tuple[Path, ApplicationDataLayout]:
    installation = installation_for(root)
    path = installation.installation_path
    path.parent.mkdir(parents=True)
    path.write_text(installation.model_dump_json(), encoding="utf-8")
    path.chmod(0o644)
    return path, ApplicationDataLayout.from_root(installation.data_root)


@pytest.mark.requires_root
def test_show_config_is_read_only_and_independent_of_service_assets(command_root: Path) -> None:
    path, layout = _installation(command_root)
    result = _invoke(["--config", str(path), "show-config"])
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["knowledge_instance_resources"] is not None
    assert not layout.root.exists()


@pytest.mark.requires_root
@pytest.mark.parametrize("action", ["reset-password", "serve"])
def test_root_is_rejected_before_service_imports_or_state_writes(command_root: Path, action: str) -> None:
    assert os.geteuid() == 0, "本合同需要真实root入口，不能伪造有效UID"
    path, layout = _installation(command_root)
    result = _invoke(["--config", str(path), action])
    assert result.returncode != 0
    if action == "serve":
        assert json.loads(result.stderr)["causes"][0]["exception_type"] == "ValueError"
    else:
        assert "专用非 root 用户" in result.stderr
    assert "web_dependency_reached" not in result.stderr and not layout.root.exists()


def test_local_password_recovery_is_independent_of_chat_state(
    tmp_path: Path, postgres_identity_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """备份密钥缺失、有效或悬空时均可重置账号密码，原会话撤销且密钥状态保持。"""
    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(getpass, "getpass", lambda prompt: _PASSWORD)
    monkeypatch.setattr(application_database, "runtime_database", lambda selected, domain: postgres_identity_database)
    original_key = bytes(range(32))
    revoked: set[str] = set()

    async def check_reset(backup: str) -> None:
        installation = postgres_installation_for(tmp_path / backup, postgres_identity_database)
        layout = ApplicationDataLayout.from_root(installation.data_root)
        layout.durable_state_root.mkdir(parents=True)
        if backup == "valid":
            layout.backup_key_file.write_bytes(original_key)
            layout.backup_key_file.chmod(0o600)
        elif backup == "dangling":
            layout.backup_key_file.symlink_to(tmp_path / "missing-chat-key")
        account_ref, username = f"account-{backup}", f"admin-{backup}"
        monkeypatch.setattr(sys, "stdin", Terminal(username + "\n"))

        async with postgres_identity_database as database:
            store = AccountStore(database)
            await store.astart()
            async with database.transaction() as transaction:
                await transaction.execute(
                    "INSERT INTO account VALUES(%s,%s,'fixture-org','fixture-dept','platform_admin',1,%s,%s,1,1,0,0)",
                    (account_ref, username, f"space-{backup}", "old-unused-hash"))
            _, session = await store.issue_session(account_ref, 1, 1)

        await command._reset_password(installation)
        revoked.add(session.session_ref)
        async with postgres_identity_database as database, database.transaction() as transaction:
            row = await transaction.fetch_one("SELECT * FROM account WHERE account_ref=%s", (account_ref,))
            assert row is not None and row["account_ref"] == session.account_ref
            assert row["authorization_space_ref"] == session.authorization_space_ref
            assert row["credential_revision"] == 2 and verify_password(_PASSWORD, row["password_hash"])
            assert await transaction.fetch_one("SELECT COUNT(*) AS total FROM session") == {"total": 0}
            records = await transaction.fetch_all("SELECT session_ref FROM session_revocation")
            assert {record["session_ref"] for record in records} == revoked

        if backup == "valid":
            assert layout.backup_key_file.read_bytes() == original_key
        elif backup == "dangling":
            assert layout.backup_key_file.is_symlink() and not layout.backup_key_file.exists()
        else:
            assert not layout.backup_key_file.exists()

    for backup in ("absent", "valid", "dangling"):
        asyncio.run(check_reset(backup))


def test_account_password_reset_still_requires_interactive_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """管道在载入Secret或创建池前拒绝，不能把无输入误解释为空密码恢复。"""
    installation = installation_for(tmp_path)
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    with pytest.raises(AccountError, match="interactive_terminal_required"):
        asyncio.run(command._reset_password(installation))
    assert not installation.data_root.exists()
