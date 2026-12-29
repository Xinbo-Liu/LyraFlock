"""声明删除墓碑、账本数据与重放结果。

合同按归属分区与领域引用确定删除对象，不执行文件、PostgreSQL、密钥或环境 I/O；
事务和密码学实现由相邻模块负责。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import TypedDict


class StorageLineage(TypedDict):
    """唯一标识账本所属的数据库和存储世代。"""

    database_id: str
    storage_generation: str


@dataclass(frozen=True, slots=True)
class DeletionTombstone:
    """描述一个不得因恢复旧快照而复活的会话。

    属性:
        conversation_id（str）表示授权空间内唯一的会话引用。
        authorization_space_ref（str）表示删除发生时绑定该会话的来源绑定归属分区。
        deleted_at（datetime）表示首次确认删除的 UTC 时间，重放时采用最早时间。
        purged（bool）表示已持久登记永久删除决定；重放须物理清除，不能只恢复为回收状态。
    """

    conversation_id: str
    authorization_space_ref: str
    deleted_at: datetime
    purged: bool = False


@dataclass(frozen=True, slots=True)
class OcrDeletionRecord:
    """OCR 批次的最新删除或恢复事实；恢复旧备份时仍遵从当前已确认状态。"""

    batch_ref: str
    account_ref: str
    partition_ref: str
    deleted_at: datetime
    purged: bool = False
    restored_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class TombstoneReplayReport:
    """描述恢复发布前的删除墓碑重放结果。

    属性:
        ledger_count（int）表示通过认证并参与裁决的墓碑数量。
        matched_count（int）表示临时恢复库中存在对应会话的数量。
        newly_hidden_count（int）表示删除标记写入、更早删除时间更新或物理清除的会话数；
            仅取消关联任务而不改变会话删除状态时不计入。
    """

    ledger_count: int
    matched_count: int
    newly_hidden_count: int


@dataclass(frozen=True, slots=True)
class TombstoneLedgerData:
    """保存解密并严格验证后的墓碑账本元数据与记录。

    属性:
        database_id（str）表示恢复沿用的数据库谱系，不随实例物理位置变化。
        storage_generation（str）表示该数据库所属的存储代次。
        created_at（datetime）表示账本首次创建的 UTC 时间，后续认证更新保持不变。
        updated_at（datetime）表示最近一次新增、强化或撤销墓碑的 UTC 时间。
        tombstones（tuple[DeletionTombstone, ...]）表示按授权空间和会话引用稳定排序的唯一删除记录。
        ocr_records（tuple[OcrDeletionRecord, ...]）表示 OCR 最新删除或恢复事实，不混用会话身份。
    """

    created_at: datetime
    updated_at: datetime
    tombstones: tuple[DeletionTombstone, ...]
    ocr_records: tuple[OcrDeletionRecord, ...] = ()
    database_id: str = field(kw_only=True)
    storage_generation: str = field(kw_only=True)
