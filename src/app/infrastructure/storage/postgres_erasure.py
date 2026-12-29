"""把在线删除与关系重写、WAL退休分开取证；不把DELETE或VACUUM返回值当作物理证明。"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from app.infrastructure.async_io import BlockingIoRunnerPort
from app.infrastructure.postgres import PostgresDatabase, open_maintenance_connection, utc_microseconds
from app.infrastructure.storage.errors import StorageBackupIntegrityError
from host_filesystem.path_safety import has_redirect_path_component

_RELATION = re.compile(r"base/[0-9]+/[0-9]+\Z")
_WAL = re.compile(r"[0-9A-F]{24}(?:\.partial)?\Z")


def digest_records(value: dict[str, object]) -> str:
    """为规范物理清理观察生成带算法前缀的 SHA-256 摘要。"""
    return "sha256:" + hashlib.sha256(canonical_json_bytes_v1(value)).hexdigest()


@dataclass(frozen=True, slots=True)
class ErasureFilesystem:
    """来自root资源清单的真实PGDATA及设备/inode；不接受业务请求或数据库返回的任意路径。"""

    pgdata: Path
    device: int
    inode: int

    def verify(self) -> None:
        """核对 PGDATA 的规范路径、设备和 inode 及主版本，拒绝替换目录。"""
        if not self.pgdata.is_absolute() or has_redirect_path_component(self.pgdata):
            raise StorageBackupIntegrityError("物理清理数据目录身份无效")
        info = self.pgdata.stat(follow_symlinks=False)
        if (not stat.S_ISDIR(info.st_mode) or (info.st_dev, info.st_ino) != (self.device, self.inode)
                or (self.pgdata / "PG_VERSION").read_bytes() != b"18\n"):
            raise StorageBackupIntegrityError("物理清理数据目录已替换")

    def require_retired(self, relations: tuple[str, ...], wal_fence: str) -> str:
        """逐个读取旧关系所有fork/segment与在线WAL目录，残留即拒绝完成。"""
        self.verify()
        for name in relations:
            if _RELATION.fullmatch(name) is None:
                raise StorageBackupIntegrityError("不支持外部tablespace或未知关系路径")
            old = self.pgdata / name
            if has_redirect_path_component(old.parent):
                raise StorageBackupIntegrityError("关系目录含重定向")
            pattern = re.compile(re.escape(old.name) + r"(?:_(?:fsm|vm|init))?(?:\.[0-9]+)?\Z")
            if any(pattern.fullmatch(entry) for entry in os.listdir(old.parent)):
                raise StorageBackupIntegrityError("旧关系文件尚未退休")
        if re.fullmatch(r"[0-9A-F]{24}", wal_fence) is None:
            raise StorageBackupIntegrityError("WAL退休边界非法")
        wal_root = self.pgdata / "pg_wal"
        if has_redirect_path_component(wal_root):
            raise StorageBackupIntegrityError("WAL目录不能重定向")
        cutoff = int(wal_fence[8:], 16)
        names = sorted(os.listdir(wal_root))
        if any(_WAL.fullmatch(name) and int(name[8:24], 16) <= cutoff for name in names):
            raise StorageBackupIntegrityError("旧在线WAL仍在保留窗口")
        self.verify()
        return digest_records({"relations_absent": list(relations), "wal_retired_through": wal_fence})


class PostgresPhysicalErasure:
    """显式维护身份重写本schema；已开始的义务可对账续行，不接受新的范围覆盖旧记录。"""

    def __init__(self, database: PostgresDatabase, files: ErasureFilesystem, runner: BlockingIoRunnerPort) -> None:
        self.database, self.files, self.runner = database, files, runner
        if (database.profile.purpose != "maintenance"
                or database.profile.domain not in {"app_core", "wb_upload", "wb_ocr"}):
            raise StorageBackupIntegrityError("物理清理需要专用维护身份")

    async def execute(self, operation_ref: str, cleanup_revision: int, *, deadline: float) -> dict[str, object]:
        """每条关系一个有界VACUUM FULL；WAL退休最多32次切段，超限保持待完成。"""
        await self.runner.run(self.files.verify)
        profile = self.database.profile
        identity = self._identity_digest()
        async with self.database.transaction(deadline=deadline) as transaction:
            await transaction.lock("physical-erasure", profile.domain)
            original = await transaction.fetch_one(
                "SELECT * FROM app_ops.physical_erasure_runs WHERE domain=%s AND operation_ref=%s "
                "AND database_identity_digest=%s FOR UPDATE", (profile.domain, operation_ref, identity),
            )
            if original is None:
                rows = await transaction.fetch_all(
                    "WITH base AS (SELECT c.oid,c.reltoastrelid FROM pg_catalog.pg_class c "
                    "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
                    "WHERE n.nspname=%s AND c.relkind='r' AND c.relpersistence='p'), "
                    "relations AS (SELECT oid FROM base UNION SELECT reltoastrelid FROM base WHERE reltoastrelid<>0 "
                    "UNION SELECT i.indexrelid FROM pg_catalog.pg_index i WHERE i.indrelid IN "
                    "(SELECT oid FROM base UNION SELECT reltoastrelid FROM base)) "
                    "SELECT pg_catalog.pg_relation_filepath(oid) AS path FROM relations ORDER BY path",
                    (profile.domain,),
                )
                paths = tuple(row["path"] for row in rows)
                if not paths or any(not isinstance(path, str) or _RELATION.fullmatch(path) is None for path in paths):
                    raise StorageBackupIntegrityError("物理清理关系目录不在受管闭集")
                inventory = canonical_json_bytes_v1({"paths": list(paths)})
                await transaction.execute(
                    "INSERT INTO app_ops.physical_erasure_runs(domain,operation_ref,cleanup_revision,"
                    "database_identity_digest,relation_inventory) VALUES(%s,%s,%s,%s,%s)",
                    (profile.domain, operation_ref, cleanup_revision, identity, inventory),
                )
            else:
                if (original["cleanup_revision"], original["database_identity_digest"]) != (cleanup_revision, identity):
                    raise StorageBackupIntegrityError("物理清理义务绑定发生变化")
        if original is not None and original["completed_at_us"] is not None:
            # 重试不能改变已交付的关系清单和WAL边界；独立回读失败应诊断，不冒充同一证明。
            return await self.observe(operation_ref, cleanup_revision, deadline=deadline)
        # DDL不能置于业务事务；持有同一专用连接的session锁保证相同schema重写互斥。
        async with open_maintenance_connection(profile, deadline=deadline) as connection:
            await connection.fetch_all(
                "SELECT pg_catalog.pg_advisory_lock(hashtextextended(%s,0))", ("physical-erasure:" + profile.domain,),
            )
            settings = await connection.fetch_all(
                "SELECT current_setting('wal_recycle') AS recycle,current_setting('wal_init_zero') AS zeros,"
                "current_setting('archive_mode') AS archive,"
                "(SELECT count(*) FROM pg_catalog.pg_replication_slots) AS slots"
            )
            if not settings or tuple(settings[0][key] for key in ("recycle", "zeros", "archive", "slots")) != (
                "off", "on", "off", 0,
            ):
                raise StorageBackupIntegrityError("WAL退休要求禁用回收/归档、启用清零且无复制槽")
            tables = await connection.fetch_all(
                "SELECT c.relname FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n "
                "ON n.oid=c.relnamespace WHERE n.nspname=%s AND c.relkind='r' ORDER BY c.relname", (profile.domain,),
            )
            for table in tables:
                await connection.rewrite_table(table["relname"])
            fence = await connection.fetch_all("SELECT pg_catalog.pg_walfile_name(pg_current_wal_insert_lsn()) AS name")
            wal_fence = fence[0]["name"]
            async with self.database.transaction(deadline=deadline) as transaction:
                await transaction.execute(
                    "UPDATE app_ops.physical_erasure_runs SET wal_fence=%s WHERE domain=%s AND operation_ref=%s "
                    "AND database_identity_digest=%s", (wal_fence, profile.domain, operation_ref, identity),
                )
            for iteration in range(32):
                if time.monotonic() >= deadline:
                    raise StorageBackupIntegrityError("WAL退休维护预算耗尽")
                await connection.checkpoint_and_switch_wal(operation_ref, identity)
                try:
                    return await self.observe(operation_ref, cleanup_revision, deadline=deadline)
                except StorageBackupIntegrityError as error:
                    if str(error) != "旧在线WAL仍在保留窗口" or iteration == 31:
                        raise
        raise StorageBackupIntegrityError("物理清理没有完成证据")

    async def observe(self, operation_ref: str, cleanup_revision: int, *, deadline: float) -> dict[str, object]:
        """不同调用重新读数据库与真实目录；从旧证明复制成功布尔不能形成结果。"""
        async with self.database.transaction(deadline=deadline, read_only=True) as transaction:
            row = await transaction.fetch_one(
                "SELECT * FROM app_ops.physical_erasure_runs WHERE domain=%s AND operation_ref=%s "
                "AND database_identity_digest=%s",
                (self.database.profile.domain, operation_ref, self._identity_digest()),
            )
            if row is None or row["cleanup_revision"] != cleanup_revision or row["wal_fence"] is None:
                raise StorageBackupIntegrityError("物理清理记录尚未形成完整边界")
            value = loads_strict_json(bytes(row["relation_inventory"]).decode("utf-8"))
            if not isinstance(value, dict) or set(value) != {"paths"} or not isinstance(value["paths"], list):
                raise StorageBackupIntegrityError("物理清理记录格式无效")
            paths = tuple(value["paths"])
        retired = await self.runner.run(partial(self.files.require_retired, paths, row["wal_fence"]))
        now = datetime.now(UTC)
        result: dict[str, object] = {
            "database_identity_digest": row["database_identity_digest"], "cleanup_revision": cleanup_revision,
            "relation_inventory_digest": "sha256:" + hashlib.sha256(bytes(row["relation_inventory"])).hexdigest(),
            "physical_inventory_digest": retired, "wal_retired_through": row["wal_fence"],
            "completed_at_us": utc_microseconds(now),
        }
        async with self.database.transaction(deadline=deadline) as transaction:
            await transaction.execute(
                "UPDATE app_ops.physical_erasure_runs SET completed_at_us=%s,evidence_manifest=%s "
                "WHERE domain=%s AND operation_ref=%s AND database_identity_digest=%s",
                (utc_microseconds(now), canonical_json_bytes_v1(result), self.database.profile.domain,
                 operation_ref, self._identity_digest()),
            )
            if self.database.profile.domain == "app_core":
                await transaction.execute(
                    "UPDATE app_core.physical_erasure_obligations SET state='wal_retired' "
                    "WHERE operation_ref=%s AND cleanup_revision=%s", (operation_ref, cleanup_revision),
                )
        return result

    def _identity_digest(self) -> str:
        profile = self.database.profile
        return digest_records({
            "instance_id": profile.instance_id, "database_id": profile.database_id,
            "storage_generation": profile.storage_generation,
        })
