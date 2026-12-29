"""应用 PostgreSQL 安装输入的读取与绑定投影，供部署控制面和首装执行器共用。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import fields
from pathlib import Path
from typing import Any

from agent_contracts.deployment.postgres_roles import application_role_contracts
from agent_contracts.deployment.runtime_layout import LOCAL_CONTROL_PATH, RUNTIME_GID, RUNTIME_UID
from deploy.application_postgres import ApplicationPostgresBinding, _private_document, application_postgres_binding_path
from host_filesystem.path_safety import has_redirect_path_component

INSTALL_CONFIGURATION_NAME = "application-postgres-install.json"


def installation_configuration_path(instance_root: Path) -> Path:
    """固定每实例安装输入，控制面不能从环境或历史活动指针发现数据库。"""
    return instance_root / LOCAL_CONTROL_PATH / INSTALL_CONFIGURATION_NAME


def load_installation_configuration(path: Path) -> tuple[dict[str, Any], str]:
    """读取 root 私密安装请求，完整字段闭集在首次任何写入之前验证。"""
    value, digest = _private_document(path)
    expected = {
        "format",
        "instance_root",
        "application",
        "resources_manifest",
        "resources",
        "connection",
        "governance",
        "backup",
        "maintenance",
        "capacity",
        "operation_lock",
        "operation_lock_gid",
        "postgres_project_name",
        "docker_executable",
        "protected_instances_file",
        "protected_instances_sha256",
    }
    if set(value) != expected or value["format"] != "lyraflockApplicationPostgresInstall/v2":
        raise ValueError("postgres_install_configuration_invalid")
    root = installation_resource_path(value["instance_root"])
    if path != installation_configuration_path(root):
        raise ValueError("postgres_install_configuration_location_invalid")
    for name in ("application", "resources", "connection", "governance"):
        if not isinstance(value[name], dict):
            raise ValueError("postgres_install_configuration_invalid")
    if value["backup"] is not None and not isinstance(value["backup"], dict):
        raise ValueError("postgres_install_configuration_invalid")
    application = value["application"]
    assert isinstance(application, dict)
    kind = application.get("deployment_kind")
    if kind not in {"production", "workbench"}:
        raise ValueError("postgres_install_deployment_kind_invalid")
    for name in ("maintenance", "capacity"):
        if (kind == "production" and not isinstance(value[name], dict)
                or kind == "workbench" and value[name] is not None):
            raise ValueError("postgres_install_lifecycle_owner_invalid")
    if type(value["operation_lock_gid"]) is not int or value["operation_lock_gid"] < 1:
        raise ValueError("postgres_install_lock_identity_invalid")
    installation_resource_path(value["protected_instances_file"])
    if (not isinstance(value["protected_instances_sha256"], str)
            or re.fullmatch(r"[0-9a-f]{64}", value["protected_instances_sha256"]) is None):
        raise ValueError("postgres_install_protection_digest_invalid")
    return value, digest


def installation_resource_path(value: object) -> Path:
    """校验安装输入中的绝对资源路径，不允许路径经过重定向组件。"""
    if not isinstance(value, str):
        raise ValueError("postgres_install_path_invalid")
    path = Path(value)
    if not path.is_absolute() or has_redirect_path_component(path):
        raise ValueError("postgres_install_path_invalid")
    return path


def planned_application_postgres_binding(value: Mapping[str, Any], instance_root: Path) -> ApplicationPostgresBinding:
    """从安装请求投影待创建的绑定；占位摘要不代表资源已经登记或初始化。"""
    members = dict(value)
    expected = {field.name for field in fields(ApplicationPostgresBinding)} - {
        "path",
        "digest",
        "application_maintenance_binding_sha256",
        "application_maintenance_helper_sha256",
    }
    if set(members) != expected or not isinstance(members["profiles"], dict):
        raise ValueError("postgres_install_application_invalid")
    for name in (
        "python_executable",
        "code_root",
        "generation_binding",
        "backup_binding",
        "pgdata",
        "state_root",
        "cluster_password_file",
        "application_maintenance_binding",
        "application_maintenance_helper",
    ):
        # venv解释器最终链接允许存在，受保护目标在消费者启动前独立核验。
        if name in {"backup_binding", "application_maintenance_binding", "application_maintenance_helper"} and (
            members[name] is None
        ):
            continue
        if name == "python_executable":
            path = Path(members[name])
            if not path.is_absolute() or path.parent.resolve() != path.parent:
                raise ValueError("postgres_install_python_invalid")
            members[name] = path
        else:
            members[name] = installation_resource_path(members[name])
    members["profiles"] = {key: installation_resource_path(member) for key, member in members["profiles"].items()}
    if len(set(members["profiles"].values())) != len(members["profiles"]):
        raise ValueError("postgres_install_profile_path_reused")
    members["upload_root"] = (
        None if members["upload_root"] is None else installation_resource_path(members["upload_root"])
    )
    kind = members["deployment_kind"]
    if kind not in {"production", "workbench"}:
        raise ValueError("postgres_install_deployment_kind_invalid")
    if set(members["profiles"]) != set(application_role_contracts(kind)):
        raise ValueError("postgres_install_profile_set_invalid")
    if any(type(members[name]) is not int or members[name] < 1 for name in ("runtime_uid", "runtime_gid")):
        raise ValueError("postgres_install_runtime_identity_invalid")
    if kind == "production":
        if (
            (members["runtime_uid"], members["runtime_gid"]) != (RUNTIME_UID, RUNTIME_GID)
            or members["upload_root"] != members["state_root"] / "uploads"
            or members["application_maintenance_binding"] is None
            or members["application_maintenance_helper"] is None
        ):
            raise ValueError("postgres_install_production_binding_invalid")
    elif (members["application_maintenance_binding"] is not None
            or members["application_maintenance_helper"] is not None
            or members["upload_root"] != members["state_root"] / "uploads"
            or members["state_root"].is_relative_to(instance_root)
            or instance_root.is_relative_to(members["state_root"])
            or any(not path.is_relative_to(instance_root) for path in members["profiles"].values())):
        raise ValueError("postgres_install_workbench_binding_invalid")
    for name in ("instance_id", "database_id", "storage_generation", "container_name"):
        if not isinstance(members[name], str) or re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,127}", members[name]) is None:
            raise ValueError("postgres_install_identity_invalid")
    if members["instance_id"] not in members["container_name"]:
        raise ValueError("postgres_install_container_identity_mismatch")
    return ApplicationPostgresBinding(
        path=application_postgres_binding_path(instance_root),
        digest="0" * 64,
        application_maintenance_binding_sha256="0" * 64 if kind == "production" else None,
        application_maintenance_helper_sha256="0" * 64 if kind == "production" else None,
        **members,
    )
