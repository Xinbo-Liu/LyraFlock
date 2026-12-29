"""原生应用维护的安装声明；路径、账户和服务只由受信安装器登记。"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields
from pathlib import PurePosixPath

from agent_contracts.deployment.application_data import APPLICATION_STATE_FILE_NAMES
from agent_contracts.foundation.references import is_managed_storage_reference
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    require_uuidv7_v1,
)


def _path(value: object) -> str:
    """只允许规范绝对路径表示，不执行解析、读取或路径选择。"""
    if (
        not isinstance(value, str)
        or value == "/"
        or not value.startswith("/")
        or value.startswith("//")
        or str(PurePosixPath(value)) != value
        or ".." in PurePosixPath(value).parts
        or any(ord(char) < 32 for char in value)
    ):
        raise KnowledgeContractError("native_application_path_invalid")
    return value


def _digest(value: object) -> str:
    """安装资产必须使用完整带算法 SHA-256。"""
    if not isinstance(value, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", value) is None:
        raise KnowledgeContractError("native_application_digest_invalid")
    return value


def application_context_field_names_v1(context: Mapping[str, object]) -> frozenset[str]:
    """按当前安装记录区分原生服务与容器应用的内部绑定字段。"""
    runtime = context.get("application_runtime_binding")
    if not isinstance(runtime, Mapping) or runtime.get("runtime_kind") not in ("compose", "systemd"):
        raise KnowledgeContractError("application_context_runtime_invalid")
    member = (
        "application_service_binding" if runtime.get("runtime_kind") == "systemd" else "application_container_binding"
    )
    return frozenset({"application_runtime_binding", "application_storage_binding", member})


@dataclass(frozen=True, slots=True)
class NativeApplicationServiceV1:
    """一个安装单元的逻辑职责、配置文件与实际 POSIX 账户。"""

    service_code: str
    unit_name: str
    unit_file: str
    unit_digest: str
    uid: int
    gid: int

    def __post_init__(self) -> None:
        """拒绝未登记职责、非服务单元、root 身份或不匹配的配置路径。"""
        if (
            self.service_code not in {"backend", "gateway"}
            or not isinstance(self.unit_name, str)
            or re.fullmatch(r"[A-Za-z0-9_.@-]+\.service", self.unit_name) is None
            or any(type(value) is not int or not 0 < value < 2**31 for value in (self.uid, self.gid))
            or PurePosixPath(_path(self.unit_file)).name != self.unit_name
        ):
            raise KnowledgeContractError("native_application_service_invalid")
        _digest(self.unit_digest)


@dataclass(frozen=True, slots=True)
class NativeApplicationProcessV1:
    """实际 systemd 回读；退出服务可以没有当前 InvocationID，原启动身份由任务上下文保存。"""

    service_code: str
    service_unit: str
    invocation_id: str
    configuration_digest: str
    status: str
    process_id: int

    def __post_init__(self) -> None:
        """运行状态须具备进程与启动身份；退出状态只在控制组已独立确认为空后产生。"""
        if (
            self.service_code not in {"backend", "gateway"}
            or re.fullmatch(r"[A-Za-z0-9_.@-]+\.service", self.service_unit) is None
            or self.status not in {"running", "exited"}
            or type(self.process_id) is not int
            or (
                self.status == "running"
                and (
                    self.process_id <= 1
                    or re.fullmatch(r"[0-9a-f]{32}", self.invocation_id) is None
                    or self.invocation_id == "0" * 32
                )
            )
            or (
                self.status == "exited"
                and (
                    self.process_id != 0
                    or (self.invocation_id != "" and re.fullmatch(r"[0-9a-f]{32}", self.invocation_id) is None)
                )
            )
        ):
            raise KnowledgeContractError("native_application_process_invalid")
        _digest(self.configuration_digest)

    @classmethod
    def from_object(cls, value: object) -> NativeApplicationProcessV1:
        """严格解析宿主实际回读，不转换错误字段类型。"""
        if (
            not isinstance(value, Mapping)
            or set(value) != {field.name for field in fields(cls)}
            or any(
                not isinstance(value[key], str)
                for key in ("service_code", "service_unit", "invocation_id", "configuration_digest", "status")
            )
            or type(value["process_id"]) is not int
        ):
            raise KnowledgeContractError("native_application_process_fields_invalid")
        return cls(
            value["service_code"],
            value["service_unit"],
            value["invocation_id"],
            value["configuration_digest"],
            value["status"],
            value["process_id"],
        )


@dataclass(frozen=True, slots=True)
class NativeApplicationProcessesV1:
    """同一安装的 backend/gateway 原生运行身份。"""

    installation_digest: str
    backend: NativeApplicationProcessV1
    gateway: NativeApplicationProcessV1

    def __post_init__(self) -> None:
        """完整安装与两个不同服务必须一致。"""
        _digest(self.installation_digest)
        if (
            self.backend.service_code != "backend"
            or self.gateway.service_code != "gateway"
            or self.backend.service_unit == self.gateway.service_unit
        ):
            raise KnowledgeContractError("native_application_process_set_invalid")

    @classmethod
    def from_object(cls, value: object) -> NativeApplicationProcessesV1:
        """完整传递安装与两个原运行身份，不补缺失成员或替换当前启动。"""
        if (not isinstance(value, Mapping) or set(value) != {"installation_digest", "backend", "gateway"}
                or not isinstance(value["installation_digest"], str)):
            raise KnowledgeContractError("native_application_process_set_invalid")
        return cls(value["installation_digest"], NativeApplicationProcessV1.from_object(value["backend"]),
                   NativeApplicationProcessV1.from_object(value["gateway"]))


@dataclass(frozen=True, slots=True)
class NativeApplicationRuntimeBindingV1:
    """同一知识实例绑定的原生应用布局；记录本身不表示服务已停或文件已清除。"""

    deployment_run_ref: str
    storage_generation: str
    storage_instance: str
    state_root: str
    upload_root: str
    operation_lock_path: str
    state_file_names: tuple[str, ...]
    control_helper: str
    control_helper_digest: str
    configuration_files: tuple[tuple[str, str], ...]
    services: tuple[NativeApplicationServiceV1, ...]

    def __post_init__(self) -> None:
        """维护只接受一个完整安装，两服务必须分别登记，不允许动态选择实例。"""
        require_uuidv7_v1(self.deployment_run_ref, field_name="deployment_run_ref")
        if not is_managed_storage_reference(self.storage_generation) or not is_managed_storage_reference(
            self.storage_instance
        ):
            raise KnowledgeContractError("native_application_storage_identity_invalid")
        for value in (self.state_root, self.upload_root, self.operation_lock_path, self.control_helper):
            _path(value)
        _digest(self.control_helper_digest)
        if (
            self.state_root == self.upload_root
            or self.state_file_names != APPLICATION_STATE_FILE_NAMES
            or type(self.services) is not tuple
            or len(self.services) != 2
            or any(type(service) is not NativeApplicationServiceV1 for service in self.services)
            or tuple(service.service_code for service in self.services) != ("backend", "gateway")
            or len({service.unit_name for service in self.services}) != 2
            or len({service.uid for service in self.services}) != 2
            or len({service.gid for service in self.services}) != 2
            or type(self.configuration_files) is not tuple
            or not self.configuration_files
        ):
            raise KnowledgeContractError("native_application_binding_invalid")
        for path, digest in self.configuration_files:
            _path(path)
            _digest(digest)
        if len({path for path, _ in self.configuration_files}) != len(self.configuration_files):
            raise KnowledgeContractError("native_application_configuration_duplicate")

    def to_object(self) -> Mapping[str, object]:
        """生成固定闭集，安装摘要同时绑定真实目录、账户、单元与程序版本。"""
        return {
            "schema_version": 1,
            "runtime_kind": "systemd",
            **asdict(self),
            "state_file_names": list(self.state_file_names),
            "configuration_files": [list(row) for row in self.configuration_files],
            "services": [asdict(service) for service in self.services],
        }

    def canonical_bytes(self) -> bytes:
        """元组转为 JSON 数组后以同一规范算法计算安装记录。"""
        return canonical_json_bytes_v1(self.to_object())

    def service_configuration_digest(self, service_code: str) -> str:
        """单元配置摘要同时绑定其账户、源文件和完整应用安装。"""
        service = next((item for item in self.services if item.service_code == service_code), None)
        if service is None:
            raise KnowledgeContractError("native_application_service_unknown")
        value = {
            "installation_digest": "sha256:" + hashlib.sha256(self.canonical_bytes()).hexdigest(),
            "service": asdict(service),
        }
        return "sha256:" + hashlib.sha256(canonical_json_bytes_v1(value)).hexdigest()

    @classmethod
    def from_object(cls, value: object) -> NativeApplicationRuntimeBindingV1:
        """只解码完整安装声明；不忽略额外字段，不填账户、目录或服务默认值。"""
        if (
            not isinstance(value, Mapping)
            or set(value) != {field.name for field in fields(cls)} | {"schema_version", "runtime_kind"}
            or type(value["schema_version"]) is not int
            or value["schema_version"] != 1
            or value["runtime_kind"] != "systemd"
        ):
            raise KnowledgeContractError("native_application_binding_fields_invalid")
        string_names = {field.name for field in fields(cls)} - {"state_file_names", "configuration_files", "services"}
        if any(not isinstance(value[name], str) for name in string_names):
            raise KnowledgeContractError("native_application_binding_fields_invalid")
        names, configurations, services = value["state_file_names"], value["configuration_files"], value["services"]
        if (
            not isinstance(names, list)
            or any(not isinstance(name, str) for name in names)
            or not isinstance(configurations, list)
            or any(
                not isinstance(row, list) or len(row) != 2 or any(not isinstance(x, str) for x in row)
                for row in configurations
            )
            or not isinstance(services, list)
        ):
            raise KnowledgeContractError("native_application_binding_fields_invalid")
        parsed = []
        for service in services:
            if (
                not isinstance(service, Mapping)
                or set(service) != {field.name for field in fields(NativeApplicationServiceV1)}
                or any(
                    not isinstance(service[name], str)
                    for name in ("service_code", "unit_name", "unit_file", "unit_digest")
                )
                or type(service["uid"]) is not int
                or type(service["gid"]) is not int
            ):
                raise KnowledgeContractError("native_application_service_fields_invalid")
            parsed.append(
                NativeApplicationServiceV1(
                    service["service_code"],
                    service["unit_name"],
                    service["unit_file"],
                    service["unit_digest"],
                    service["uid"],
                    service["gid"],
                )
            )
        return cls(
            str(value["deployment_run_ref"]),
            str(value["storage_generation"]),
            str(value["storage_instance"]),
            str(value["state_root"]),
            str(value["upload_root"]),
            str(value["operation_lock_path"]),
            tuple(names),
            str(value["control_helper"]),
            str(value["control_helper_digest"]),
            tuple((row[0], row[1]) for row in configurations),
            tuple(parsed),
        )
