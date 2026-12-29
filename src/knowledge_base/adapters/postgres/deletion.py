"""固定 PostgreSQL 删除任务的物理维护与独立只读回查，不接收自由表名或文件路径。"""

from __future__ import annotations

import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from types import MappingProxyType

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1, require_uuidv7_v1
from knowledge_base.adapters.postgres.connection import (
    open_postgres_maintenance_connection_v1,
    open_postgres_transaction_connection,
)
from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
from knowledge_base.adapters.postgres.protocol import PostgresCursorPort
from knowledge_base.domain.execution.local_launcher import OneShotTaskInputV1
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1
from knowledge_base.domain.governance.deletion import POSTGRES_DELETION_RELATIONS_V1, POSTGRES_DELETION_TARGET_KINDS_V1

# 这里只登记目录删除 owner 实际可能改写的表；绝不把数据库返回值直接拼接成 SQL。
_REWRITE_SQL = MappingProxyType(
    {
        name: f"VACUUM (FULL) {name}"
        for name in POSTGRES_DELETION_RELATIONS_V1
    }
)
_RELATION_PATH = re.compile(r"base/[0-9]+/[0-9]+(?:_fsm|_vm|_init)?(?:\.[0-9]+)?")
_WAL_FILE = re.compile(r"[0-9A-F]{24}")
_SNAPSHOT_FIELDS = frozenset(
    {
        "schema_version",
        "obligation_ref",
        "target_kind",
        "target_ref",
        "preparation_ref",
        "relations",
        "remaining_relation_paths",
        "remaining_wal_files",
        "retirement_wal_file",
        "alias_absent",
        "target_absent",
    }
)


class PostgresDeletionError(RuntimeError):
    """任务、数据库准备事实或物理后置条件无法得到证明。"""


class PostgresDeletionPending(PostgresDeletionError):
    """该次有界维护已完成，但备份、并发维护或 WAL 保留仍阻止物理删除。"""


@dataclass(frozen=True, slots=True)
class _DeletionSnapshot:
    """一个新只读数据库事务回读的固定维护对象与当前残留。"""

    obligation_ref: str
    target_kind: str
    target_ref: str
    preparation_ref: str
    rewrite_relations: tuple[str, ...]
    remaining_paths: tuple[str, ...]
    remaining_wal: tuple[str, ...]
    retirement_wal_file: str | None
    alias_absent: bool
    target_absent: bool

    def result(self) -> Mapping[str, object]:
        """如实记录物理残留，成功或未完成均绑定同一准备事实和精确对象。

        返回:
            Mapping[str, object]: 独立观察可重新计算的五字段结果；存在残留时不得认定成功。
        """
        proof = {
            "schema_version": 1,
            "preparation_ref": self.preparation_ref,
            "obligation_ref": self.obligation_ref,
            "target_kind": self.target_kind,
            "target_ref": self.target_ref,
            "remaining_relation_paths": self.remaining_paths,
            "remaining_wal_files": self.remaining_wal,
            "retirement_wal_file": self.retirement_wal_file,
            "alias_absent": self.alias_absent,
        }
        return {
            "obligation_ref": self.obligation_ref,
            "target_kind": self.target_kind,
            "target_ref": self.target_ref,
            "target_absent": self.target_absent,
            "absence_probe_digest": "sha256:" + sha256(canonical_json_bytes_v1(proof)).hexdigest(),
        }


