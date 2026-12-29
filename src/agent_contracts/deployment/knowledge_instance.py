"""登记知识实例的物理资源，并将逻辑角色映射为该实例的网络、单元与宿主路径。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import PurePath, PurePosixPath

from agent_contracts.deployment.knowledge_network import KnowledgeNetworkPlanV3
from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_GENERATION_INPUT_PATHS_V1,
    KNOWLEDGE_HOST_PYTHON_ROOT_PATH,
    KNOWLEDGE_ISOLATED_HOST_PREFIX_MAPPINGS_V1,
    KNOWLEDGE_KBCTL_SUDOERS_PATH,
    KNOWLEDGE_LIBEXEC_ROOT_PATH,
    KNOWLEDGE_MANAGED_UNIT_PREFIX_V1,
    KNOWLEDGE_PERSISTENT_UNIT_PREFIX_V1,
    KNOWLEDGE_SYSTEMD_TARGET_UNIT_V1,
    SYSTEMD_UNIT_ROOT_PATH,
    WORKBENCH_PYTHON_ENVIRONMENT_ROOT_PATH,
)


def shared_knowledge_host_path(run_root: PurePath, logical: PurePosixPath) -> PurePath:
    """定位节点持有的实例共享资料、配置及运行状态。版本输入由发布记录单独定位。"""
    if (not run_root.is_absolute() or ".." in run_root.parts or not logical.is_absolute()
            or ".." in logical.parts or any(logical.is_relative_to(p) for p in KNOWLEDGE_GENERATION_INPUT_PATHS_V1)):
        raise ValueError("knowledge_instance_shared_path_invalid")
    for prefix, relative in KNOWLEDGE_ISOLATED_HOST_PREFIX_MAPPINGS_V1:
        if logical.is_relative_to(prefix):
            return run_root / relative / logical.relative_to(prefix)
    raise ValueError("knowledge_instance_shared_path_invalid")


@dataclass(frozen=True, slots=True)
class KnowledgeInstanceResourcesV1:
    """保存实例身份、端点方案及物理资源；接续安装时显式登记保留的资源名称。"""

    instance_id: str
    network_plan: KnowledgeNetworkPlanV3
    data_network: str
    embedding_network: str
    application_network: str
    persistent_unit_prefix: str
    managed_unit_prefix: str
    target_unit: str
    journal_namespace: str
    operator_group: str
    operator_gid: int
    runtime_root: PurePosixPath
    schema_version: int = 3

    def __post_init__(self) -> None:
        """限制物理名称的语法与唯一性；实际归属必须由安装器按现有资源身份核验。"""
        if type(self.schema_version) is not int or self.schema_version != 3:
            raise ValueError("knowledge_instance_record_invalid")
        if re.fullmatch(r"[a-z][a-z0-9-]{0,39}", self.instance_id) is None:
            raise ValueError("knowledge_instance_id_invalid")
        if not isinstance(self.network_plan, KnowledgeNetworkPlanV3):
            raise ValueError("knowledge_instance_network_plan_invalid")
        names = (self.data_network, self.embedding_network, self.application_network)
        if len(set(names)) != 3 or any(re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", name) is None for name in names):
            raise ValueError("knowledge_instance_network_names_invalid")
        if (self.persistent_unit_prefix.startswith(self.managed_unit_prefix)
                or self.managed_unit_prefix.startswith(self.persistent_unit_prefix)) or any(
            re.fullmatch(r"lyraflock-[a-z0-9-]+-", prefix) is None
            for prefix in (self.persistent_unit_prefix, self.managed_unit_prefix)
        ):
            raise ValueError("knowledge_instance_unit_prefix_invalid")
        if (re.fullmatch(r"lyraflock-[a-z0-9-]+\.target", self.target_unit) is None
                or re.fullmatch(r"lyraflock-[a-z0-9-]+", self.journal_namespace) is None):
            raise ValueError("knowledge_instance_unit_invalid")
        if (re.fullmatch(r"[a-z_][a-z0-9_]{0,31}", self.operator_group) is None
                or type(self.operator_gid) is not int or not 1 <= self.operator_gid <= 4_294_967_294):
            raise ValueError("knowledge_instance_operator_group_invalid")
        expected = PurePosixPath("/opt/lyraflock-kb/instances") / self.instance_id
        if (not isinstance(self.runtime_root, PurePosixPath) or self.runtime_root.parent != expected
                or re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", self.runtime_root.name) is None):
            raise ValueError("knowledge_instance_runtime_root_invalid")

    @classmethod
    def create(
        cls, *, instance_id: str, source_commit: str, operator_gid: int,
        network_plan: KnowledgeNetworkPlanV3 | None = None, endpoint_profile: str | None = None,
    ) -> KnowledgeInstanceResourcesV1:
        """按实例身份生成 v3 安装提案；显式网络计划与端点预设二选一。"""
        if (network_plan is None) == (endpoint_profile is None):
            raise ValueError("knowledge_instance_network_plan_required")
        if network_plan is None:
            assert endpoint_profile is not None
            network_plan = KnowledgeNetworkPlanV3.from_preset(endpoint_profile)
        prefix = f"lyraflock-{instance_id}-kb-"
        return cls(
            instance_id, network_plan,
            f"lyraflock-{instance_id}-data",
            f"lyraflock-{instance_id}-embedding",
            f"lyraflock-{instance_id}-application",
            prefix + "service-",
            prefix + "task-",
            f"lyraflock-{instance_id}-knowledge.target",
            f"lyraflock-{instance_id}",
            f"lyraflock_{instance_id.replace('-', '_')}_kb",
            operator_gid,
            PurePosixPath("/opt/lyraflock-kb/instances") / instance_id / source_commit,
            schema_version=3,
        )

    @classmethod
    def from_object(cls, value: object) -> KnowledgeInstanceResourcesV1:
        """只接受字段闭合、Schema 为 v3 的实例资源声明。"""
        if (not isinstance(value, Mapping) or set(value) != {"schema_version", *cls.__dataclass_fields__}
                or type(value["schema_version"]) is not int or value["schema_version"] != 3
                or any(not isinstance(item, str) for key, item in value.items()
                       if key not in {"schema_version", "operator_gid", "network_plan"})):
            raise ValueError("knowledge_instance_record_invalid")
        fields = {key: value[key] for key in cls.__dataclass_fields__}
        fields["runtime_root"] = PurePosixPath(fields["runtime_root"])
        fields["network_plan"] = KnowledgeNetworkPlanV3.from_object(fields["network_plan"])
        return cls(**fields)

    def to_json_object(self) -> dict[str, object]:
        """产生唯一安装记录字段表示，供查询、任务及维护绑定共同消费。"""
        return {key: (str(self.runtime_root) if key == "runtime_root" else
                      self.network_plan.to_json_object() if key == "network_plan" else getattr(self, key))
                for key in self.__dataclass_fields__}

    def host_prefix_mappings(self, run_root: PurePath) -> dict[PurePosixPath, PurePath]:
        """按 v3 记录投影实例路径；版本制品映射优先于实例共享目录。

        参数:
            run_root（PurePath）表示安装声明已核对的本实例运行根。

        返回:
            dict[PurePosixPath, PurePath]: 按最长专用前缀在前排列的宿主映射。
        """
        if (not (run_root.is_absolute() or PurePosixPath(run_root.as_posix()).is_absolute())
                or ".." in run_root.parts):
            raise ValueError("knowledge_instance_host_path_invalid")
        shared = {prefix: run_root / relative for prefix, relative in KNOWLEDGE_ISOLATED_HOST_PREFIX_MAPPINGS_V1}
        generation: dict[PurePosixPath, PurePath] = {}
        for path in KNOWLEDGE_GENERATION_INPUT_PATHS_V1:
            prefix = next(prefix for prefix in shared if path.is_relative_to(prefix))
            relative = shared[prefix].relative_to(run_root) / path.relative_to(prefix)
            generation[path] = run_root / "artifacts" / self.runtime_root.name / relative
        return {**generation, **shared}

    def isolated_host_path(self, path: PurePosixPath, run_root: PurePath) -> PurePath:
        """安装器与活目录能力共用一次映射，不由消费者自行拼接版本目录。"""
        physical = self.host_path(path)
        if physical != path:
            return physical
        for prefix, target in self.host_prefix_mappings(run_root).items():
            if path.is_relative_to(prefix):
                return target / path.relative_to(prefix)
        return path

    def network(self, role: str) -> str:
        """将合同中的网络角色映射为本实例实际名称。"""
        return {"knowledge_data": self.data_network, "knowledge_embedding": self.embedding_network,
                "knowledge_application": self.application_network}[role]

    def unit(self, logical_unit: str) -> str:
        """从既有逻辑单元目录生成本实例服务、模板或定时器名称。"""
        if logical_unit == KNOWLEDGE_SYSTEMD_TARGET_UNIT_V1:
            return self.target_unit
        for logical, physical in ((KNOWLEDGE_PERSISTENT_UNIT_PREFIX_V1, self.persistent_unit_prefix),
                                  (KNOWLEDGE_MANAGED_UNIT_PREFIX_V1, self.managed_unit_prefix)):
            if logical_unit.startswith(logical):
                return physical + logical_unit.removeprefix(logical)
        raise ValueError("knowledge_instance_unit_role_invalid")

    def host_path(self, path: PurePosixPath) -> PurePosixPath:
        """宿主执行制品按实例及制品代次隔离；实际代码身份由安装制品摘要核验。"""
        if not path.is_absolute() or ".." in path.parts or "\\" in path.as_posix():
            raise ValueError("knowledge_instance_host_path_invalid")
        for logical, relative in ((KNOWLEDGE_HOST_PYTHON_ROOT_PATH, "python"),
                                  (KNOWLEDGE_LIBEXEC_ROOT_PATH, "libexec"),
                                  (WORKBENCH_PYTHON_ENVIRONMENT_ROOT_PATH, "workbench")):
            if path.is_relative_to(logical):
                return self.runtime_root / relative / path.relative_to(logical)
        if path == KNOWLEDGE_KBCTL_SUDOERS_PATH:
            return path.parent / f"lyraflock-{self.instance_id}-kbctl"
        if path.parent == SYSTEMD_UNIT_ROOT_PATH and (
            path.name == KNOWLEDGE_SYSTEMD_TARGET_UNIT_V1
            or path.name.startswith((KNOWLEDGE_PERSISTENT_UNIT_PREFIX_V1, KNOWLEDGE_MANAGED_UNIT_PREFIX_V1))
        ):
            return path.parent / self.unit(path.name)
        return path

    def logical_unit(self, physical_unit: str) -> str:
        """诊断把本实例物理名还原为任务角色；其他实例的单元不产生角色。"""
        if physical_unit == self.target_unit:
            return KNOWLEDGE_SYSTEMD_TARGET_UNIT_V1
        for physical, logical in ((self.managed_unit_prefix, KNOWLEDGE_MANAGED_UNIT_PREFIX_V1),
                                  (self.persistent_unit_prefix, KNOWLEDGE_PERSISTENT_UNIT_PREFIX_V1)):
            if physical_unit.startswith(physical):
                return logical + physical_unit.removeprefix(physical)
        raise ValueError("knowledge_instance_unit_owner_invalid")
