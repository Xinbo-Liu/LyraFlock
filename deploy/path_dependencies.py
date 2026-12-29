"""从部署 Profile 的既有字段合同说明宿主路径用途，不扫描目录或读取凭据。"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import TypedDict

from agent_contracts.deployment.configuration import (
    DEPLOYMENT_INPUT_SPECS,
    DEPLOYMENT_SECRET_BINDINGS,
    DEPLOYMENT_TLS_BINDINGS,
)


class PathDependency(TypedDict):
    """一个明确宿主路径及其配置来源和用途。"""

    name: str
    path: str
    purpose: str


class PathDependencyReport(TypedDict):
    """仅描述引用的有界诊断，不声明资源存在或可安全删除。"""

    scope: str
    verification: str
    paths: list[PathDependency]
    invalid_fields: list[str]
    retention: str
    limitations: str


def deployment_path_dependencies(values: Mapping[str, str]) -> PathDependencyReport:
    """投影明确的宿主路径及保留原因；不把历史引用或未检查对象判断为可删除。"""

    purposes = {
        "deployment_root": "部署身份、管理入口及安装记录",
        "instance_root": "实例运行数据与状态",
        "secret_root": "部署及重建使用的宿主凭据",
        "edge_tls_root": "边缘入口证书和私钥",
        "knowledge_installation": "知识库安装、查询绑定及维护入口",
        "protected_instances_file": "部署前的同机实例保护核验",
        "plugin_configuration_file": "插件运行配置及重启",
    }
    descriptors = {
        spec.name: ("离线构建和部署资源" if spec.name == "OFFLINE_ASSET_ROOT"
                    else purposes.get(spec.role or "", "部署控制输入"))
        for spec in DEPLOYMENT_INPUT_SPECS
        if spec.exposure != "derived" and spec.value_kind in {"absolute_path", "absolute_file_path"}
    }
    descriptors.update((binding.host_environment_name, "应用启动和重建使用的宿主凭据文件")
                       for binding in DEPLOYMENT_SECRET_BINDINGS)
    descriptors.update((binding.host_environment_name, "边缘入口启动和重建使用的 TLS 文件")
                       for binding in DEPLOYMENT_TLS_BINDINGS)
    paths: list[PathDependency] = []
    invalid: list[str] = []
    for name, purpose in sorted(descriptors.items()):
        value = values.get(name)
        if not value:
            continue
        path = Path(value)
        if (len(value) > 4096 or "://" in value or not path.is_absolute() or ".." in path.parts
                or any(ord(character) < 32 or ord(character) == 127 for character in value)):
            invalid.append(name)
            continue
        paths.append({"name": name, "path": value, "purpose": purpose})
    return {
        "scope": "profile_host_paths",
        "verification": "references_only",
        "paths": paths,
        "invalid_fields": invalid,
        "retention": "保留至运行、维护、重建引用全部解除；本清单不授权删除",
        "limitations": "未展开安装记录、Python 链接、容器挂载和历史发布的传递依赖",
    }
