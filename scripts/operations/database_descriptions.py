"""按存储职责和完整对象身份查询中文说明；离线入口只读交付资源，不连接数据库。"""

from __future__ import annotations

import argparse
import asyncio
import json
from collections.abc import Sequence
from dataclasses import asdict
from importlib.resources import files
from pathlib import Path

from agent_contracts.deployment.postgres_roles import ApplicationPostgresDomain, application_role_contracts
from agent_contracts.deployment.storage.descriptions import (
    DATABASE_DESCRIPTION_RESOURCES,
    DESCRIPTION_KINDS,
    DescriptionCatalog,
    parse_description_catalog,
)
from agent_contracts.release_identity import APPLICATION_VERSION


class DescriptionOperationError(ValueError):
    """只携带固定运维提示，不包含连接凭据或外部配置原文。"""


def load_catalogs(store: str | None = None) -> tuple[tuple[DescriptionCatalog, ...], tuple[str, ...]]:
    """读取选定资源；未安装可选工作台时明确报告 unavailable，其余生产查询继续可用。"""
    catalogs: list[DescriptionCatalog] = []
    unavailable: list[str] = []
    names = (store,) if store is not None else tuple(DATABASE_DESCRIPTION_RESOURCES)
    for name in names:
        declaration = DATABASE_DESCRIPTION_RESOURCES[name]
        package, *parts = declaration.package.split(".")
        try:
            # 从发行包根读取资源，离线查询不执行存储适配器的初始化代码。
            resource = files(package).joinpath(*parts, declaration.filename)
        except ModuleNotFoundError as error:
            if declaration.package != "business_workbench" or error.name != declaration.package:
                raise
            unavailable.append(name)
            continue
        catalogs.append(parse_description_catalog(resource.read_bytes(), store=name))
    return tuple(catalogs), tuple(unavailable)


def _offline_result(arguments: argparse.Namespace) -> tuple[dict[str, object], int]:
    """使用同一次资源检查或对象查询生成离线报告与退出码。"""
    catalogs, unavailable = load_catalogs(arguments.store)
    document: dict[str, object] = {"source_version": APPLICATION_VERSION, "mode": "offline"}
    if arguments.command == "check":
        stores = [check_offline(catalog) for catalog in catalogs]
        failed = any(report.get("coverage_status") == "incomplete" for report in stores)
    else:
        document.update(structure_status="not_verified", metadata_status="not_verified")
        identity = getattr(arguments, "identity", "")
        stores = [
            {
                "store": catalog.store,
                "description_digest": catalog.digest,
                "objects": [item.to_document() for item in catalog.select(
                    identity=identity, kind=arguments.kind, query=arguments.query,
                )],
            }
            for catalog in catalogs
        ]
        failed = arguments.command == "show" and not any(report["objects"] for report in stores)
    document.update(unavailable=list(unavailable), stores=stores)
    return document, int(failed or arguments.store in unavailable)


def _application_schema(store: str) -> tuple[ApplicationPostgresDomain, int, str]:
    """按说明登记的职责域读取安装版本及指纹。"""
    domain = DATABASE_DESCRIPTION_RESOURCES[store].application_domain
    if domain is None:
        raise DescriptionOperationError("选定存储不是应用 PostgreSQL 域")
    from scripts.operations.application_schema import application_schema_bundle

    bundle = application_schema_bundle(domain)
    return domain, bundle.version, bundle.fingerprint


