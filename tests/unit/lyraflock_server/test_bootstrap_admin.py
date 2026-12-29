"""真实 PostgreSQL 首次管理员随机凭据的待交付、重试及防覆盖状态。"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from app.composition.workbench.installation import WorkbenchInstallation
from app.infrastructure.postgres import PostgresDatabase
from business_workbench.accounts import hash_password
from deploy.workbench_host.bootstrap_admin import _bootstrap_locked, _write_pending
from lyraflock_server.native import application_database
from lyraflock_server.native.application_database import open_account_store
from tests.unit.lyraflock_server.installation_support import postgres_installation_for

pytestmark = [pytest.mark.platform_linux, pytest.mark.integration, pytest.mark.anyio,
              pytest.mark.skipif(sys.platform != "linux", reason="独占文件与目录同步需要 Linux")]
_ORIGIN = "https://workbench.example:8443"


@pytest.fixture
def installation(
    tmp_path: Path, postgres_identity_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch,
) -> WorkbenchInstallation:
    """只替换 Secret 定位为已登记测试 profile，保持实际池启动、身份和 Schema 校验。"""
    selected = postgres_installation_for(tmp_path, postgres_identity_database)
    (selected.data_root / "state").mkdir(parents=True, mode=0o700)

    def database(bound: WorkbenchInstallation, domain: str) -> PostgresDatabase:
        assert bound is selected and domain == "wb_identity"
        return PostgresDatabase(postgres_identity_database.profile)

    monkeypatch.setattr(application_database, "runtime_database", database)
    return selected


async def _bootstrap(installation: WorkbenchInstallation, *, username: str = "admin") -> None:
    await _bootstrap_locked(
        installation, admin_username=username, public_origin=_ORIGIN, owner_uid=os.geteuid(),
        organization_context_ref="fixture-org", department_ref="fixture-dept",
    )


async def test_bootstrap_retries_same_secret_and_never_overwrites_account(
    installation: WorkbenchInstallation,
) -> None:
    """交付前重试沿用同一凭据；改密或交付完成后不生成新的管理员密码。"""
    pending = installation.data_root / "workbench-credentials.json"
    await _bootstrap(installation, username="开发管理员")
    original = pending.read_bytes()
    credential = json.loads(original)
    async with open_account_store(installation) as store:
        assert await store.matches_initial_credentials(
            "开发管理员", credential["password"], organization_context_ref="fixture-org", department_ref="fixture-dept"
        )
    await _bootstrap(installation, username="开发管理员")
    assert pending.read_bytes() == original
    async with open_account_store(installation) as store:
        account = await store.account_by_username("开发管理员")
        await store.replace_password(hash_password("synthetic replacement password"), account_ref=account.account_ref)
    with pytest.raises(ValueError, match="workbench_bootstrap_account_mismatch"):
        await _bootstrap(installation, username="开发管理员")
    assert pending.read_bytes() == original
    pending.unlink()
    with pytest.raises(ValueError, match="workbench_bootstrap_account_exists"):
        await _bootstrap(installation, username="开发管理员")
    assert not pending.exists()


async def test_bootstrap_resumes_after_secret_was_synced_before_account_commit(
    installation: WorkbenchInstallation,
) -> None:
    """数据库写入前中断时，已落盘凭据可用于补建原账户且不重新抽签。"""
    pending = installation.data_root / "workbench-credentials.json"
    password = "synthetic interrupted bootstrap password"
    _write_pending(pending, username="admin", password=password, public_origin=_ORIGIN)
    original = pending.read_bytes()
    await _bootstrap(installation)
    assert pending.read_bytes() == original
    async with open_account_store(installation) as store:
        assert await store.matches_initial_credentials(
            "admin", password, organization_context_ref="fixture-org", department_ref="fixture-dept"
        )
    with pytest.raises(ValueError, match="workbench_bootstrap_pending_identity_mismatch"):
        await _bootstrap(installation, username="another")


@pytest.mark.parametrize("publication", ("partial", "hardlink"))
async def test_bootstrap_recovers_interrupted_pending_publication_without_truncated_final_file(
    installation: WorkbenchInstallation, publication: str,
) -> None:
    """未发布残片在空账户下重试；已发布双链接复用原随机密码并恢复单链接。"""
    pending = installation.data_root / "workbench-credentials.json"
    temporary = installation.data_root / ".workbench-credentials.json.tmp"
    credential = {"username": "admin", "password": "original interrupted password", "url": _ORIGIN}
    if publication == "partial":
        temporary.write_bytes(b'{"username":"unfinished"')
    else:
        temporary.write_text(json.dumps(credential) + "\n", encoding="utf-8")
        os.link(temporary, pending)
    temporary.chmod(0o600)
    await _bootstrap(installation)
    assert not temporary.exists()
    actual = json.loads(pending.read_bytes())
    assert actual["username"] == "admin" and pending.stat().st_nlink == 1
    if publication == "hardlink":
        assert actual == credential
    async with open_account_store(installation) as store:
        assert await store.matches_initial_credentials(
            "admin", actual["password"], organization_context_ref="fixture-org", department_ref="fixture-dept"
        )


def test_pending_publication_never_overwrites_existing_credentials(tmp_path: Path) -> None:
    """发布目标已存在时不能覆盖原字节，也不遗留第二份随机密码。"""
    pending = tmp_path / "workbench-credentials.json"
    pending.write_bytes(b"existing credentials")
    with pytest.raises(FileExistsError):
        _write_pending(pending, username="admin", password="synthetic new password", public_origin=_ORIGIN)
    assert pending.read_bytes() == b"existing credentials"
    assert not (tmp_path / ".workbench-credentials.json.tmp").exists()
