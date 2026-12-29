"""AES-256-GCM 删除墓碑账本的格式、认证与原子发布实现。

使用实例备份密钥核验二进制认证头、数据库谱系、严格 JSON 结构与记录摘要，并按稳定键排序和合并墓碑。
通过同一稳定句柄有界读取无重定向的单链接普通文件，区分缺失账本与已认证空账本；发布使用私有目录，
首次初始化采用原子禁止覆盖语义。密钥和墓碑正文不写入日志。
初始化、重放、维护调度和 owner 事务由调用方编排。
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import stat
import struct
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
from itertools import pairwise
from pathlib import Path
from typing import Final

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from agent_contracts.deployment.runtime_layout import STORAGE_TOMBSTONE_LEDGER_PATH
from agent_contracts.foundation.references import is_managed_storage_reference
from app.filesystem.atomic_publish import (
    AtomicFilePublishCollisionError,
    AtomicFilePublishError,
    publish_file_no_replace,
)
from app.infrastructure.storage.errors import (
    StorageBackupConfigurationError,
    StorageBackupIntegrityError,
)
from app.infrastructure.storage.file_safety import (
    unlink_owned_file_best_effort,
    validated_regular_file,
)
from app.infrastructure.storage.keys import load_backup_key
from app.infrastructure.storage.recovery.contracts import (
    DeletionTombstone,
    TombstoneLedgerData,
)
from app.infrastructure.storage.recovery.files import (
    ensure_private_directory,
    open_private_exclusive,
)
from app.infrastructure.storage.recovery.ocr_records import (
    ocr_record_document,
    parse_ocr_records,
    validated_ocr_records,
)
from app.infrastructure.storage.recovery.validation import (
    normalize_utc,
    parse_utc_datetime,
    reject_duplicate_keys,
    validate_reference,
)
from host_filesystem.durability import fsync_directory
from host_filesystem.file_identity import read_exact_regular_file_v1
from host_filesystem.path_safety import normalize_absolute_path

# 魔数标识账本文件族，格式版本由独立版本字段裁决。
_LEDGER_MAGIC: Final[bytes] = b"LYFKDEL1"
_LEDGER_VERSION: Final[int] = 4
_LEDGER_ALGORITHM_AES_256_GCM: Final[int] = 1
_LEDGER_NONCE_SIZE: Final[int] = 12
_LEDGER_TAG_SIZE: Final[int] = 16
_LEDGER_MAX_PLAINTEXT_BYTES: Final[int] = 64 * 1024 * 1024
_LEDGER_HEADER: Final[struct.Struct] = struct.Struct(">8sBBH12sQ32s")


def instance_tombstone_ledger_path(instance_root: str | Path) -> Path:
    """返回稳定实例布局内唯一的加密墓碑账本路径。

    参数:
        instance_root（str | Path）表示已冻结的应用或宿主稳定实例绝对根；本函数只计算路径，不创建目录。

    返回:
        Path: 中立运行布局合同指定的墓碑账本绝对路径。

    副作用:
        不读取文件系统，也不从备份组、清单或当前工作目录猜测实例根。
    """

    return (
        normalize_absolute_path(
            instance_root,
            field_name="storage_instance_root",
        )
        / STORAGE_TOMBSTONE_LEDGER_PATH
    )


@contextmanager
def exclusive_tombstone_ledger_update(
    ledger_path: Path, *, expected_owner_uid: int | None = None,
) -> Iterator[Path]:
    """为一次完整的墓碑读取、合并和发布持有跨进程独占锁。

    参数:
        ledger_path（Path）表示固定墓碑账本绝对路径；锁与账本位于同一私有目录。

    产出:
        Path: 以已验证真实父目录重建的账本路径，供持锁调用方完成全部读改写。

    异常:
        StorageBackupConfigurationError: 账本目录不安全、已有写者或遗留锁、锁身份漂移或清理失败时抛出。

    并发不变量:
        调用方在同一锁内完成账本读取、修改与发布，以及对应的数据库初始化或回收事务。
        已有写者时直接报错，并发更新不能基于同一旧快照覆盖账本；进程崩溃留下的锁不会自动过期，
        必须在证明没有存活写者后由运维处理。
    """

    normalized = normalize_absolute_path(
        ledger_path,
        field_name="storage_tombstone_ledger",
    )
    directory = ensure_private_directory(normalized.parent, expected_owner_uid=expected_owner_uid)
    ledger = directory / normalized.name
    lock_path = directory / f".{ledger.name}.update.lock"
    # 预发布强杀会绕过 finally；候选复用已登记的墓碑 partial 命名空间，允许维护按保留期安全回收。
    candidate = directory / f".{ledger.name}.{secrets.token_hex(8)}.partial"
    candidate_may_be_owned = True
    lock_may_be_owned = False
    lock_acquired = False
    lock_identity: tuple[int, int] | None = None
    try:
        try:
            # 高熵候选只在已验证的私有目录内可见；固定锁名由下方禁止覆盖发布原子裁决。
            with candidate.open("xb", buffering=0) as stream:
                os.chmod(candidate, 0o600)
                opened = os.fstat(stream.fileno())
                named = candidate.stat(follow_symlinks=False)
                if (
                    not stat.S_ISREG(opened.st_mode)
                    or opened.st_nlink != 1
                    or not stat.S_ISREG(named.st_mode)
                    or named.st_nlink != 1
                    or (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino)
                ):
                    raise StorageBackupConfigurationError("删除墓碑账本更新锁候选身份非法")
                lock_identity = opened.st_dev, opened.st_ino
                os.fsync(stream.fileno())
        except FileExistsError as exc:
            candidate_may_be_owned = False
            raise StorageBackupConfigurationError("删除墓碑账本更新锁候选发生碰撞") from exc

        # publish 可能已经取得固定名称后才传播控制流；尝试前登记 effect，finally 再按候选身份调和。
        lock_may_be_owned = True
        try:
            publish_file_no_replace(candidate, lock_path)
        except AtomicFilePublishError as exc:
            if _path_matches_identity(lock_path, lock_identity):
                raise StorageBackupConfigurationError("删除墓碑账本更新锁发布失败") from exc
            if lock_path.exists() or lock_path.is_symlink():
                raise StorageBackupConfigurationError("删除墓碑账本已有写者或遗留更新锁") from exc
            raise StorageBackupConfigurationError("删除墓碑账本更新锁发布失败") from exc
        if not _path_matches_identity(lock_path, lock_identity):
            raise StorageBackupConfigurationError("删除墓碑账本更新锁身份非法")
        lock_acquired = True
        yield ledger
    except StorageBackupConfigurationError:
        raise
    except OSError as exc:
        raise StorageBackupConfigurationError("删除墓碑账本更新锁操作失败") from exc
    finally:
        if candidate_may_be_owned:
            unlink_owned_file_best_effort(candidate)
        if lock_may_be_owned:
            try:
                if _path_matches_identity(lock_path, lock_identity):
                    lock_path.unlink()
                    fsync_directory(directory)
                elif lock_acquired:
                    raise StorageBackupConfigurationError("删除墓碑账本更新锁身份发生漂移")
            except StorageBackupConfigurationError:
                raise
            except OSError as exc:
                raise StorageBackupConfigurationError("删除墓碑账本更新锁无法安全清理") from exc


def _path_matches_identity(path: Path, expected: tuple[int, int] | None) -> bool:
    """判断当前单链接普通文件是否仍绑定冻结设备号与 inode。

    参数:
        path（Path）表示待复核的私有目录第一层文件路径。
        expected（tuple[int, int] | None）表示候选发布前冻结的设备号与 inode；为空时不取得所有权。

    返回:
        bool: 当前名称仍指向同一单链接普通文件时返回 ``True``；路径缺失或身份不同则返回 ``False``。

    异常:
        StorageBackupConfigurationError: 路径元数据无法读取时失败关闭。
    """

    if expected is None:
        return False
    try:
        current = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise StorageBackupConfigurationError("删除墓碑账本更新锁身份无法复核") from exc
    return (
        stat.S_ISREG(current.st_mode)
        and current.st_nlink == 1
        and (current.st_dev, current.st_ino) == expected
    )


def load_deletion_tombstones(
    ledger_path: str | Path,
    key_file: str | Path,
    *,
    database_id: str,
    storage_generation: str,
    expected_owner_uid: int | None = None,
) -> tuple[DeletionTombstone, ...]:
    """认证解密外部墓碑账本并返回按稳定键排序的记录。

    参数:
        ledger_path（str | Path）表示受管 AES-256-GCM 墓碑账本文件。
        key_file（str | Path）表示 32 字节原始值或标准 Base64 私有密钥文件。
        database_id（str）与 storage_generation（str）表示调用方已绑定的数据库谱系和存储代次。
        expected_owner_uid（int | None）表示 POSIX 密钥文件的登记属主，省略时采用当前进程用户。
    返回:
        tuple[DeletionTombstone, ...]: 认证、摘要、结构和字段均通过的不可变墓碑集合。

    异常:
        StorageBackupIntegrityError: 账本缺失、被篡改、密钥错误、结构重复或字段非法时抛出。
        StorageBackupConfigurationError: 文件路径包含链接或不是受控普通文件时抛出。
    """

    path = normalize_absolute_path(ledger_path, field_name="storage_tombstone_ledger")
    if not path.exists() and not path.is_symlink():
        load_backup_key(key_file, expected_owner_uid=expected_owner_uid)
        raise StorageBackupIntegrityError("删除墓碑账本缺失，无法证明该实例从未发生删除")
    return read_tombstone_ledger(
        path,
        load_backup_key(key_file, expected_owner_uid=expected_owner_uid),
        database_id=database_id,
        storage_generation=storage_generation,
    ).tombstones


def read_tombstone_ledger(
    path: Path, key: bytes, *, database_id: str, storage_generation: str,
) -> TombstoneLedgerData:
    """读取并认证解密固定格式墓碑账本。

    参数:
        path（Path）表示必须存在的单链接 AES-256-GCM 墓碑账本。
        key（bytes）表示已由密钥文件门禁读取的 32 字节 AES 密钥。
        database_id（str）与 storage_generation（str）表示调用方已绑定的数据库谱系和存储代次。

    返回:
        TombstoneLedgerData: 认证头、GCM 标签、摘要与 JSON 结构全部通过的账本数据。

    异常:
        StorageBackupIntegrityError: 格式、长度、认证、谱系、摘要或 JSON 结构任一不可信时抛出。
        StorageBackupConfigurationError: 调用方提供的密钥或数据库谱系非法时抛出。
    """

    _validate_ledger_binding(database_id, storage_generation)
    if not isinstance(key, bytes) or len(key) != 32:
        raise StorageBackupConfigurationError("删除墓碑账本密钥必须是 32 字节")
    ledger = validated_regular_file(path, purpose="删除墓碑账本")
    try:
        metadata = ledger.lstat()
        raw = read_exact_regular_file_v1(
            ledger, owner_uid=metadata.st_uid, owner_gid=metadata.st_gid,
            mode=stat.S_IMODE(metadata.st_mode),
            maximum_bytes=_LEDGER_HEADER.size + _LEDGER_MAX_PLAINTEXT_BYTES + _LEDGER_TAG_SIZE,
        )
    except OSError as exc:
        raise StorageBackupIntegrityError("删除墓碑账本读取失败") from exc
    if len(raw) < _LEDGER_HEADER.size + _LEDGER_TAG_SIZE:
        raise StorageBackupIntegrityError("删除墓碑账本长度不足")
    header = raw[: _LEDGER_HEADER.size]
    magic, version, algorithm, header_size, nonce, plaintext_size, digest = _LEDGER_HEADER.unpack(header)
    if (
        magic != _LEDGER_MAGIC
        or version != _LEDGER_VERSION
        or algorithm != _LEDGER_ALGORITHM_AES_256_GCM
        or header_size != _LEDGER_HEADER.size
        or len(nonce) != _LEDGER_NONCE_SIZE
        or plaintext_size <= 0
        or plaintext_size > _LEDGER_MAX_PLAINTEXT_BYTES
        or len(raw) != _LEDGER_HEADER.size + plaintext_size + _LEDGER_TAG_SIZE
    ):
        raise StorageBackupIntegrityError("删除墓碑账本格式或长度非法")
    try:
        plaintext = AESGCM(key).decrypt(nonce, raw[_LEDGER_HEADER.size :], header)
    except (InvalidTag, ValueError) as exc:
        raise StorageBackupIntegrityError("删除墓碑账本认证失败，密钥错误或文件已被篡改") from exc
    if hashlib.sha256(plaintext).digest() != digest:
        raise StorageBackupIntegrityError("删除墓碑账本明文摘要不一致")
    return _parse_ledger_payload(plaintext, database_id=database_id, storage_generation=storage_generation)


def deletion_ledger_digest(data: TombstoneLedgerData) -> str:
    """返回规范明文的 SHA-256；备份与恢复的高水位同时绑定数据库谱系及全部记录。"""
    return "sha256:" + hashlib.sha256(_ledger_plaintext(data)).hexdigest()


def _ledger_plaintext(data: TombstoneLedgerData) -> bytes:
    """验证模型并生成加密发布和治理摘要共用的规范明文。"""
    normalized = _normalized_ledger_data_for_write(data)
    return json.dumps({
        "version": _LEDGER_VERSION,
        "database_id": normalized.database_id,
        "storage_generation": normalized.storage_generation,
        "created_at": normalized.created_at.isoformat(),
        "updated_at": normalized.updated_at.isoformat(),
        "ocr_records": [ocr_record_document(item) for item in normalized.ocr_records],
        "tombstones": [
            {
                "conversation_id": item.conversation_id,
                "authorization_space_ref": item.authorization_space_ref,
                "deleted_at": item.deleted_at.isoformat(),
                "purged": item.purged,
            }
            for item in normalized.tombstones
        ],
    }, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def write_tombstone_ledger(
    path: Path,
    key: bytes,
    data: TombstoneLedgerData,
    *,
    replace_existing: bool,
    expected_owner_uid: int | None = None,
) -> None:
    """确定性序列化、认证加密并原子发布墓碑账本。

    参数:
        path（Path）表示固定账本最终路径，父目录会被收紧为仅属主可访问。
        key（bytes）表示恰好 32 字节的 AES-256-GCM 密钥。
        data（TombstoneLedgerData）表示已合并、稳定排序且时间合法的账本数据。
        replace_existing（bool）表示账本是否已经完成初始化；初始化固定禁止覆盖，并发出现目标即失败。

    副作用:
        独占创建高熵 ``.partial``，完成文件 fsync 后原子发布最终账本。
        初始化的目录同步与失败调和由禁止覆盖发布原语负责；已认证账本更新才允许替换并同步目录。
        本层在失败时仅尽力清理本轮临时文件。
    """

    plaintext = _ledger_plaintext(data)
    if not isinstance(key, bytes) or len(key) != 32:
        raise StorageBackupConfigurationError("删除墓碑账本密钥必须是 32 字节")
    directory = ensure_private_directory(path.parent, expected_owner_uid=expected_owner_uid)
    # Windows 可能用短路径和长路径表示同一目录；安全校验完成后以真实受控目录重建最终路径，
    # 避免把路径别名差异误判为越界，同时不放宽链接、联接或目录属主门禁。
    path = directory / path.name
    if len(plaintext) > _LEDGER_MAX_PLAINTEXT_BYTES:
        raise StorageBackupConfigurationError("删除墓碑账本超过安全大小上限")
    nonce = secrets.token_bytes(_LEDGER_NONCE_SIZE)
    header = _LEDGER_HEADER.pack(
        _LEDGER_MAGIC,
        _LEDGER_VERSION,
        _LEDGER_ALGORITHM_AES_256_GCM,
        _LEDGER_HEADER.size,
        nonce,
        len(plaintext),
        hashlib.sha256(plaintext).digest(),
    )
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, header)
    partial = directory / f".{path.name}.{secrets.token_hex(8)}.partial"
    stream = open_private_exclusive(partial)
    try:
        with os.fdopen(stream, "wb") as output:
            if expected_owner_uid is not None and os.getuid() == 0:
                # root 首装沿用已核验应用目录的身份，不能生成应用无法读取的账本。
                os.fchown(output.fileno(), expected_owner_uid, directory.stat().st_gid)
            output.write(header)
            output.write(ciphertext)
            output.flush()
            os.fsync(output.fileno())
        os.chmod(partial, 0o600)
        if replace_existing:
            validated_regular_file(path, purpose="现有删除墓碑账本")
            os.replace(partial, path)
            fsync_directory(directory)
        else:
            try:
                publish_file_no_replace(partial, path)
            except AtomicFilePublishCollisionError as exc:
                raise StorageBackupConfigurationError("删除墓碑账本初始化发生并发碰撞") from exc
            except AtomicFilePublishError as exc:
                raise StorageBackupConfigurationError("删除墓碑账本初始化发布失败") from exc
    except BaseException:
        unlink_owned_file_best_effort(partial)
        raise


def _parse_ledger_payload(
    plaintext: bytes, *, database_id: str, storage_generation: str,
) -> TombstoneLedgerData:
    """严格解析账本 JSON，并拒绝重复键和重复墓碑。

    参数:
        plaintext（bytes）表示已经通过 GCM 认证和 SHA-256 复核的 UTF-8 JSON 明文。

    返回:
        TombstoneLedgerData: 字段集合、版本、时间、引用、唯一性和顺序全部合法的不可变账本。

    异常:
        StorageBackupIntegrityError: UTF-8、JSON、重复键、字段、版本、时间或排序任一非法时抛出。
    """

    try:
        value = json.loads(
            plaintext.decode("utf-8", errors="strict"),
            object_pairs_hook=reject_duplicate_keys,
        )
    except ValueError as exc:
        raise StorageBackupIntegrityError("删除墓碑账本 JSON 非法") from exc
    if not isinstance(value, dict):
        raise StorageBackupIntegrityError("删除墓碑账本字段集合非法")
    version = value.get("version")
    keys = {"version", "database_id", "storage_generation", "created_at", "updated_at", "tombstones", "ocr_records"}
    if set(value) != keys:
        raise StorageBackupIntegrityError("删除墓碑账本字段集合非法")
    if (type(version) is not int or version != _LEDGER_VERSION
            or not isinstance(value["tombstones"], list)):
        raise StorageBackupIntegrityError("删除墓碑账本版本或记录集合非法")
    if (value["database_id"], value["storage_generation"]) != (database_id, storage_generation):
        raise StorageBackupIntegrityError("删除墓碑账本数据库谱系不匹配")
    created_at = parse_utc_datetime(value["created_at"], field_name="created_at")
    updated_at = parse_utc_datetime(value["updated_at"], field_name="updated_at")
    if updated_at < created_at:
        raise StorageBackupIntegrityError("删除墓碑账本更新时间早于创建时间")
    tombstones: list[DeletionTombstone] = []
    seen: set[tuple[str, str]] = set()
    for raw_item in value["tombstones"]:
        if not isinstance(raw_item, dict) or set(raw_item) != {
            "conversation_id",
            "authorization_space_ref",
            "deleted_at",
            "purged",
        }:
            raise StorageBackupIntegrityError("删除墓碑记录字段集合非法")
        authorization_space_value = raw_item["authorization_space_ref"]
        if not isinstance(authorization_space_value, str):
            raise StorageBackupIntegrityError("删除墓碑授权空间字段类型非法")
        if not isinstance(raw_item["conversation_id"], str):
            raise StorageBackupIntegrityError("删除墓碑会话引用类型非法")
        item = validated_tombstone(
            raw_item["conversation_id"],
            authorization_space_value,
            parse_utc_datetime(raw_item["deleted_at"], field_name="deleted_at"),
            purged=raw_item["purged"],
        )
        key = tombstone_key(item)
        if key in seen:
            raise StorageBackupIntegrityError("删除墓碑账本包含重复会话记录")
        seen.add(key)
        tombstones.append(item)
    if any(left > right for left, right in pairwise(map(tombstone_key, tombstones))):
        raise StorageBackupIntegrityError("删除墓碑账本记录顺序不稳定")
    if any(item.deleted_at > updated_at for item in tombstones):
        raise StorageBackupIntegrityError("删除墓碑时间不得晚于账本更新时间")
    ocr_entries = parse_ocr_records(value["ocr_records"], updated_at)
    return TombstoneLedgerData(created_at, updated_at, tuple(tombstones), ocr_entries,
                              database_id=database_id, storage_generation=storage_generation)


def validated_tombstone(
    conversation_id: str,
    authorization_space_ref: str,
    deleted_at: datetime,
    *,
    purged: bool = False,
) -> DeletionTombstone:
    """校验墓碑稳定引用、授权空间长度和 UTC 时间。

    参数:
        conversation_id（str）表示最长 256 字符的全局会话安全引用。
        authorization_space_ref（str）表示最长 128 字符的来源绑定会话归属分区。
        deleted_at（datetime）表示必须带时区的首次删除时间。
        purged（bool）表示永久删除状态，必须为严格布尔值。

    返回:
        DeletionTombstone: 引用与时间均规范化后的不可变墓碑。

    异常:
        StorageBackupIntegrityError: 墓碑引用不安全或授权空间引用长度非法时抛出。
        StorageBackupConfigurationError: ``deleted_at`` 不是 datetime 或不带时区时抛出。
    """

    try:
        conversation = validate_reference(conversation_id, "conversation_id", maximum_length=256)
        authorization_space = validate_reference(
            authorization_space_ref,
            "authorization_space_ref",
            maximum_length=128,
        )
    except StorageBackupConfigurationError as exc:
        raise StorageBackupIntegrityError("删除墓碑包含非法安全引用") from exc
    if len(authorization_space) < 22:
        raise StorageBackupIntegrityError("删除墓碑授权空间引用长度非法")
    if not isinstance(purged, bool):
        raise StorageBackupIntegrityError("删除墓碑永久删除状态必须为布尔值")
    return DeletionTombstone(conversation, authorization_space, normalize_utc(deleted_at), purged)


def _normalized_ledger_data_for_write(data: TombstoneLedgerData) -> TombstoneLedgerData:
    """在加密发布前验证并规范墓碑账本内存模型。

    参数:
        data（TombstoneLedgerData）表示调用方准备写入的账本元数据与完整墓碑集合。

    返回:
        TombstoneLedgerData: 时间统一为 UTC、引用合法、记录唯一且稳定排序的等价模型。

    异常:
        StorageBackupConfigurationError: 时间、引用、唯一性、顺序或先后关系会生成无法被正式读取器接受的
            账本时抛出。
    """

    if (
        not isinstance(data, TombstoneLedgerData)
        or not isinstance(data.created_at, datetime)
        or not isinstance(data.updated_at, datetime)
    ):
        raise StorageBackupConfigurationError("删除墓碑账本写入模型非法")
    _validate_ledger_binding(data.database_id, data.storage_generation)
    try:
        created_at = normalize_utc(data.created_at)
        updated_at = normalize_utc(data.updated_at)
        tombstones = tuple(
            validated_tombstone(
                item.conversation_id,
                item.authorization_space_ref,
                item.deleted_at,
                purged=item.purged,
            )
            for item in data.tombstones
        )
    except (AttributeError, StorageBackupIntegrityError) as exc:
        raise StorageBackupConfigurationError("删除墓碑账本写入模型非法") from exc
    if updated_at < created_at:
        raise StorageBackupConfigurationError("删除墓碑账本更新时间不得早于创建时间")
    if any(left >= right for left, right in pairwise(map(tombstone_key, tombstones))):
        raise StorageBackupConfigurationError("删除墓碑账本记录必须唯一并按稳定键排序")
    if any(item.deleted_at > updated_at for item in tombstones):
        raise StorageBackupConfigurationError("删除墓碑时间不得晚于账本更新时间")
    try:
        ocr_entries = validated_ocr_records(data.ocr_records, updated_at)
    except StorageBackupIntegrityError as error:
        raise StorageBackupConfigurationError("OCR 删除账本写入模型非法") from error
    return replace(data, created_at=created_at, updated_at=updated_at, tombstones=tombstones, ocr_records=ocr_entries)


def _validate_ledger_binding(database_id: str, storage_generation: str) -> None:
    """读写均只接受存储控制面引用，不能把非法调用参数作为账本预期身份。"""
    if not is_managed_storage_reference(database_id) or not is_managed_storage_reference(storage_generation):
        raise StorageBackupConfigurationError("删除墓碑账本数据库谱系非法")


def tombstone_key(item: DeletionTombstone) -> tuple[str, str]:
    """账本按授权空间和会话引用排序，该组合也唯一标识一条删除记录。"""
    return item.authorization_space_ref, item.conversation_id
