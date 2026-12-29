"""存储备份、墓碑和通用本地路径边界的篡改与失败关闭测试。"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import struct
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, Never

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

import app.filesystem.private_files as private_files
import app.infrastructure.storage.recovery.revocation_ledger as revocation_ledger
import app.infrastructure.storage.recovery.tombstone_ledger as tombstone_ledger
import host_filesystem.path_safety as path_safety
from app.infrastructure.storage import recovery
from app.infrastructure.storage.errors import (
    StorageBackupConfigurationError,
    StorageBackupIntegrityError,
)
from app.infrastructure.storage.keys import load_backup_key
from app.infrastructure.storage.postgres_backup import PostgresBackupError
from app.infrastructure.storage.postgres_backup import archive as pg_archive
from app.infrastructure.storage.recovery.contracts import StorageLineage
from host_filesystem.file_identity import same_file_snapshot_v1
from tests.business_audit_test_support import (
    WorkbenchConversationOwner,
)

pytestmark = pytest.mark.usefixtures("prevalidated_windows_private_acl")

_OWNER = WorkbenchConversationOwner("principal_storage_boundary")
_OTHER_OWNER = WorkbenchConversationOwner("principal_storage_other")
_KEY = b"k" * 32
_BINDING: StorageLineage = {"database_id": "database", "storage_generation": "generation"}
_FIXED_TIME = datetime(2026, 7, 1, 12, 0, tzinfo=UTC)
_TEST_LEDGER_HEADER = struct.Struct(">8sBBH12sQ32s")


class _OsProxy:
    """仅替换目标模块平台属性的代理，避免改写 pathlib 依赖的全局 ``os.name``。"""

    def __init__(self, *, name: str, overrides: dict[str, object] | None = None) -> None:
        """保存目标平台名称及只对目标模块生效的属性覆盖。

        参数:
            name（str）表示平台名称或待代理读取的 os 属性名。
            overrides（dict[str, object] | None）表示优先于真实 os 模块返回的平台属性映射。
        """

        self.name = name
        self._overrides = overrides or {}

    def __getattr__(self, name: str) -> object:
        """优先返回测试覆盖的平台属性，否则委托真实 os 模块。

        参数:
            name（str）表示平台名称或待代理读取的 os 属性名。

        返回:
            object: 优先返回测试覆盖的平台属性，否则委托真实 os 模块。
        """

        if name in self._overrides:
            return self._overrides[name]
        return getattr(os, name)


def test_secure_directory_rejects_filesystem_root_before_mutation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """文件系统、盘符或 UNC 根不得成为可创建和收紧权限的受控目录。

    参数:
        tmp_path（Path）表示用于取得当前平台真实路径锚点的 pytest 临时目录。
        monkeypatch（pytest.MonkeyPatch）表示证明底层目录创建器未被调用。
    """

    filesystem_root = Path(tmp_path.anchor)

    def unexpected_directory_mutation(*_args: object, **_kwargs: object) -> Never:
        """若根路径拒绝发生过晚，则固定让测试失败。"""

        raise AssertionError("文件系统根拒绝前不应进入目录创建或权限治理")

    monkeypatch.setattr(
        path_safety,
        "_safe_directory_inside_root",
        unexpected_directory_mutation,
    )

    with pytest.raises(ValueError, match="unsafe root"):
        path_safety.secure_directory_inside_root(
            filesystem_root,
            filesystem_root,
            error_message="unsafe root",
        )


def _write_key(path: Path, key: bytes = _KEY) -> None:
    """写入只供当前临时目录使用的 32 字节测试密钥。

    参数:
        path（Path）表示要写入并收紧权限的临时主密钥文件路径。
        key（bytes）表示写入隔离密钥文件的 32 字节测试密钥。
    """

    path.write_bytes(key)
    os.chmod(path, 0o600)


def _ledger_payload(*, tombstones: list[dict[str, object]] | None = None) -> dict[str, object]:
    """构造可定向变异的墓碑账本明文对象。

    参数:
        tombstones（list[dict[str, object]] | None）表示账本明文包含的墓碑记录；为空时使用空列表。

    返回:
        dict[str, object]: 构造可定向变异的墓碑账本明文对象。
    """

    return {
        "version": 4,
        **_BINDING,
        "created_at": _FIXED_TIME.isoformat(),
        "updated_at": (_FIXED_TIME + timedelta(hours=1)).isoformat(),
        "tombstones": tombstones if tombstones is not None else [],
        "ocr_records": [],
    }


def _tombstone_record(
    conversation_id: object = "conversation_storage_boundary",
    owner: object = _OWNER,
    deleted_at: object = _FIXED_TIME.isoformat(),
    purged: object = False,
) -> dict[str, object]:
    """构造账本单条记录，参数允许负测注入非法类型。

    参数:
        conversation_id（object）表示账本记录的会话标识候选；允许负测注入非字符串类型。
        owner（object）表示会话或墓碑记录绑定的授权主体。
        deleted_at（object）表示墓碑删除时间；允许负测注入任意类型。
        purged（object）表示永久删除标记；允许负测注入非布尔值。

    返回:
        dict[str, object]: 构造账本单条记录，参数允许负测注入非法类型。
    """

    return {
        "conversation_id": conversation_id,
        "authorization_space_ref": owner,
        "deleted_at": deleted_at,
        "purged": purged,
    }


def _write_authenticated_ledger(
    path: Path,
    plaintext: bytes,
    *,
    digest: bytes | None = None,
    version: int = 4,
) -> None:
    """写入 GCM 认证有效的合成账本，隔离验证认证后结构门禁。

    参数:
        path（Path）表示合成 GCM 认证账本写入的隔离文件路径。
        plaintext（bytes）表示要封装进 GCM 认证账本的原始明文字节。
        digest（bytes | None）表示覆盖账本摘要的字节；为空时对明文计算真实摘要。
        version（int）表示合成加密账本头部写入的 wire 格式版本。
    """

    path.parent.mkdir(parents=True, exist_ok=True)
    nonce = b"n" * 12
    authenticated_digest = hashlib.sha256(plaintext).digest() if digest is None else digest
    header = _TEST_LEDGER_HEADER.pack(
        b"LYFKDEL1",
        version,
        1,
        _TEST_LEDGER_HEADER.size,
        nonce,
        len(plaintext),
        authenticated_digest,
    )
    path.write_bytes(header + AESGCM(_KEY).encrypt(nonce, plaintext, header))
    os.chmod(path, 0o600)


def _write_payload_ledger(path: Path, payload: dict[str, object]) -> None:
    """把合成对象确定性序列化成认证账本。

    参数:
        path（Path）表示确定性序列化后的认证账本写入路径。
        payload（dict[str, object]）表示要确定性序列化并封装进认证账本的明文对象。
    """

    _write_authenticated_ledger(
        path,
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8"),
    )


def test_path_safety_redirect_and_creation_races_fail_closed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """组件检查异常、创建后重定向和 mkdir 失败都不得越过安全根目录。"""

    target_dir = tmp_path / "nested"

    def _raise_redirect_check(path: Path) -> Never:
        _ = path
        raise OSError("synthetic redirect check failure")

    monkeypatch.setattr(Path, "lstat", _raise_redirect_check)
    assert path_safety.has_redirect_path_component(target_dir) is True
    with pytest.raises(ValueError, match="unsafe directory"):
        path_safety.secure_directory_inside_root(target_dir, tmp_path, error_message="unsafe directory")

    monkeypatch.undo()
    calls = 0

    def _becomes_redirect(path: Path) -> bool:
        nonlocal calls
        if path == target_dir:
            calls += 1
            return calls >= 2
        return False

    monkeypatch.setattr(path_safety, "is_redirect_path_component", _becomes_redirect)
    with pytest.raises(ValueError, match="unsafe directory"):
        path_safety.secure_directory_inside_root(target_dir, tmp_path, error_message="unsafe directory")

    monkeypatch.undo()
    target_dir.rmdir()

    def _deny_target_mkdir(path: Path, *args: object, **kwargs: object) -> None:
        if path == target_dir:
            raise PermissionError("synthetic mkdir denial")
        _ = (args, kwargs)
        os.mkdir(path)

    monkeypatch.setattr(Path, "mkdir", _deny_target_mkdir)
    with pytest.raises(ValueError, match="unsafe directory"):
        path_safety.secure_directory_inside_root(target_dir, tmp_path, error_message="unsafe directory")


@pytest.mark.parametrize(
    "redirect_kind",
    [
        "symlink",
        pytest.param(
            "reparse",
            marks=pytest.mark.skipif(
                not hasattr(os.stat_result, "st_file_attributes"),
                reason="实际 stat_result 无 Windows reparse 字段",
            ),
        ),
    ],
)
def test_path_safety_detects_link_components_from_single_lstat(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    redirect_kind: str,
) -> None:
    """本次 lstat 的链接或 reparse 判定传播到扫描和创建；下次调用重新读取实际状态。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示仅本例生效的组件元数据故障注入器。
        tmp_path（Path）表示 pytest 独占的真实临时目录。
        redirect_kind（str）表示本例注入符号链接或 Windows reparse 属性。
    """

    target = tmp_path / "nested"
    real_lstat = Path.lstat

    def _synthetic_lstat(path: Path) -> os.stat_result:
        if path == target:
            return os.stat_result(
                (stat.S_IFLNK if redirect_kind == "symlink" else stat.S_IFDIR, 0, 0, 1, 0, 0, 0, 0, 0, 0),
                {"st_file_attributes": stat.FILE_ATTRIBUTE_REPARSE_POINT if redirect_kind == "reparse" else 0},
            )
        return real_lstat(path)

    monkeypatch.setattr(Path, "lstat", _synthetic_lstat)
    assert path_safety.has_redirect_path_component(target) is True
    with pytest.raises(ValueError, match="unsafe directory"):
        path_safety.secure_directory_inside_root(target, tmp_path, error_message="unsafe directory")

    monkeypatch.undo()
    assert path_safety.has_redirect_path_component(tmp_path) is False
    assert path_safety.has_redirect_path_component(target) is False
    target.mkdir()
    assert path_safety.has_redirect_path_component(target) is False


def test_path_safety_rejects_post_resolution_escape_and_non_directory(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """词法校验后真实路径逃逸或落到普通文件时仍必须失败关闭。"""

    root = tmp_path / "root"
    root.mkdir()
    target = root / "candidate"
    target.mkdir()
    monkeypatch.setattr(path_safety, "_ensure_directory_path_without_redirects", lambda *_: None)

    def _escape_resolve(path: Path, *args: object, **kwargs: object) -> Path:
        if path.absolute() == target.absolute():
            return tmp_path / "escaped"
        _ = (args, kwargs)
        return Path(os.path.realpath(path))

    monkeypatch.setattr(Path, "resolve", _escape_resolve)
    with pytest.raises(ValueError, match="unsafe directory"):
        path_safety.secure_directory_inside_root(target, root, error_message="unsafe directory")

    monkeypatch.undo()
    file_target = root / "ordinary-file"
    file_target.write_text("occupied", encoding="utf-8")
    monkeypatch.setattr(path_safety, "_ensure_directory_path_without_redirects", lambda *_: None)
    with pytest.raises(ValueError, match="unsafe directory"):
        path_safety.secure_directory_inside_root(file_target, root, error_message="unsafe directory")


def test_backup_key_checks_platform_permissions_and_owner(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """真实 Secret 加载器拒绝 POSIX 过宽权限和错误属主，显式 root 委托仍核 UID。"""
    key_file = tmp_path / "backup.key"
    _write_key(key_file)
    owner = key_file.stat().st_uid
    mode = key_file.stat().st_mode
    monkeypatch.setattr(
        private_files, "os", _OsProxy(name="posix", overrides={"getuid": lambda: owner, "geteuid": lambda: 0})
    )
    original = private_files._private_regular_file_stat

    def permission_stat(path: Path, purpose: str) -> os.stat_result:
        """只注入初检 POSIX mode，实际读取入口和错误转换保持正式实现。"""
        result = list(original(path, purpose))
        result[0] = stat.S_IFREG | 0o644
        return os.stat_result(result)

    monkeypatch.setattr(private_files, "_private_regular_file_stat", permission_stat)
    with pytest.raises(StorageBackupConfigurationError, match="身份或权限"):
        load_backup_key(key_file)
    monkeypatch.setattr(private_files, "_private_regular_file_stat", original)
    monkeypatch.setattr(
        private_files, "os", _OsProxy(name="posix", overrides={"getuid": lambda: owner + 1, "geteuid": lambda: 0})
    )
    with pytest.raises(StorageBackupConfigurationError, match="身份或权限"):
        load_backup_key(key_file)
    metadata = list(key_file.stat())
    metadata[0] = stat.S_IFREG | 0o600
    private_files._validate_private_file_access(
        key_file, os.stat_result(metadata), "备份密钥", expected_owner_uid=owner
    )
    with pytest.raises(private_files.PrivateFileConfigurationError, match="属主"):
        private_files._validate_private_file_access(
            key_file, os.stat_result(metadata), "备份密钥", expected_owner_uid=owner + 2
        )
    assert key_file.stat().st_mode == mode


@pytest.mark.parametrize("expected_owner_uid", [True, -1, "not-an-integer"])
def test_backup_key_rejects_invalid_explicit_owner_before_reading(
    tmp_path: Path,
    expected_owner_uid: Any,
) -> None:
    """显式 Secret 属主必须是非负整数，不能借 bool、负数或字符串弱化校验。

    参数:
        tmp_path（Path）表示 pytest 独占临时目录。
        expected_owner_uid（Any）表示本次注入的非法运行身份值。
    """

    key_file = tmp_path / "missing-backup.key"
    with pytest.raises(StorageBackupConfigurationError, match="身份或权限"):
        load_backup_key(key_file, expected_owner_uid=expected_owner_uid)
    assert not key_file.exists()


def test_backup_key_open_and_replacement_races_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """密钥初检后的打开失败或 inode/链接复核异常必须转为配置错误。"""

    key_file = tmp_path / "backup.key"
    _write_key(key_file)

    def _deny_open(*args: object, **kwargs: object) -> Never:
        _ = (args, kwargs)
        raise PermissionError("synthetic key open denial")

    monkeypatch.setattr(os, "open", _deny_open)
    with pytest.raises(StorageBackupConfigurationError, match="身份或权限"):
        load_backup_key(key_file)

    monkeypatch.undo()
    original_fstat = os.fstat

    def _replacement_stat(descriptor: int) -> os.stat_result:
        values = list(original_fstat(descriptor))
        values[3] = 2
        return os.stat_result(values)

    monkeypatch.setattr(os, "fstat", _replacement_stat)
    with pytest.raises(StorageBackupConfigurationError, match="身份或权限"):
        load_backup_key(key_file)


def test_backup_input_redirect_and_directory_owner_checks_fail_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """密钥重定向和备份工作根属主漂移均在任何写入之前拒绝。"""
    key_file = tmp_path / "backup.key"
    _write_key(key_file)
    monkeypatch.setattr(private_files, "has_redirect_path_component", lambda _: True)
    with pytest.raises(StorageBackupConfigurationError, match="身份或权限"):
        load_backup_key(key_file)
    root = tmp_path / "backups"
    root.mkdir(mode=0o700)
    monkeypatch.setattr(pg_archive, "os", _OsProxy(name="posix", overrides={"geteuid": lambda: root.stat().st_uid + 1}))
    with pytest.raises(PostgresBackupError, match="private_directory_required"):
        pg_archive.private_directory(root)
    assert list(root.iterdir()) == []


@pytest.mark.parametrize("collision", ("partial", "published"))
def test_backup_allocator_collision_never_overwrites_foreign_file(tmp_path: Path, collision: str) -> None:
    """排他临时文件和最终密文任一碰撞都保留原字节，不返回成功回执。"""
    source = tmp_path / "source.tar"
    source.write_bytes(b"archive payload")
    target = tmp_path / "backup.pgfull.aesgcm"
    occupied = target.with_name(target.name + ".partial") if collision == "partial" else target
    occupied.write_bytes(b"occupied")
    from app.filesystem.atomic_publish import AtomicFilePublishError

    with pytest.raises((FileExistsError, AtomicFilePublishError)):
        pg_archive.encrypt_archive(source, target, _KEY, created_at_us=1)
    assert occupied.read_bytes() == b"occupied"
    if collision == "published":
        assert not target.with_name(target.name + ".partial").exists()


def test_backup_invalid_epoch_rejected_before_output(tmp_path: Path) -> None:
    """负 UTC 微秒不能进入认证头，失败前不创建密文候选。"""
    source = tmp_path / "source.tar"
    source.write_bytes(b"archive")
    target = tmp_path / "backup.pgfull.aesgcm"
    with pytest.raises(PostgresBackupError, match="crypto_parameters_invalid"):
        pg_archive.encrypt_archive(source, target, _KEY, created_at_us=-1)
    assert not target.exists() and not target.with_name(target.name + ".partial").exists()


def test_backup_header_read_error_leaves_no_plaintext(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """摘要初检后解密文件打开失败不得交付任何明文路径。"""
    source = tmp_path / "source.tar"
    source.write_bytes(b"archive")
    encrypted = tmp_path / "backup.pgfull.aesgcm"
    pg_archive.encrypt_archive(source, encrypted, _KEY, created_at_us=1)
    original = pg_archive.open_regular_file
    read_opens = 0

    def reject_read(path: Path) -> Any:
        """摘要仍从真实稳定句柄读取，只让第二次解密打开失败。"""
        nonlocal read_opens
        if path == encrypted:
            read_opens += 1
            if read_opens == 2:
                raise OSError("synthetic_header_read_failure")
        return original(path)

    monkeypatch.setattr(pg_archive, "open_regular_file", reject_read)
    target = tmp_path / "decoded.tar"
    with pytest.raises(OSError, match="synthetic_header_read_failure"):
        pg_archive.decrypt_archive(encrypted, target, _KEY, 1024)
    assert not target.exists()


def test_backup_authenticated_digest_mismatch_deletes_plaintext(tmp_path: Path) -> None:
    """有效 GCM 标签仍不能掩盖认证头中的错误摘要，失败后清除拥有的明文。"""
    plaintext = b"synthetic-postgres-archive"
    nonce = b"b" * 12
    header = struct.Struct(">8s12sQQ32s").pack(b"LYFKBKP1", nonce, 1, len(plaintext), b"d" * 32)
    encrypted = tmp_path / "backup.pgfull.aesgcm"
    encrypted.write_bytes(header + AESGCM(_KEY).encrypt(nonce, plaintext, header))
    target = tmp_path / "decoded.tar"
    with pytest.raises(PostgresBackupError, match="content_mismatch"):
        pg_archive.decrypt_archive(encrypted, target, _KEY, 1024)
    assert not target.exists()


@pytest.mark.parametrize("phase", ("opened", "finished"))
def test_backup_digest_rejects_read_path_identity_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    """摘要计算期间的 fd 或路径身份漂移均不得生成制品回执。"""
    artifact = tmp_path / "artifact.aesgcm"
    artifact.write_bytes(b"ciphertext")
    original = same_file_snapshot_v1
    calls = 0

    def drift(left: Any, right: Any) -> bool:
        """只使指定一次身份比较失败，其余保持实际比较规则。"""
        nonlocal calls
        calls += 1
        return False if calls == (1 if phase == "opened" else 2) else original(left, right)

    monkeypatch.setattr(pg_archive, "same_file_snapshot_v1", drift)
    with pytest.raises(PostgresBackupError, match="file_changed"):
        pg_archive.digest_file(artifact)
    assert artifact.read_bytes() == b"ciphertext"


@pytest.mark.parametrize("failure_kind", ("truncated", "bad_tag_length", "trailing_bytes"))
def test_backup_decrypt_rejects_incomplete_or_ambiguous_ciphertext(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_kind: str
) -> None:
    """摘要初检后对真实密文截断或追加尾部数据，解密必须拒绝并清除候选明文。"""
    source = tmp_path / "source.tar"
    source.write_bytes(b"archive payload")
    encrypted = tmp_path / "backup.pgfull.aesgcm"
    pg_archive.encrypt_archive(source, encrypted, _KEY, created_at_us=1)
    raw = encrypted.read_bytes()
    payload = (
        raw[: pg_archive._HEADER.size]
        if failure_kind == "truncated"
        else raw[:-1]
        if failure_kind == "bad_tag_length"
        else raw + b"extra"
    )
    original = pg_archive.digest_file

    def change_after_digest(path: Path) -> tuple[str, int]:
        """保留真实初检结果，再修改实际文件供后续稳定句柄读取。"""
        result = original(path)
        if path == encrypted:
            path.write_bytes(payload)
        return result

    monkeypatch.setattr(pg_archive, "digest_file", change_after_digest)
    target = tmp_path / "decoded.tar"
    expected_error, expected_message = {
        "truncated": (PostgresBackupError, "^postgres_backup_truncated$"),
        "bad_tag_length": (ValueError, None),
        "trailing_bytes": (PostgresBackupError, "^postgres_backup_trailing_data$"),
    }[failure_kind]
    with pytest.raises(expected_error, match=expected_message):
        pg_archive.decrypt_archive(encrypted, target, _KEY, 1024)
    assert not target.exists()


@pytest.mark.parametrize(
    "plaintext",
    (
        b"\xff",
        json.dumps(_ledger_payload()).replace('"version": 4', '"version":4,"version":4').encode(),
        json.dumps([]).encode(),
        json.dumps({name: value for name, value in _ledger_payload().items() if name not in _BINDING}).encode(),
        json.dumps({**_ledger_payload(), "version": 1}).encode(),
        json.dumps(_ledger_payload(tombstones=[_tombstone_record(purged=1)])).encode(),
        json.dumps(
            {
                **_ledger_payload(),
                "created_at": (_FIXED_TIME + timedelta(days=1)).isoformat(),
                "updated_at": _FIXED_TIME.isoformat(),
            }
        ).encode(),
        json.dumps(_ledger_payload(tombstones=[{"conversation_id": "only-one-field"}])).encode(),
        json.dumps(_ledger_payload(tombstones=[_tombstone_record(owner=7)])).encode(),
        json.dumps(_ledger_payload(tombstones=[_tombstone_record(conversation_id=7)])).encode(),
        json.dumps(_ledger_payload(tombstones=[_tombstone_record(), _tombstone_record()])).encode(),
        json.dumps(
            _ledger_payload(
                tombstones=[
                    _tombstone_record("conversation_z"),
                    _tombstone_record("conversation_a"),
                ]
            )
        ).encode(),
        json.dumps(_ledger_payload(tombstones=[_tombstone_record(deleted_at=7)])).encode(),
        json.dumps(_ledger_payload(tombstones=[_tombstone_record(deleted_at="not-a-time")])).encode(),
        json.dumps(_ledger_payload(tombstones=[_tombstone_record(deleted_at="2026-07-01T12:00:00")])).encode(),
    ),
)
def test_authenticated_tombstone_ledger_rejects_malformed_structure(
    tmp_path: Path,
    plaintext: bytes,
) -> None:
    """认证成功不代表结构可信；重复键、类型、时间、排序与引用仍须逐项失败关闭。"""

    key_file = tmp_path / "backup.key"
    ledger = tmp_path / "tombstones.aesgcm"
    _write_key(key_file)
    _write_authenticated_ledger(ledger, plaintext)

    with pytest.raises(StorageBackupIntegrityError):
        recovery.load_deletion_tombstones(ledger, key_file, **_BINDING)


def test_tombstone_ledger_rejects_short_bad_version_and_authenticated_bad_digest(tmp_path: Path) -> None:
    """墓碑容器长度、版本和认证后摘要任一不一致都必须拒绝。"""

    key_file = tmp_path / "backup.key"
    _write_key(key_file)
    ledger = tmp_path / "tombstones.aesgcm"
    ledger.write_bytes(b"short")
    with pytest.raises(StorageBackupIntegrityError, match="长度不足"):
        recovery.load_deletion_tombstones(ledger, key_file, **_BINDING)

    plaintext = json.dumps(_ledger_payload(), sort_keys=True).encode()
    _write_authenticated_ledger(ledger, plaintext)
    assert recovery.load_deletion_tombstones(ledger, key_file, **_BINDING) == ()

    _write_authenticated_ledger(ledger, plaintext, version=99)
    with pytest.raises(StorageBackupIntegrityError, match="格式或长度"):
        recovery.load_deletion_tombstones(ledger, key_file, **_BINDING)

    previous_payload = {name: value for name, value in _ledger_payload().items() if name not in _BINDING}
    previous_payload["version"] = 3
    _write_authenticated_ledger(ledger, json.dumps(previous_payload, sort_keys=True).encode(), version=3)
    previous_bytes = ledger.read_bytes()
    with pytest.raises(StorageBackupIntegrityError, match="格式或长度"):
        recovery.load_deletion_tombstones(ledger, key_file, **_BINDING)
    assert ledger.read_bytes() == previous_bytes

    _write_authenticated_ledger(ledger, plaintext, digest=b"x" * hashlib.sha256().digest_size)
    with pytest.raises(StorageBackupIntegrityError, match="摘要"):
        recovery.load_deletion_tombstones(ledger, key_file, **_BINDING)


@pytest.mark.parametrize("ledger_kind", ("tombstone", "revocation"))
@pytest.mark.parametrize("failure", ("read-error", "oversized"))
def test_governance_ledger_read_failure_is_integrity_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    ledger_kind: str,
    failure: str,
) -> None:
    """账本读故障转为完整性错误，超限文件在读取正文前拒绝。"""

    ledger = tmp_path / "ledger.aesgcm"
    read: Callable[[], object]
    if ledger_kind == "tombstone":
        _write_payload_ledger(ledger, _ledger_payload())
        read = partial(tombstone_ledger.read_tombstone_ledger, ledger, _KEY, **_BINDING)
        maximum = (tombstone_ledger._LEDGER_HEADER.size + tombstone_ledger._LEDGER_MAX_PLAINTEXT_BYTES
                   + tombstone_ledger._LEDGER_TAG_SIZE)
    else:
        facts = revocation_ledger.RevocationFacts("database-test", "generation-test", 0, ())
        revocation_ledger.write_revocation_facts(ledger, _KEY, facts, initialize=True)
        read = partial(revocation_ledger.read_revocation_facts, ledger, _KEY,
                       database_id=facts.database_id, storage_generation=facts.storage_generation)
        maximum = revocation_ledger._MAXIMUM + 36
    read()
    if failure == "oversized":
        with ledger.open("r+b") as stream:
            stream.truncate(maximum + 1)

    def _deny_ledger_read(descriptor: int, size: int) -> Never:
        if failure == "oversized":
            raise AssertionError("超限账本不应读取正文")
        raise OSError("synthetic ledger read failure")

    monkeypatch.setattr(os, "read", _deny_ledger_read)
    with pytest.raises(StorageBackupIntegrityError, match="读取失败"):
        read()