def run_postgres_deletion_once_v1(
    task_input: OneShotTaskInputV1,
    *,
    observation_only: bool,
    endpoints: KnowledgeServiceEndpointsV1,
) -> Mapping[str, object]:
    """只维护当前领取任务已删除的表；观察者单独连接并且完全不执行维护。

    参数:
        task_input（OneShotTaskInputV1）表示宿主验证并封存的当前一次任务完整身份。
        observation_only（bool）表示独立观察模式；该模式只回查数据库后置条件。
        endpoints（KnowledgeServiceEndpointsV1）表示同一固定任务 profile 已认证的内部端点。

    返回:
        Mapping[str, object]: 独立观察如实返回残留；维护执行只有无残留时才返回成功结果。
    """
    if type(observation_only) is not bool or not isinstance(endpoints, KnowledgeServiceEndpointsV1):
        raise PostgresDeletionError("postgres_deletion_execution_invalid")
    payload = task_input.task_input_object()
    if (task_input.task_code != "kb-deletion-once"
            or payload.get("target_kind") not in POSTGRES_DELETION_TARGET_KINDS_V1):
        raise PostgresDeletionError("postgres_deletion_task_invalid")
    require_uuidv7_v1(payload.get("obligation_ref"), field_name="obligation_ref")
    snapshot = _read_snapshot(task_input, endpoints)
    if observation_only or snapshot.target_absent:
        return snapshot.result()
    if snapshot.target_kind != "postgres_relation":
        raise PostgresDeletionPending("postgres_deletion_dependency_incomplete")
    with open_postgres_maintenance_connection_v1(endpoints=endpoints) as connection, connection.cursor() as cursor:
        _set_budget(cursor, task_input)
        # 与既有备份冻结使用同一把锁；会话结束由 PostgreSQL 自动释放，不新建调度服务。
        cursor.execute("SELECT pg_catalog.pg_try_advisory_lock(1230263115,1112944691)")
        acquired = cursor.fetchone()
        if acquired is None or len(acquired) != 1 or acquired[0] is not True:
            raise PostgresDeletionPending("postgres_deletion_maintenance_busy")
        snapshot = _read_snapshot(task_input, endpoints)
        if snapshot.target_absent:
            return snapshot.result()
        for relation in snapshot.rewrite_relations:
            # 前一张表可能耗时；每张表维护前重新证明任务尚未取消、换代或完成。
            current = _read_snapshot(task_input, endpoints)
            if relation in current.rewrite_relations:
                _set_budget(cursor, task_input)
                cursor.execute(_REWRITE_SQL[relation])
        _set_budget(cursor, task_input)
        # VACUUM FULL 把旧文件延后至检查点 unlink；零长旧文件仍是待清理对象。
        cursor.execute("CHECKPOINT")
        _set_budget(cursor, task_input)
        # 逻辑删除之后仍可能有并发整页 WAL 镜像；只能在旧物理文件退出后固定截止。
        cursor.execute(
            "SELECT kb_control.record_postgres_deletion_retirement_v1(%s,%s,%s,%s::jsonb)",
            (
                task_input.outbox_ref,
                task_input.operation_ref,
                task_input.attempt_count,
                canonical_json_bytes_v1(payload).decode("utf-8"),
            ),
        )
        retirement = cursor.fetchone()
        if (
            retirement is None
            or len(retirement) != 1
            or not isinstance(retirement[0], str)
            or _WAL_FILE.fullmatch(retirement[0]) is None
        ):
            raise PostgresDeletionError("postgres_deletion_retirement_invalid")
        _set_budget(cursor, task_input)
        cursor.execute("SELECT pg_catalog.pg_switch_wal()")
        cursor.fetchone()
        _set_budget(cursor, task_input)
        cursor.execute("CHECKPOINT")
        # 不删除 WAL 文件、不丢弃复制槽、不改保留参数，也不在本轮无限轮询。
        final = _read_snapshot(task_input, endpoints)
        if not final.target_absent:
            raise PostgresDeletionPending("postgres_deletion_residue_present")
        return final.result()


def _set_budget(cursor: PostgresCursorPort, task_input: OneShotTaskInputV1) -> None:
    """每条维护语句消费同一单调截止，锁等待最多一秒，不扩大任务预算。"""
    remaining = (task_input.profile_deadline_boottime_ns - time.clock_gettime_ns(time.CLOCK_BOOTTIME)) // 1_000_000
    if remaining <= 0:
        raise PostgresDeletionPending("postgres_deletion_deadline_exhausted")
    cursor.execute("SELECT pg_catalog.set_config('statement_timeout',%s,false)", (str(min(remaining, 7_200_000)),))
    cursor.execute("SELECT pg_catalog.set_config('lock_timeout',%s,false)", (str(min(remaining, 1000)),))


def _read_snapshot(task_input: OneShotTaskInputV1, endpoints: KnowledgeServiceEndpointsV1) -> _DeletionSnapshot:
    """以封存业务输入回读同一领取任务；数据库协调信息不属于输入，不接受自报成功。"""
    if time.clock_gettime_ns(time.CLOCK_BOOTTIME) >= task_input.profile_deadline_boottime_ns:
        raise PostgresDeletionPending("postgres_deletion_deadline_exhausted")
    with (
        open_postgres_transaction_connection(
            PostgresCredentialProfileV1.CONTROL_SERVICE, endpoints=endpoints
        ) as connection,
        connection.transaction(),
        connection.cursor() as cursor,
    ):
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        _set_budget(cursor, task_input)
        cursor.execute(
            "SELECT kb_control.read_postgres_deletion_v1(%s,%s,%s,%s::jsonb)",
            (
                task_input.outbox_ref,
                task_input.operation_ref,
                task_input.attempt_count,
                canonical_json_bytes_v1(task_input.task_input_object()).decode("utf-8"),
            ),
        )
        row = cursor.fetchone()
        if row is None or len(row) != 1:
            raise PostgresDeletionError("postgres_deletion_snapshot_missing")
        if time.clock_gettime_ns(time.CLOCK_BOOTTIME) >= task_input.profile_deadline_boottime_ns:
            raise PostgresDeletionPending("postgres_deletion_deadline_exhausted")
        return _parse_snapshot(row[0], task_input.task_input_object())