def offline_description_coverage(catalog: DescriptionCatalog) -> dict[str, object]:
    """按可离线枚举的对象核对说明覆盖，PostgreSQL 的实际对象取自现场目录。"""
    if catalog.store != "qdrant":
        reason = ("完整子对象覆盖需要 check --live 的 PostgreSQL 系统目录" if catalog.store == "postgres"
                  else "完整对象覆盖需要 check --live 的应用 PostgreSQL 目录")
        return {"coverage_status": "not_verified", "reason": reason}

    from knowledge_base.adapters.qdrant.collection_schema import (
        QDRANT_CREDENTIAL_PAYLOAD_FIELDS_V1,
        QDRANT_PAYLOAD_INDEX_FIELDS_V1,
        QDRANT_POINT_PAYLOAD_FIELDS_V1,
        expected_collection_schema_v1,
    )

    schema = expected_collection_schema_v1()
    vectors, sparse_vectors = schema["vectors"], schema["sparse_vectors"]
    if not isinstance(vectors, dict) or not isinstance(sparse_vectors, dict):
        raise DescriptionOperationError("Qdrant 固定向量模板格式无效")
    expected = {
        ("collection", "retrieval"),
        ("collection", "credentials"),
        *(("vector", "retrieval." + name) for name in vectors),
        *(("vector", "retrieval." + name) for name in sparse_vectors),
        *(("payload", "retrieval." + name) for name in QDRANT_POINT_PAYLOAD_FIELDS_V1),
        *(("index", "retrieval." + name) for name in QDRANT_PAYLOAD_INDEX_FIELDS_V1),
        *(("payload", "credentials." + name) for name in QDRANT_CREDENTIAL_PAYLOAD_FIELDS_V1),
    }
    actual = {item.key for item in catalog.objects}
    return {
        "coverage_status": "complete" if actual == expected else "incomplete",
        "missing": sorted(expected - actual),
        "dangling": sorted(actual - expected),
    }


def check_offline(catalog: DescriptionCatalog) -> dict[str, object]:
    """报告交付资源、预期结构身份及可离线核对的对象覆盖。"""
    result: dict[str, object] = {
        "store": catalog.store,
        "description_digest": catalog.digest,
        "structure_status": "not_verified",
        "metadata_status": "not_verified",
        "resource_status": "valid",
        "object_count": len(catalog.objects),
    }
    if DATABASE_DESCRIPTION_RESOURCES[catalog.store].application_domain is not None:
        domain, version, fingerprint = _application_schema(catalog.store)
        result.update(domain=domain, expected_schema_version=version, expected_structure_identity=fingerprint)
    elif catalog.store == "postgres":
        from knowledge_base.adapters.postgres.migrations import locked_catalog_identity_digest

        result["expected_structure_identity"] = "sha256:" + locked_catalog_identity_digest().hex()
    result.update(offline_description_coverage(catalog))
    return result


