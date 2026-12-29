"""从一个受控根派生部署控制面全部持久路径。

目录片段只在本模块定义。控制器、状态查询、候选清理和文档生成不得重新拼接这些名称。
"""

import re
from dataclasses import dataclass
from pathlib import Path

from agent_contracts.deployment.configuration import DEPLOYMENT_SAFE_REFERENCE_PATTERN_TEXT

DEPLOYMENT_RELEASES_DIRECTORY = "releases"

_DEPLOYMENT_SAFE_REFERENCE_PATTERN = re.compile(DEPLOYMENT_SAFE_REFERENCE_PATTERN_TEXT)


def _safe_component(value: str, *, label: str) -> str:
    """校验一个不允许形成子路径的控制面标识。

    参数:
        value（str）表示 plan、release 或 candidate 的稳定引用。
        label（str）表示失败时用于定位职责的字段名。

    返回:
        str: 不为空、不含点段且只占一个路径组件的原文本。

    异常:
        ValueError: 标识为空、形成绝对路径、包含分隔符或是点段时抛出。
    """

    candidate = Path(value)
    if (
        not value
        or candidate.is_absolute()
        or len(candidate.parts) != 1
        or candidate.name != value
        or value in {".", ".."}
    ):
        raise ValueError(f"{label} 必须是单个安全路径组件")
    return value


def _safe_deployment_reference(value: str, *, label: str) -> str:
    """校验部署对象既是单一路径片段，也符合稳定机器引用闭集。

    参数:
        value（str）表示 plan、release 或 candidate 的未信任机器引用。
        label（str）表示稳定错误定位名称，不得拼入引用内容之外的环境信息。

    返回:
        str: 同时通过单层路径组件和部署引用字符闭集校验的原文本。

    异常:
        ValueError: 引用为空、形成路径跳转或包含闭集外字符时抛出。
    """

    checked = _safe_component(value, label=label)
    if _DEPLOYMENT_SAFE_REFERENCE_PATTERN.fullmatch(checked) is None:
        raise ValueError(f"{label} 不是安全部署引用")
    return checked


@dataclass(frozen=True)
class DeploymentReleaseLayout:
    """一个 release 的源码快照与受控运行材料路径投影。"""

    root: Path

    @property
    def deployment_directory(self) -> Path:
        """返回 release 内部署材料目录（Path）。"""

        return self.root / "deploy"

    @property
    def snapshot_manifest(self) -> Path:
        """返回 release 源码快照身份清单（Path）。"""

        return self.deployment_directory / "release-snapshot.json"

    @property
    def profile_snapshot(self) -> Path:
        """返回 candidate 验收使用的稀疏 Profile 快照（Path）。"""

        return self.deployment_directory / "profile.env"

    @property
    def resolved_environment(self) -> Path:
        """返回控制器生成的完整运行环境文件（Path）。"""

        return self.deployment_directory / ".env"

    @property
    def production_compose_override(self) -> Path:
        """返回正式发布复用原网络对象的 Compose 覆盖文件（Path）。"""

        return self.deployment_directory / "compose.production.yml"

    @property
    def knowledge_query_binding(self) -> Path:
        """返回本 release 冻结的知识安装事实；不含凭据明文（Path）。"""

        return self.deployment_directory / "knowledge-query-binding.json"

    @property
    def instance_binding(self) -> Path:
        """返回保存冻结实例身份、策略和拓扑的绑定文件路径。"""

        return self.deployment_directory / "instance-binding.json"

    @property
    def instance_runtime_policy(self) -> Path:
        """返回实例化的运行策略，源码模板保持原字节。"""

        return self.deployment_directory / "instance-runtime-policy.json"

    @property
    def instance_runtime_topology(self) -> Path:
        """返回实例化的正式网络拓扑。"""

        return self.deployment_directory / "instance-runtime-topology.json"

    @property
    def instance_generated_files(self) -> tuple[Path, ...]:
        """返回仅由含实例绑定的 plan 生成和验证的材料闭集。"""

        return self.instance_binding, self.instance_runtime_policy, self.instance_runtime_topology

    @property
    def knowledge_compose(self) -> Path:
        """返回仅供查询后端使用的只读挂载与外部网络片段（Path）。"""

        return self.deployment_directory / "compose.knowledge.json"

    @property
    def knowledge_query_secret_root(self) -> Path:
        """返回 root 管理、只含本 release 两个查询凭据副本的目录（Path）。"""

        return self.deployment_directory / "knowledge-query-secrets"

    @property
    def environment_template(self) -> Path:
        """返回运行环境键闭集与安全默认投影（Path）。"""

        return self.deployment_directory / "env.template"

    @property
    def generated_files(self) -> tuple[Path, ...]:
        """返回所有 release 共用的基础生成文件。

        支持查询绑定的策略另由 ``knowledge_query_generated_files`` 追加自身材料。

        返回:
            tuple[Path, ...]: 源码清单、Profile、resolved env 和正式 Compose 覆盖文件。
        """

        return (
            self.snapshot_manifest,
            self.profile_snapshot,
            self.resolved_environment,
            self.production_compose_override,
        )

    @property
    def candidate_generated_files(self) -> tuple[Path, ...]:
        """返回 candidate 验收完成时必须存在的基础生成材料。

        正式 Compose 覆盖文件只有在停机前冻结原网络对象后才能生成，因此不属于候选材料。
        支持查询绑定的策略另由 ``knowledge_query_generated_files`` 追加自身材料。

        返回:
            tuple[Path, ...]: 候选阶段必须持久存在的快照清单、Profile 快照和 resolved env 路径。
        """

        return (
            self.snapshot_manifest,
            self.profile_snapshot,
            self.resolved_environment,
        )


