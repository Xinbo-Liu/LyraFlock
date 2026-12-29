"""验证当前撤权账本的认证、谱系绑定和不可覆盖初始化。"""

import os
import stat
from dataclasses import replace
from pathlib import Path

import pytest

from app.filesystem.atomic_publish import AtomicFilePublishError
from app.infrastructure.storage.errors import StorageBackupError, StorageBackupIntegrityError
from app.infrastructure.storage.recovery.revocation_ledger import (
    RevocationFacts,
    read_revocation_facts,
    write_revocation_facts,
)
from tests.unit.host_runtime.knowledge_base.governance._application_deletion_result_test_support import _binding


@pytest.mark.parametrize("mask", [
    0o077,
    pytest.param(0o777, marks=pytest.mark.skipif(os.name != "posix", reason="需要真实 POSIX umask")),
])
def test_ledger_preserves_original_binding_and_rejects_other_lineage(tmp_path: Path, mask: int) -> None:
    path, key = tmp_path / "revocations.aesgcm", b"k" * 32
    facts = RevocationFacts("database-test", "generation-test", 1, (_binding(),))
    previous = os.umask(mask)
    try:
        write_revocation_facts(path, key, facts, initialize=True)
    finally:
        os.umask(previous)
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert read_revocation_facts(
        path, key, database_id=facts.database_id, storage_generation=facts.storage_generation,
    ) == facts
    with pytest.raises(StorageBackupIntegrityError):
        read_revocation_facts(path, key, database_id="another-database", storage_generation=facts.storage_generation)
    with pytest.raises(AtomicFilePublishError):
        write_revocation_facts(path, key, replace(facts, revision=0, entries=()), initialize=True)


def test_authenticated_ledger_rejects_tampering_and_missing_file(tmp_path: Path) -> None:
    path, key = tmp_path / "revocations.aesgcm", b"k" * 32
    facts = RevocationFacts("database-test", "generation-test", 0, ())
    with pytest.raises(StorageBackupError):
        read_revocation_facts(path, key, database_id=facts.database_id, storage_generation=facts.storage_generation)
    write_revocation_facts(path, key, facts, initialize=True)
    raw = path.read_bytes()
    path.write_bytes(raw[:-1] + bytes((raw[-1] ^ 1,)))
    with pytest.raises(StorageBackupIntegrityError):
        read_revocation_facts(path, key, database_id=facts.database_id, storage_generation=facts.storage_generation)