def _parse_snapshot(value: object, payload: Mapping[str, object]) -> _DeletionSnapshot:
    """严格检查回读字段、静态关系闭集、准备引用和残留集合的一致性。"""
    if not isinstance(value, Mapping) or set(value) != _SNAPSHOT_FIELDS:
        raise PostgresDeletionError("postgres_deletion_snapshot_invalid")
    if type(value["schema_version"]) is not int or value["schema_version"] != 1:
        raise PostgresDeletionError("postgres_deletion_snapshot_invalid")
    for name in ("obligation_ref", "target_kind", "target_ref"):
        if value[name] != payload.get(name) or not isinstance(value[name], str):
            raise PostgresDeletionError("postgres_deletion_snapshot_mismatch")
    preparation = require_uuidv7_v1(value["preparation_ref"], field_name="preparation_ref")
    relations = value["relations"]
    if not isinstance(relations, list) or not 1 <= len(relations) <= len(_REWRITE_SQL):
        raise PostgresDeletionError("postgres_deletion_relations_invalid")
    paths = _strings(value["remaining_relation_paths"], _RELATION_PATH)
    wal = _strings(value["remaining_wal_files"], _WAL_FILE)
    retirement = value["retirement_wal_file"]
    if retirement is not None and (not isinstance(retirement, str) or _WAL_FILE.fullmatch(retirement) is None):
        raise PostgresDeletionError("postgres_deletion_retirement_invalid")
    rewrites: list[str] = []
    seen: set[str] = set()
    for relation in relations:
        if not isinstance(relation, Mapping) or set(relation) != {
            "relation_name",
            "relation_oid",
            "old_main_path",
            "current_main_path",
            "rewrite_required",
        }:
            raise PostgresDeletionError("postgres_deletion_relations_invalid")
        name, oid = relation["relation_name"], relation["relation_oid"]
        if (
            not isinstance(name, str)
            or name not in _REWRITE_SQL
            or name in seen
            or type(oid) is not int
            or not 0 < oid < 1 << 32
        ):
            raise PostgresDeletionError("postgres_deletion_relation_identity_invalid")
        seen.add(name)
        for key in ("old_main_path", "current_main_path"):
            if not isinstance(relation[key], str) or _RELATION_PATH.fullmatch(relation[key]) is None:
                raise PostgresDeletionError("postgres_deletion_relation_path_invalid")
        required = relation["rewrite_required"]
        if type(required) is not bool or required != (
            relation["old_main_path"] in paths and relation["current_main_path"] == relation["old_main_path"]
        ):
            raise PostgresDeletionError("postgres_deletion_rewrite_state_invalid")
        if required:
            rewrites.append(name)
    absent, alias_absent = value["target_absent"], value["alias_absent"]
    if (
        type(absent) is not bool
        or type(alias_absent) is not bool
        or absent != (retirement is not None and not paths and not wal and alias_absent)
    ):
        raise PostgresDeletionError("postgres_deletion_absence_invalid")
    return _DeletionSnapshot(
        str(value["obligation_ref"]),
        str(value["target_kind"]),
        str(value["target_ref"]),
        preparation,
        tuple(rewrites),
        paths,
        wal,
        retirement,
        alias_absent,
        absent,
    )


def _strings(value: object, pattern: re.Pattern[str]) -> tuple[str, ...]:
    """拒绝数据库返回的重复、非文本和不属于固定目录格式的残留名称。"""
    if not isinstance(value, list) or any(
        not isinstance(item, str) or pattern.fullmatch(item) is None for item in value
    ):
        raise PostgresDeletionError("postgres_deletion_residue_identity_invalid")
    result = tuple(value)
    if len(set(result)) != len(result):
        raise PostgresDeletionError("postgres_deletion_residue_identity_invalid")
    return result