@dataclass(frozen=True)
class DeploymentCandidateLayout:
    """一个隔离候选的临时运行材料路径投影。"""

    root: Path

    @property
    def instance_root(self) -> Path:
        """返回候选空库与运行卷的独立实例根（Path）。"""

        return self.root / "instance"

    @property
    def compose_override(self) -> Path:
        """返回候选网络与快速健康探针覆盖文件（Path）。"""

        return self.root / "compose.candidate.yml"

    @property
    def rendered_compose(self) -> Path:
        """返回 operations 预检使用的 Compose JSON 证据（Path）。"""

        return self.root / "compose.rendered.json"


@dataclass(frozen=True)
class DeploymentPromotionPreflightLayout:
    """一次正式发布停机前的短生命周期配置验收目录。"""

    root: Path

    @property
    def rendered_compose(self) -> Path:
        """返回正式 operations 预检使用的临时 Compose JSON 路径（Path）。"""

        return self.root / "compose.rendered.json"

    @property
    def gateway_adapted_configuration(self) -> Path:
        """返回 gateway 执行树语义验收使用的临时 adapter JSON 路径（Path）。"""

        return self.root / "gateway.adapted.json"


@dataclass(frozen=True)
class DeploymentLayout:
    """部署控制面的规范目录布局。"""

    root: Path

    def __post_init__(self) -> None:
        """拒绝无法安全派生受控子目录的相对部署根。

        异常:
            ValueError: ``root`` 不是绝对路径时抛出。
        """

        if not self.root.is_absolute():
            raise ValueError("DEPLOYMENT_ROOT 必须是绝对路径")

    @classmethod
    def from_release_root(cls, release_root: Path) -> "DeploymentLayout":
        """从规范 release 投影反解所属布局；任意目录名不能替代登记路径。"""

        layout = cls(release_root.parent.parent)
        layout.release_id_from_root(release_root)
        return layout

    @classmethod
    def default_for_instance(cls, instance_root: Path) -> "DeploymentLayout":
        """为完整 env 导入生成不嵌套实例根的确定性同级部署根。

        参数:
            instance_root（Path）表示完整 env 已登记的活动实例根。

        返回:
            DeploymentLayout: 与实例根同级且名称确定的部署控制布局。

        异常:
            ValueError: 实例根不是非根绝对路径时抛出。
        """

        if not instance_root.is_absolute() or instance_root.parent == instance_root:
            raise ValueError("AI_INSTANCE_ROOT 必须是非根绝对路径")
        return cls(instance_root.with_name(f"{instance_root.name}-deployment"))

    @property
    def releases(self) -> Path:
        """返回 release 源码快照与受控运行材料根目录（Path）。"""

        return self.root / DEPLOYMENT_RELEASES_DIRECTORY

    @property
    def control(self) -> Path:
        """返回部署控制状态根目录（Path）。"""

        return self.root / "control"

    @property
    def active_release_pointer(self) -> Path:
        """返回本实例的唯一活动 release 指针。"""

        return self.control / "current-release"

    @property
    def installed_runtime_policy(self) -> Path:
        """返回本实例已安装的运行策略。"""

        return self.control / "runtime-policy.json"

    @property
    def runtime_executable(self) -> Path:
        """返回本实例独占的宿主边缘运行入口。"""

        return self.control / "edge-runtime"

    def operator_entry(self, command_name: str) -> Path:
        """返回部署根下的固定命令入口，名称由输入合同校验。"""

        from agent_contracts.deployment.configuration import parse_deployment_command_name

        return self.root / "bin" / parse_deployment_command_name(command_name)

    @property
    def deployments(self) -> Path:
        """返回 plan、run、锁和索引的共同根目录（Path）。"""

        return self.control / "deployments"

    @property
    def plans(self) -> Path:
        """返回规范 plan 文档目录（Path）。"""

        return self.deployments / "plans"

    @property
    def runs(self) -> Path:
        """返回阶段 journal 文档目录（Path）。"""

        return self.deployments / "runs"

    @property
    def preparations(self) -> Path:
        """返回计划产生前的固定包准备记录；与原部署事务共用控制目录和锁。"""

        return self.deployments / "preparations"

    def preparation_file(self, preparation_id: str) -> Path:
        """返回显式准备身份的唯一记录路径。"""

        return self.preparations / f"{_safe_deployment_reference(preparation_id, label='preparation_id')}.json"

    def preparation_profile(self, preparation_id: str) -> Path:
        """返回该准备意图独占的冻结 Profile。"""

        return self.preparation_file(preparation_id).with_suffix(".env")

    def preparation_description(self, preparation_id: str) -> Path:
        """返回在包载荷复制前已固定的描述，允许中断后查询原意图。"""

        return self.preparation_file(preparation_id).with_suffix(".package.json")

    @property
    def locks(self) -> Path:
        """返回控制器进程锁目录（Path）。"""

        return self.deployments / "locks"

    @property
    def candidates(self) -> Path:
        """返回隔离候选临时根目录（Path）。"""

        return self.root / "candidates"

    @property
    def evidence(self) -> Path:
        """返回独立候选和发布证据根目录（Path）。"""

        return self.root / "evidence"

    @property
    def exports(self) -> Path:
        """返回操作者主动生成的现场清单目录；不属于产品发行材料。"""

        return self.evidence / "exports"

    @property
    def deployment_lock_file(self) -> Path:
        """返回非阻塞排他部署锁文件路径（Path）。"""

        return self.locks / "deployment.lock"

    @property
    def deployment_index_file(self) -> Path:
        """返回显式登记部署对象的索引路径（Path）。"""

        return self.deployments / "index.json"

    def plan_file(self, plan_id: str) -> Path:
        """派生一个 plan 的规范文档路径。

        参数:
            plan_id（str）表示已由计划摘要确定的稳定标识。

        返回:
            Path: 该标识在 plan 目录中的 JSON 路径。
        """

        return self.plans / f"{_safe_component(plan_id, label='plan_id')}.json"

    def run_file(self, plan_id: str) -> Path:
        """派生一个 plan 的阶段 journal 路径。

        参数:
            plan_id（str）表示 journal 所绑定的计划标识。

        返回:
            Path: 该标识在 run 目录中的 JSON 路径。
        """

        return self.runs / f"{_safe_component(plan_id, label='plan_id')}.json"

    def release_layout(self, release_id: str) -> DeploymentReleaseLayout:
        """派生一个 release 的内部材料布局。

        参数:
            release_id（str）表示提交和源码树共同形成的稳定 release 标识。

        返回:
            DeploymentReleaseLayout: 仅该 release 可使用的快照根及材料路径。
        """

        return DeploymentReleaseLayout(self.releases / _safe_deployment_reference(release_id, label="release_id"))

    def release_id_from_root(self, release_root: Path) -> str:
        """从精确受控 release 根反解唯一 release 标识。

        参数:
            release_root（Path）表示来自活动指针或部署 journal 的未信任路径。

        返回:
            str: 与 ``release_layout(release_id).root`` 精确互逆的安全标识。

        异常:
            ValueError: 路径位于受控 releases 根之外、包含非规范片段或标识非法时抛出。
        """

        release_id = _safe_deployment_reference(
            release_root.name,
            label="release_id",
        )
        if self.release_layout(release_id).root != release_root:
            raise ValueError("release 路径不属于 DeploymentLayout 规范投影")
        return release_id

    def candidate_layout(self, candidate_ref: str) -> DeploymentCandidateLayout:
        """派生一个候选的隔离运行材料布局。

        参数:
            candidate_ref（str）表示冻结输入形成且在索引中显式登记的候选引用。

        返回:
            DeploymentCandidateLayout: 仅该候选可操作的运行根和材料路径。
        """

        return DeploymentCandidateLayout(
            self.candidates / _safe_deployment_reference(candidate_ref, label="candidate_ref")
        )

    def evidence_root(self, plan_id: str) -> Path:
        """派生一个 plan 的独立证据目录。

        参数:
            plan_id（str）表示证据所绑定的计划标识。

        返回:
            Path: 仅保存该计划验收事实的目录。
        """

        return self.evidence / _safe_component(plan_id, label="plan_id")

    def candidate_evidence_file(self, plan_id: str) -> Path:
        """派生一个 plan 的候选验收文档路径。

        参数:
            plan_id（str）表示候选验收所绑定的计划标识。

        返回:
            Path: 独立证据目录内的规范候选 JSON 路径。
        """

        return self.evidence_root(plan_id) / "candidate.json"

    def promotion_preflight_layout(
        self,
        plan_id: str,
    ) -> DeploymentPromotionPreflightLayout:
        """派生一个 plan 的正式停机前短生命周期验收目录。

        参数:
            plan_id（str）表示已通过布局安全引用校验的登记计划身份。

        返回:
            DeploymentPromotionPreflightLayout: 位于该计划 evidence 根内、可精确清理的预检布局。
        """

        return DeploymentPromotionPreflightLayout(
            self.evidence_root(plan_id) / "promotion-preflight",
        )

    @classmethod
    def from_plan_file(cls, path: Path) -> "DeploymentLayout":
        """从规范 plan 文件按布局投影唯一匹配部署根。

        参数:
            path（Path）表示绝对 plan JSON 路径。

        返回:
            DeploymentLayout: 其 ``plan_file`` 投影与输入完全相同的布局。

        异常:
            ValueError: 路径相对、无法唯一归属布局投影时抛出。
        """

        if not path.is_absolute():
            raise ValueError("plan 路径无法归属 DeploymentLayout")
        matches = tuple(layout for ancestor in path.parents if (layout := cls(ancestor)).plan_file(path.stem) == path)
        if len(matches) != 1:
            raise ValueError("plan 路径不属于 DeploymentLayout 规范投影")
        return matches[0]

    def managed_directories(self) -> tuple[Path, ...]:
        """返回控制面负责创建和保护的完整目录闭集。

        返回:
            tuple[Path, ...]: 按父目录先于子目录排列的受控目录投影。
        """

        return (
            self.root,
            self.releases,
            self.control,
            self.deployments,
            self.plans,
            self.runs,
            self.locks,
            self.candidates,
            self.evidence,
        )


