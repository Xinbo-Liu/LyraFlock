"""Linux root 发布与应用身份更新私密账本的真实权限边界。"""

import os
import sys
import tempfile
import traceback
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from agent_contracts.deployment.runtime_layout import RUNTIME_GID, RUNTIME_UID
from app.infrastructure.storage.recovery.contracts import StorageLineage, TombstoneLedgerData
from app.infrastructure.storage.recovery.tombstone_ledger import (
    exclusive_tombstone_ledger_update,
    read_tombstone_ledger,
    write_tombstone_ledger,
)

pytestmark = [
    pytest.mark.requires_root,
    pytest.mark.platform_linux,
    pytest.mark.skipif(sys.platform != "linux" or os.geteuid() != 0, reason="需要 Linux root"),
]


def test_root_publication_and_application_share_one_private_deletion_ledger() -> None:
    """以正式运行身份核验 0600 账本的真实读取、排他更新和属主保留。"""
    now = datetime.now(UTC)
    binding: StorageLineage = {"database_id": "database", "storage_generation": "generation"}
    data = TombstoneLedgerData(now, now, (), **binding)
    updated = replace(data, updated_at=now + timedelta(seconds=1))
    key = b"k" * 32
    with tempfile.TemporaryDirectory(prefix="lyraflock-ledger-owner-", dir="/run") as value:
        root = Path(value)
        root.chmod(0o755)
        directory = root / "private"
        directory.mkdir(mode=0o700)
        os.chown(directory, RUNTIME_UID, RUNTIME_GID)
        ledger = directory / "deletions.aesgcm"
        write_tombstone_ledger(ledger, key, data, replace_existing=False, expected_owner_uid=RUNTIME_UID)
        assert (ledger.stat().st_uid, ledger.stat().st_gid) == (RUNTIME_UID, RUNTIME_GID)
        assert ledger.stat().st_mode & 0o777 == 0o600
        child = os.fork()
        if child == 0:
            try:
                os.setgroups([])
                os.setgid(RUNTIME_GID)
                os.setuid(RUNTIME_UID)
                with exclusive_tombstone_ledger_update(ledger) as actual:
                    assert read_tombstone_ledger(actual, key, **binding) == data
                    write_tombstone_ledger(actual, key, updated, replace_existing=True)
            except BaseException:
                traceback.print_exc()
                os._exit(1)
            os._exit(0)
        assert os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == 0
        with exclusive_tombstone_ledger_update(ledger, expected_owner_uid=RUNTIME_UID) as actual:
            assert read_tombstone_ledger(actual, key, **binding) == updated
            assert (actual.stat().st_uid, actual.stat().st_gid) == (RUNTIME_UID, RUNTIME_GID)
            assert actual.stat().st_mode & 0o777 == 0o600
