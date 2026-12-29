"""知识存储说明的实例内入口；只依赖 wheel，宿主负责安装记录、镜像与作业网络绑定。"""

from __future__ import annotations

import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, TypeGuard, get_args

from agent_contracts.deployment.storage.descriptions import DESCRIPTION_KINDS, DescriptionCatalog

if TYPE_CHECKING:
    from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1


DescriptionStore = Literal["postgres", "qdrant"]
DescriptionCommand = Literal["list", "show", "check", "sync"]


def _is_store(value: object) -> TypeGuard[DescriptionStore]:
    return value in get_args(DescriptionStore)


def _is_command(value: object) -> TypeGuard[DescriptionCommand]:
    return value in get_args(DescriptionCommand)


@dataclass(frozen=True, slots=True)
class DescriptionRequest:
    """宿主与实例作业共用的固定请求范围；同步不支持对象筛选。"""

    store: DescriptionStore
    command: DescriptionCommand
    apply: bool
    identity: str
    kind: str
    query: str


def parse_description_request(value: object) -> DescriptionRequest:
    """在 Secret 或网络操作前拒绝未知字段、筛选和写入组合。"""
    if not isinstance(value, dict) or set(value) != {"store", "command", "apply", "identity", "kind", "query"}:
        raise ValueError("database_description_request_invalid")
    store, command = value["store"], value["command"]
    if not _is_store(store) or not _is_command(command):
        raise ValueError("database_description_operation_invalid")
    if type(value["apply"]) is not bool or value["apply"] and command != "sync":
        raise ValueError("database_description_apply_invalid")
    if any(not isinstance(value[key], str) or "\0" in value[key] for key in ("identity", "kind", "query")):
        raise ValueError("database_description_filter_invalid")
    if value["kind"] not in ("", *DESCRIPTION_KINDS):
        raise ValueError("database_description_kind_invalid")
    if command not in {"list", "show"} and any(value[key] for key in ("identity", "kind", "query")):
        raise ValueError("database_description_sync_scope_invalid")
    identity = value["identity"]
    if (command == "show" and not identity.strip()) or (command != "show" and identity):
        raise ValueError("database_description_identity_invalid")
    return DescriptionRequest(
        store, command, value["apply"], identity, value["kind"], value["query"],
    )


def execute_description_operation(
    *, endpoints: KnowledgeServiceEndpointsV1, request: DescriptionRequest,
) -> dict[str, object]:
    """在原实例网络使用固定 Secret 核验或同步，不读取宿主安装记录或建立存储结构。"""
    from dataclasses import asdict

    from knowledge_base.adapters.postgres.connection import open_postgres_transaction_connection
    from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
    from knowledge_base.adapters.postgres.descriptions import (
        CollectionRegistrationNotReady,
        inspect_postgres_descriptions,
        inspect_postgres_structure,
        postgres_descriptions,
        registered_description_collections,
        sync_postgres_descriptions,
    )

    apply = request.command == "sync" and request.apply
    with (
        open_postgres_transaction_connection(PostgresCredentialProfileV1.MIGRATOR, endpoints=endpoints) as connection,
        connection.transaction(),
    ):
        with connection.cursor() as cursor:
            if apply and request.store == "postgres":
                cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            else:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            cursor.execute("SET LOCAL statement_timeout = '5min'")
            cursor.execute("SET LOCAL lock_timeout = '10s'")
        inspected = inspect_postgres_descriptions(connection) if request.store == "postgres" else None
        structure = inspected if inspected is not None else inspect_postgres_structure(connection)
        result: dict[str, object] = {
            "store": request.store,
            "structure_status": structure.status,
            "expected_structure_identity": structure.structure_identity,
            "structure_difference": asdict(structure.structure_difference),
            "coverage_status": "not_verified",
            "metadata_status": "not_verified",
            "applied_count": 0,
        }
        if inspected is not None:
            catalog = postgres_descriptions()
            dictionary_only = catalog.select(kind="role")
            result.update(
                description_digest=catalog.digest,
                native_object_count=len(inspected.objects),
                dictionary_only_count=len(dictionary_only),
                coverage_status="complete" if inspected.difference.complete else "incomplete",
                metadata_status="different" if inspected.difference.changed else "current",
                difference=inspected.difference.to_document(),
            )
        else:
            result["prerequisite_store"] = "postgres"
        if structure.status != "current":
            result["status"] = "incomplete"
            result["reason"] = (
                "结构未就绪，未同步任何说明" if inspected is not None else "知识库结构前置检查未通过，集合尚未核验"
            )
            return result
        if request.store == "qdrant":
            try:
                registered = registered_description_collections(connection)
            except CollectionRegistrationNotReady as error:
                result.update(status="incomplete", registration_status="not_verified", reason=str(error))
                return result
        elif apply:
            synced = sync_postgres_descriptions(connection, apply=True)
            result.update(
                applied_count=synced.applied_count,
                metadata_status="different" if synced.remaining_difference.changed else "current",
                before_difference=synced.difference.to_document(),
                difference=synced.remaining_difference.to_document(),
            )
        if inspected is not None and request.command in {"list", "show"}:
            facts = {item.observed.key: item for item in inspected.objects}
            descriptions = DescriptionCatalog(
                "postgres", (*inspected.descriptions, *dictionary_only), catalog.digest,
            )
            result["objects"] = [
                {**item.to_document(), "structure": asdict(facts[item.key]) if item.key in facts else None}
                for item in descriptions.select(identity=request.identity, kind=request.kind, query=request.query)
            ]
    if request.store == "postgres":
        return result
    from pathlib import Path

    from agent_contracts.deployment.runtime_layout import CONTAINER_SECRET_ROOT_PATH
    from knowledge_base.adapters.qdrant.control_client import QdrantControlClientV1
    from knowledge_base.adapters.qdrant.descriptions import (
        qdrant_descriptions,
        sync_qdrant_descriptions,
    )
    from knowledge_base.adapters.qdrant.protocol import read_stable_secret

    client = QdrantControlClientV1(
        endpoints=endpoints,
        management_key=read_stable_secret(Path(CONTAINER_SECRET_ROOT_PATH / "qdrant_management_api_key")),
    )
    return {
        **sync_qdrant_descriptions(client, registered.kinds, required=registered.required, apply=apply),
        "structure_identity": structure.structure_identity,
        "objects": [
            item.to_document()
            for item in qdrant_descriptions().select(identity=request.identity, kind=request.kind, query=request.query)
        ] if request.command in {"list", "show"} else [],
    }


def main(argv: Sequence[str] | None = None) -> int:
    """接收宿主绑定的端点及严格请求 JSON；观察结果由宿主命令决定业务退出码。"""
    from agent_contracts.foundation.strict_json import loads_strict_json
    from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1

    arguments = list(sys.argv[1:] if argv is None else argv)
    try:
        if len(arguments) != 2:
            raise ValueError("database_description_arguments_invalid")
        request = parse_description_request(loads_strict_json(arguments[1]))
        endpoints = KnowledgeServiceEndpointsV1.from_json_object(loads_strict_json(arguments[0]))
        result = execute_description_operation(endpoints=endpoints, request=request)
    except (OSError, ValueError, RuntimeError) as error:
        print(json.dumps({"status": "not_verified", "error_type": type(error).__name__}))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
