"""受管启动前核验现有PG账号；失败和成功都不安装表或修改身份数据。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

from app.infrastructure.postgres import PostgresDatabase, PostgresError
from business_workbench.account_contracts import workbench_username_valid_v1
from business_workbench.accounts import AccountError, AccountStore
from deploy.workbench_host import admin_readiness
from lyraflock_server.native import application_database
from tests.unit.lyraflock_server.installation_support import postgres_installation_for


@pytest.mark.parametrize(
    ("failure", "expected_reason"),
    [
        (AccountError("account_not_initialized", 409), "workbench_admin_not_initialized"),
        (PostgresError("private database detail"), "workbench_admin_readiness_unavailable"),
        (PermissionError("private path"), "workbench_admin_readiness_unavailable"),
        (ValueError("private installation detail"), "workbench_admin_readiness_unavailable"),
    ],
)
def test_admin_readiness_reports_absence_only_after_successful_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: Exception,
    expected_reason: str,
) -> None:
    """管理员确实缺席与账户库、权限、绑定读取失败分别报告，不输出底层私密细节。"""
    async def unavailable(*, installation_file: Path) -> None:
        raise failure

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "geteuid", lambda: 10001, raising=False)
    monkeypatch.setattr(admin_readiness, "require_initialized_admin", unavailable)
    assert admin_readiness.main(installation_file=tmp_path / "installation.json") == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert json.loads(output.err) == {"reason": expected_reason}


@pytest.mark.integration
def test_admin_readiness_requires_current_initialized_account_without_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    postgres_identity_database: PostgresDatabase,
    postgres_admin_database: PostgresDatabase,
) -> None:
    """显式实例的空账号域、有效管理员和被污染登记均走真实PG；核对不会修复污染。"""
    installation = postgres_installation_for(tmp_path, postgres_identity_database)
    monkeypatch.setattr(admin_readiness, "load_bound_installation", lambda path: installation)
    # 配置读取边界另由宿主安全测试覆盖，此处仅把已登记测试身份交给正式数据库生命周期。
    monkeypatch.setattr(application_database, "runtime_database", lambda selected, domain: postgres_identity_database)

    async def scenario() -> None:
        with pytest.raises(AccountError, match="account_not_initialized"):
            await admin_readiness.require_initialized_admin(installation_file=installation.installation_path)
        await postgres_identity_database.astart()
        try:
            store = AccountStore(postgres_identity_database)
            await store.astart()
            await store.initialize("fixture-admin", "synthetic first installation password",
                                   organization_context_ref="fixture-org", department_ref="fixture-dept")
            async with postgres_identity_database.transaction() as transaction:
                before = await transaction.fetch_all("SELECT * FROM account")
        finally:
            await postgres_identity_database.aclose()
        await admin_readiness.require_initialized_admin(installation_file=installation.installation_path)
        await postgres_admin_database.astart()
        try:
            async with postgres_admin_database.transaction() as transaction:
                assert await transaction.fetch_all("SELECT * FROM wb_identity.account") == before
                await transaction.execute(
                    "UPDATE app_ops.schema_versions SET schema_version=999 WHERE domain='wb_identity'")
            with pytest.raises(PostgresError):
                await admin_readiness.require_initialized_admin(installation_file=installation.installation_path)
            async with postgres_admin_database.transaction() as transaction:
                assert await transaction.fetch_all("SELECT * FROM wb_identity.account") == before
                assert (await transaction.fetch_one(
                    "SELECT schema_version FROM app_ops.schema_versions WHERE domain='wb_identity'"
                )) == {"schema_version": 999}
        finally:
            await postgres_admin_database.aclose()

    asyncio.run(scenario())
    assert not installation.data_root.exists()


@pytest.mark.parametrize("value", ["", " x", "x ", "a" * 65, "a\n", None])
def test_host_username_contract_rejects_invalid_input(value: object) -> None:
    assert not workbench_username_valid_v1(value)