async def _inspect_application(arguments: argparse.Namespace) -> dict[str, object]:
    """独立读身份只观察；原迁移身份在显式 sync 中发布，双方均绑定当前实例。"""
    catalogs, unavailable = load_catalogs(arguments.store)
    if unavailable:
        raise DescriptionOperationError("选定存储的可选组件未安装")
    catalog = catalogs[0]

    from app.infrastructure.postgres import PostgresDatabase, load_postgres_profile
    from app.infrastructure.postgres.connection import open_installation_transaction
    from app.infrastructure.postgres.descriptions import inspect_application_descriptions, sync_application_descriptions

    domain, version, fingerprint = _application_schema(catalog.store)
    syncing = arguments.command == "sync"
    secret = arguments.application_migration_profile if syncing else arguments.application_reader_profile
    if secret is None or not secret.is_absolute():
        raise DescriptionOperationError(
            "应用说明同步必须显式绑定 --application-migration-profile 原迁移 Secret"
            if syncing else "应用现场查询必须显式绑定 --application-reader-profile 绝对只读 Secret"
        )
    profile = await asyncio.to_thread(load_postgres_profile, secret)
    if syncing:
        if profile.purpose != "migration":
            raise DescriptionOperationError("应用说明同步只能使用原安装迁移身份")
    elif profile.purpose != "read_only" or domain != "app_ops" and profile.domain != domain:
        raise DescriptionOperationError("应用说明只能使用所选域的独立只读身份；app_ops 可沿用同实例读身份")
    if arguments.workbench_config is not None:
        from app.composition.workbench.installation import load_bound_installation

        installed = load_bound_installation(arguments.workbench_config, require_frontend_identity=False)
        if (profile.instance_id, profile.database_id, profile.storage_generation) != (
            installed.storage_instance_id,
            installed.application_postgres_secrets.database_id,
            installed.storage_generation,
        ):
            raise DescriptionOperationError("应用 PostgreSQL 说明身份与原安装不一致")
        secrets = [
            getattr(installed.application_postgres_secrets, name)
            for name, identity in application_role_contracts("workbench").items()
            if identity == (profile.domain, profile.purpose)
        ]
        if secret not in secrets:
            raise DescriptionOperationError("工作台职责 Secret 路径与原安装不一致")
    synced = None
    if syncing:
        async with open_installation_transaction(profile) as transaction:
            if not arguments.apply:
                await transaction.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            synced = await sync_application_descriptions(
                transaction, profile=profile, domain=domain, version=version,
                fingerprint=fingerprint, catalog=catalog, apply=arguments.apply,
            )
            inspected = synced.inspection
    else:
        async with PostgresDatabase(profile) as database:
            inspected = await inspect_application_descriptions(
                database, domain=domain, version=version, fingerprint=fingerprint, catalog=catalog,
            )
    remaining = inspected.difference if synced is None else synced.remaining_difference
    dictionary_only = tuple(item for item in catalog.objects if item.kind in {"role", "connection_function"})
    result: dict[str, object] = {
        "store": catalog.store,
        "domain": domain,
        "instance_id": profile.instance_id,
        "database_id": profile.database_id,
        "storage_generation": profile.storage_generation,
        "structure_status": inspected.status,
        "schema_version": inspected.version,
        "description_digest": catalog.digest,
        "native_object_count": len(inspected.objects),
        "dictionary_only_count": len(dictionary_only),
        "coverage_status": "complete" if remaining.complete else "incomplete",
        "metadata_status": "different" if remaining.changed else "current",
        "applied_count": 0 if synced is None else synced.applied_count,
        "difference": remaining.to_document(),
        "objects": [],
    }
    if arguments.command in {"show", "list"}:
        selected = DescriptionCatalog(
            catalog.store, (*inspected.descriptions.objects, *dictionary_only), catalog.digest,
        ).select(identity=getattr(arguments, "identity", ""), kind=arguments.kind, query=arguments.query)
        if selected:
            facts = {item.key: item for item in inspected.objects}
            result["objects"] = [
                {**item.to_document(), "structure": asdict(fact) if (fact := facts.get(item.key)) is not None else None}
                for item in selected
            ]
    if synced is not None and arguments.apply:
        result["before_difference"] = inspected.difference.to_document()
    return result


def _inspect_knowledge(arguments: argparse.Namespace) -> dict[str, object]:
    """宿主读取原安装记录，由既有实例网络中的固定镜像作业执行说明操作。"""
    if arguments.instance_config is None:
        raise DescriptionOperationError("PostgreSQL/Qdrant 现场操作必须绑定 --instance-config 原知识安装记录")
    from deploy.knowledge_base.install_linux import KnowledgeInstallation, run_database_description_job

    installation = KnowledgeInstallation.read_installed(arguments.instance_config)
    return run_database_description_job(installation, {
        "store": arguments.store, "command": arguments.command, "apply": getattr(arguments, "apply", False),
        "identity": getattr(arguments, "identity", ""), "kind": getattr(arguments, "kind", ""),
        "query": getattr(arguments, "query", ""),
    })