@dataclass(frozen=True)
class InstallationLayout:
    """新安装的上层组织；部署根与实例运行根保持同级且职责独立。"""

    root: Path
    directory_name: str

    def __post_init__(self) -> None:
        """只校验显式根和稳定目录片段，实际归属由安装事务验证。"""

        if (not self.root.is_absolute() or self.root.parent == self.root or ".." in self.root.parts
                or any(ord(char) < 32 or ord(char) == 127 for char in str(self.root))):
            raise ValueError("安装根必须是非根绝对路径")
        _safe_component(self.directory_name, label="实例目录名")
        if "\\" in self.directory_name or any(ord(char) < 32 or ord(char) == 127 for char in self.directory_name):
            raise ValueError("实例目录名包含非法路径字符")

    @property
    def instance_directory(self) -> Path:
        """返回安装时选定的稳定目录；显示名不参与路径或机器身份。"""

        return self.root / "instances" / self.directory_name

    @property
    def deployment(self) -> DeploymentLayout:
        """复用已有控制面布局，不另建计划、锁或活动指针。"""

        return DeploymentLayout(self.instance_directory / "deployment")

    @property
    def runtime(self) -> Path:
        """返回 AI_INSTANCE_ROOT，对应本实例的运行状态。"""

        return self.instance_directory / "runtime"

    @property
    def configuration(self) -> Path:
        """返回人工配置及按既有权限边界分离的 Secret/TLS 容器。"""

        return self.instance_directory / "config"

    @property
    def exports(self) -> Path:
        """映射已有部署证据中的现场导出目录，避免维护第二处默认位置。"""

        return self.deployment.exports

    @property
    def resources(self) -> Path:
        """返回允许共享的固定内容资源根。"""

        return self.root / "resources"

    def profile_paths(self) -> dict[str, str]:
        """一次解析路径并按原输入角色生成 Profile 字段，后续阶段直接消费。"""

        from agent_contracts.deployment.configuration import DeploymentInputRole, deployment_input_specs_by_role

        specs = deployment_input_specs_by_role()
        paths: dict[DeploymentInputRole, Path] = {
            "deployment_root": self.deployment.root,
            "instance_root": self.runtime,
            "secret_root": self.configuration / "secrets",
            "edge_tls_root": self.configuration / "tls",
            "plugin_configuration_file": self.configuration / "plugins" / "plugins.json",
        }
        return {specs[role].name: str(path) for role, path in paths.items()}


__all__ = [
    "DeploymentCandidateLayout",
    "DeploymentLayout",
    "DeploymentReleaseLayout",
    "InstallationLayout",
]