def main(argv: Sequence[str] | None = None) -> int:
    """查询默认离线；sync 默认预览，只有 --apply 才发布既有对象的原生元数据。"""
    parser = argparse.ArgumentParser(description="数据库对象中文说明查询")
    subcommands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("list", "列出说明"),
        ("show", "显示完整对象身份的说明"),
        ("check", "只读检查覆盖及现场差异"),
        ("sync", "预览说明差异；--apply 才实际同步"),
    ):
        command = subcommands.add_parser(name, help=help_text)
        command.add_argument("--store", choices=tuple(DATABASE_DESCRIPTION_RESOURCES))
        if name in {"list", "show"}:
            command.add_argument("--kind", choices=DESCRIPTION_KINDS, default="")
            command.add_argument("--query", default="", help="中文或英文关键词")
        command.add_argument("--live", action="store_true", help="查询已配置实例；须同时选择 --store")
        command.add_argument("--instance-config", type=Path, help="现有知识实例 service-installation.json")
        command.add_argument("--workbench-config", type=Path, help="现有工作台安装配置")
        command.add_argument("--application-reader-profile", type=Path, help="应用域独立只读 PostgreSQL Secret")
        command.add_argument(
            "--application-migration-profile", type=Path, help="原应用安装的迁移 PostgreSQL Secret，仅用于 sync",
        )
        if name == "show":
            command.add_argument("identity", help="包含所属关系或参数类型的完整身份")
        if name == "sync":
            command.add_argument("--apply", action="store_true", help="实际写入 PostgreSQL/Qdrant 原生元数据")
    arguments = parser.parse_args(argv)
    if arguments.command == "show" and not arguments.identity.strip():
        parser.error("show 需要非空的完整对象身份")
    live = (
        arguments.live or arguments.command == "sync"
        or arguments.instance_config is not None
        or arguments.workbench_config is not None
        or arguments.application_reader_profile is not None
        or arguments.application_migration_profile is not None
    )
    if live and arguments.store is None:
        parser.error("现场操作必须显式选择 --store")
    knowledge_store = (
        arguments.store is not None and DATABASE_DESCRIPTION_RESOURCES[arguments.store].application_domain is None
    )
    if knowledge_store and (
        arguments.workbench_config is not None or arguments.application_reader_profile is not None
        or arguments.application_migration_profile is not None
    ):
        parser.error("知识存储只接受 --instance-config，不接受应用工作台配置")
    if not knowledge_store and arguments.instance_config is not None:
        parser.error("应用 PostgreSQL 域不接受知识库 --instance-config")
    if arguments.application_migration_profile is not None and arguments.command != "sync":
        parser.error("应用迁移身份仅用于 sync；现场查询须使用独立只读身份")
    if arguments.command == "sync" and arguments.application_reader_profile is not None:
        parser.error("应用 sync 使用原迁移身份，不接受只读 Secret")
    try:
        if live:
            report = _inspect_knowledge(arguments) if knowledge_store else asyncio.run(_inspect_application(arguments))
            document = {"source_version": APPLICATION_VERSION, "mode": "live", **report}
            exit_code = int(
                report.get("status") == "incomplete"
                or (arguments.command == "check" and report.get("status") == "different")
                or report.get("structure_status") in {"structure_drift", "uninitialized"}
                or report.get("coverage_status") == "incomplete"
                or (arguments.command == "check" and report.get("metadata_status") == "different")
                or (arguments.command == "show" and not report.get("objects"))
            )
        else:
            document, exit_code = _offline_result(arguments)
    except DescriptionOperationError as error:
        print(json.dumps(
            {"store": arguments.store, "status": "not_verified", "reason": str(error)}, ensure_ascii=False,
        ))
        return 1
    except (OSError, ValueError, RuntimeError) as error:
        from deploy.temporary_container import TemporaryContainerCleanupError

        # 配置异常可能带有原输入；仅清理异常额外返回已验证的容器身份。
        failure: dict[str, object] = {
            "store": arguments.store,
            "status": "not_verified",
            "coverage_status": "not_verified",
            "metadata_status": "not_verified",
            "error_type": type(error).__name__,
            "reason": "资源、实例配置或连接校验未通过；请核对所选实例记录、获准运行网络及固定凭据挂载",
        }
        if isinstance(error, TemporaryContainerCleanupError):
            failure.update(
                cleanup_status="unknown", container_id=error.container_id,
                reason="一次性维护容器尚未证明缺席；保留本次凭据副本，按完整容器 ID 核对并完成清理后再重试",
            )
        print(json.dumps(failure, ensure_ascii=False))
        return 1
    print(json.dumps(document, ensure_ascii=False, indent=2))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
