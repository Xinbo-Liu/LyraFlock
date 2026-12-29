"""定义部署计划、release 输入、不可变身份及可分发产品验证摘要合同。

本模块校验验证摘要计数，处理 release 身份、项目名、保留数量和外部命令时限；不描述容器运行细节，
也不读取 Git、文件系统或部署 journal。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final, Literal

from agent_contracts.deployment.python_runtime import RELEASE_IDENTITY_PATH
from agent_contracts.deployment.repository_path import (
    is_canonical_deployment_repository_path,
)

DeploymentPlanMode = Literal["candidate", "production"]


def deployment_file_tree_digest(file_digests: Sequence[tuple[str, str]]) -> str:
    """按规范路径顺序绑定文件名和 SHA-256；源码树与包载荷分别调用、分别命名。"""

    digest = hashlib.sha256()
    for relative_text, file_digest in file_digests:
        if re.fullmatch(r"[0-9a-f]{64}", file_digest) is None:
            raise ValueError("文件摘要非法")
        digest.update(relative_text.encode("utf-8"))
        digest.update(b"\x00")
        digest.update(bytes.fromhex(file_digest))
    return digest.hexdigest()


PRODUCT_VERIFICATION_SCHEMA: Final[str] = "lyraflockProductVerification/v1"
PRODUCT_VERIFICATION_REPORT_NAMES: Final[tuple[str, ...]] = (
    "validation-summary.json", "pytest-junit.xml", "pytest-privileged-junit.xml", "python-coverage.json",
    "frontend-stages.json", "vitest-junit.xml", "test-resources.json",
)


def _verification_counts(value: object, names: frozenset[str]) -> dict[str, int]:
    """只接收明确计数，不允许自由文本、布尔值或负数进入发行摘要。"""

    if not isinstance(value, dict) or set(value) != names or any(
        type(item) is not int or item < 0 for item in value.values()
    ):
        raise ValueError("product_verification_counts_invalid")
    return {name: int(value[name]) for name in names}


def parse_product_verification(document: object) -> dict[str, object]:
    """解析可分发的产品验证摘要；现场值、用例名称、日志和自由诊断文字没有输出字段。"""

    fields = {
        "schema", "purpose", "source_commit", "outcome", "exit_code", "coverage_mode",
        "validation_complete", "gate_counts", "checks", "missing_reports", "reason_codes",
    }
    if not isinstance(document, dict) or set(document) != fields:
        raise ValueError("product_verification_fields_invalid")
    if document["schema"] != PRODUCT_VERIFICATION_SCHEMA or document["purpose"] != "product_release":
        raise ValueError("product_verification_schema_unsupported")
    commit = document["source_commit"]
    outcome, exit_code = document["outcome"], document["exit_code"]
    missing, reasons = document["missing_reports"], document["reason_codes"]
    if (
        not isinstance(commit, str) or re.fullmatch(r"[0-9a-f]{40}", commit) is None
        or outcome not in ("success", "failure") or type(exit_code) is not int
        or (exit_code == 0) != (outcome == "success")
        or document["coverage_mode"] not in ("full", "none")
        or type(document["validation_complete"]) is not bool
        or not isinstance(missing, list) or not all(isinstance(name, str) for name in missing)
        or len(missing) != len(set(missing)) or not set(missing) <= set(PRODUCT_VERIFICATION_REPORT_NAMES)
        or not isinstance(reasons, list) or not all(isinstance(code, str) for code in reasons)
        or len(reasons) != len(set(reasons))
        or not set(reasons) <= {"VALIDATION_FAILED", "VALIDATION_SUMMARY_UNAVAILABLE"}
        or document["validation_complete"] != (outcome == "success" and not missing)
    ):
        raise ValueError("product_verification_identity_invalid")
    gate_names = frozenset({"passed", "failed", "skipped"})
    gates = _verification_counts(document["gate_counts"], gate_names)
    if outcome == "success" and (gates["failed"] or reasons or missing):
        raise ValueError("product_verification_outcome_invalid")
    test_checks = ("python_tests", "privileged_tests", "frontend_tests")
    check_fields = {
        **dict.fromkeys(test_checks, frozenset({"passed", "skipped", "failure", "error"})),
        "frontend_stages": gate_names,
        "test_resources": frozenset({"selected_count", "excluded_count", "database_count", "exclusive_cluster_count"}),
        "coverage": frozenset({"covered_lines", "total_lines", "covered_branches", "total_branches"}),
    }
    checks = document["checks"]
    if not isinstance(checks, dict) or not set(checks) <= check_fields.keys():
        raise ValueError("product_verification_checks_invalid")
    parsed_checks = {name: _verification_counts(value, check_fields[name]) for name, value in checks.items()}
    if outcome == "success":
        required = {"python_tests", "frontend_tests", "frontend_stages", "test_resources"}
        if document["coverage_mode"] == "full":
            required.add("coverage")
        if (
            not required <= parsed_checks.keys() or gates["passed"] < 2 + (document["coverage_mode"] == "full")
            or any(values.get(name, 0) for values in parsed_checks.values() for name in ("failure", "error", "failed"))
            or any(not sum(values.values()) for name, values in parsed_checks.items() if name in test_checks)
            or not parsed_checks.get("test_resources", {}).get("selected_count", 0)
            or sum(parsed_checks.get("python_tests", {}).values())
                != parsed_checks.get("test_resources", {}).get("selected_count", 0)
            or parsed_checks.get("privileged_tests", {}).get("skipped", 0)
            or parsed_checks.get("frontend_stages", {}).get("skipped", 0)
            or not parsed_checks.get("frontend_stages", {}).get("passed", 0)
        ):
            raise ValueError("product_verification_success_unproven")
    elif "validation-summary.json" in missing:
        if reasons != ["VALIDATION_SUMMARY_UNAVAILABLE"] or any(gates.values()) or parsed_checks:
            raise ValueError("product_verification_unavailable_summary_invalid")
    elif reasons != ["VALIDATION_FAILED"] or not gates["failed"]:
        raise ValueError("product_verification_failure_invalid")
    if "coverage" in parsed_checks:
        coverage = parsed_checks["coverage"]
        if any(coverage[f"covered_{kind}"] > coverage[f"total_{kind}"] for kind in ("lines", "branches")) or (
            outcome == "success" and document["coverage_mode"] == "full"
            and any(not coverage[f"total_{kind}"] for kind in ("lines", "branches"))
        ):
            raise ValueError("product_verification_coverage_invalid")
    return {**document, "gate_counts": gates, "checks": parsed_checks,
            "missing_reports": list(missing), "reason_codes": list(reasons)}


DEPLOYMENT_QUERY_EXTERNAL_COMMAND_TIMEOUT_SECONDS: Final[int] = 60


DEPLOYMENT_TRANSACTION_EXTERNAL_COMMAND_TIMEOUT_SECONDS: Final[int] = 30 * 60


_BUILD_TIME_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)


DEPLOYMENT_PLAN_MODES: Final[tuple[DeploymentPlanMode, ...]] = (
    "candidate",
    "production",
)


_COMPOSE_PROJECT_COMPONENT_PATTERN: Final[re.Pattern[str]] = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}")


def validated_docker_compose_project_name(project_name: str) -> str:
    """验证部署派生与运行核验共用的 Compose 项目名，并返回原值。

    参数:
        project_name（str）表示部署输入或 Docker label 提供的项目名。

    返回:
        str: 1～63 个 ASCII 小写字母、数字、下划线或连字符，首字符为字母或数字。

    异常:
        ValueError: 名称不符合 Compose 字符约束或部署身份长度上限时抛出。
    """

    if _COMPOSE_PROJECT_COMPONENT_PATTERN.fullmatch(project_name) is None:
        raise ValueError("Compose project 名称非法")
    return project_name


@dataclass(frozen=True)
class DeploymentReleaseInputSpec:
    """plan 冻结的一个 release 机器输入及其构建、恢复关系。"""

    digest_key: str
    relative_path: str
    include_in_build_recipe: bool
    include_in_active_runtime_contract: bool


@dataclass(frozen=True)
class DeploymentProjectNamePolicy:
    """从冻结身份派生候选和生产 Compose 项目名的唯一策略。"""

    namespace: str
    candidate_digest_length: int

    def __post_init__(self) -> None:
        """校验命名空间、候选摘要长度和候选项目长度上界。"""

        if (
            _COMPOSE_PROJECT_COMPONENT_PATTERN.fullmatch(self.namespace) is None
            or type(self.candidate_digest_length) is not int
            or self.candidate_digest_length < 8
            or self.candidate_digest_length > 64
            or len(self.namespace) + len("-candidate-") + self.candidate_digest_length > 63
        ):
            raise ValueError("Compose 项目命名策略非法")

    def candidate(self, seed_digest: str) -> str:
        """从完整计划种子摘要派生候选项目名。

        参数:
            seed_digest（str）表示冻结源码、Profile、活动状态和配方共同形成的 SHA-256。

        返回:
            str: 使用中央命名空间与候选职责生成的稳定 Compose 项目名。

        异常:
            ValueError: 输入不是完整小写 SHA-256 摘要时抛出。
        """

        if re.fullmatch(r"[0-9a-f]{64}", seed_digest) is None:
            raise ValueError("候选项目种子必须是 SHA-256")
        return self.candidate_from_ref(
            f"candidate-{seed_digest[: self.candidate_digest_length]}"
        )

    def candidate_from_ref(self, candidate_ref: str) -> str:
        """从登记候选引用恢复唯一 Compose 项目名。

        参数:
            candidate_ref（str）表示当前或历史 plan 中以 ``candidate-`` 开头的安全引用。

        返回:
            str: 与候选创建阶段相同的中央命名空间项目名。

        异常:
            ValueError: 引用不具备候选职责或无法形成安全且长度受限的项目名时抛出。
        """

        project_name = f"{self.namespace}-{candidate_ref}"
        if (
            not candidate_ref.startswith("candidate-")
            or candidate_ref == "candidate-"
            or _COMPOSE_PROJECT_COMPONENT_PATTERN.fullmatch(candidate_ref) is None
            or _COMPOSE_PROJECT_COMPONENT_PATTERN.fullmatch(project_name) is None
        ):
            raise ValueError("候选引用必须形成完整且长度受限的候选项目身份")
        return project_name

    def production(self, release_id: str) -> str:
        """从完整 release 身份派生生产项目名。

        参数:
            release_id（str）表示同时绑定提交、源码树和部署输入的完整 release 身份。

        返回:
            str: 使用中央命名空间与完整 release 身份生成的唯一生产 Compose 项目名。

        异常:
            ValueError: release 身份不能形成安全且长度受限的 Compose 项目名时抛出。
        """

        project_name = f"{self.namespace}-production-{release_id}"
        if (
            _COMPOSE_PROJECT_COMPONENT_PATTERN.fullmatch(release_id) is None
            or _COMPOSE_PROJECT_COMPONENT_PATTERN.fullmatch(project_name) is None
        ):
            raise ValueError("生产项目身份必须是完整且长度受限的 release 身份")
        return project_name


@dataclass(frozen=True)
class DeploymentIdentityPolicy:
    """从冻结摘要派生 release、候选、存储和镜像身份的唯一策略。"""

    candidate_digest_length: int
    generation_digest_length: int
    instance_digest_offset: int
    instance_digest_length: int
    release_commit_length: int
    release_tree_length: int
    release_seed_length: int

    def __post_init__(self) -> None:
        """校验每类身份的最小熵和摘要取值边界。"""

        lengths = (
            self.candidate_digest_length,
            self.generation_digest_length,
            self.instance_digest_length,
            self.release_commit_length,
            self.release_tree_length,
            self.release_seed_length,
        )
        if (
            any(type(length) is not int or length < 8 for length in lengths)
            or type(self.instance_digest_offset) is not int
            or self.instance_digest_offset < 0
            or self.candidate_digest_length > 64
            or self.generation_digest_length > 64
            or self.instance_digest_offset + self.instance_digest_length > 64
            or self.release_commit_length > 40
            or self.release_tree_length > 64
            or self.release_seed_length > 64
        ):
            raise ValueError("部署身份派生策略非法")

    @staticmethod
    def _sha256(value: str, *, label: str) -> str:
        """校验并返回一个完整小写 SHA-256 摘要。

        参数:
            value（str）表示待校验摘要。
            label（str）表示失败时定位摘要职责的字段名。

        返回:
            str: 通过格式校验的原摘要。

        异常:
            ValueError: 摘要不是完整小写 SHA-256 时抛出。
        """

        if re.fullmatch(r"[0-9a-f]{64}", value) is None:
            raise ValueError(f"{label} 必须是完整小写 SHA-256")
        return value

    def candidate_ref(self, seed_digest: str) -> str:
        """派生候选登记引用。

        参数:
            seed_digest（str）表示冻结部署输入形成的 SHA-256。

        返回:
            str: 带显式候选职责的稳定引用。
        """

        seed = self._sha256(seed_digest, label="candidate seed")
        return f"candidate-{seed[: self.candidate_digest_length]}"

    @staticmethod
    def build_time(value: str) -> str:
        """校验并返回 Git 提交与 OCI created 共用的时区明确时间。

        参数:
            value（str）表示 ``git show --format=%cI`` 或等价 RFC 3339 时间文本。

        返回:
            str: 通过字面格式、日历日期和时区校验的原文本。

        异常:
            ValueError: 文本为空、日期非法、缺少时区或不符合规范格式时抛出。
        """

        if not isinstance(value, str) or _BUILD_TIME_PATTERN.fullmatch(value) is None:
            raise ValueError("build time 必须是带时区的规范提交时间")
        try:
            parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("build time 必须是有效日历时间") from exc
        if parsed.utcoffset() is None:
            raise ValueError("build time 必须包含明确时区")
        return value

    def storage_generation_ref(self, seed_digest: str) -> str:
        """派生候选空库的存储代际引用。

        参数:
            seed_digest（str）表示冻结部署输入形成的 SHA-256。

        返回:
            str: 带显式存储代际职责的稳定引用。
        """

        seed = self._sha256(seed_digest, label="generation seed")
        return f"generation-{seed[: self.generation_digest_length]}"

    def is_storage_generation_ref(self, value: object) -> bool:
        """判断未信任值是否符合本策略派生的 generation 引用形态。

        参数:
            value（object）表示来自 Profile、目录或存储状态的未信任引用。

        返回:
            bool: 前缀和十六进制摘要长度均与当前派生策略一致时为真。
        """

        return isinstance(value, str) and re.fullmatch(
            rf"generation-[0-9a-f]{{{self.generation_digest_length}}}",
            value,
        ) is not None

    def storage_instance_ref(self, seed_digest: str) -> str:
        """派生候选空库的物理实例引用。

        参数:
            seed_digest（str）表示冻结部署输入形成的 SHA-256。

        返回:
            str: 使用与代际不同摘要区间的稳定物理实例引用。
        """

        seed = self._sha256(seed_digest, label="instance seed")
        start = self.instance_digest_offset
        end = start + self.instance_digest_length
        return f"instance-{seed[start:end]}"

    def is_storage_instance_ref(self, value: object) -> bool:
        """判断未信任值是否符合本策略派生的物理 instance 引用形态。

        参数:
            value（object）表示来自 Profile、目录或存储状态的未信任引用。

        返回:
            bool: 前缀和十六进制摘要长度均与当前派生策略一致时为真。
        """

        return isinstance(value, str) and re.fullmatch(
            rf"instance-[0-9a-f]{{{self.instance_digest_length}}}",
            value,
        ) is not None

    def release_id(
        self,
        commit: str,
        tree_digest: str,
        seed_digest: str,
    ) -> str:
        """派生不可变 release 快照身份。

        参数:
            commit（str）表示待发布源码的完整小写 Git 提交。
            tree_digest（str）表示受控源码快照内容 SHA-256。
            seed_digest（str）表示 Profile、活动状态、配方和 release 输入形成的冻结摘要。

        返回:
            str: 同时绑定提交、源码树和部署输入的稳定 release 身份。

        异常:
            ValueError: 提交、源码树或部署输入摘要格式非法时抛出。
        """

        if re.fullmatch(r"[0-9a-f]{40}", commit) is None:
            raise ValueError("release commit 必须是完整小写 Git 提交")
        tree = self._sha256(tree_digest, label="release tree")
        seed = self._sha256(seed_digest, label="release seed")
        return (
            f"{commit[: self.release_commit_length]}-"
            f"{tree[: self.release_tree_length]}-"
            f"{seed[: self.release_seed_length]}"
        )

    def image_tag(self, commit: str, recipe_digest: str, *, instance_id: str | None = None) -> str:
        """派生构建内容标签；部署实例额外隔离可删除的 tag，不拆分底层镜像层。

        参数:
            commit（str）表示待发布源码的完整小写 Git 提交。
            recipe_digest（str）表示规范构建配方 SHA-256。
            instance_id（str | None）表示部署实例身份；独立镜像验收不绑定部署实例。

        返回:
            str: 完整提交、完整配方摘要及可选实例身份组成的不超过 128 字符的标签。

        异常:
            ValueError: 提交或配方摘要格式非法时抛出。
        """

        if re.fullmatch(r"[0-9a-f]{40}", commit) is None:
            raise ValueError("image commit 必须是完整小写 Git 提交")
        recipe = self._sha256(recipe_digest, label="image recipe")
        if instance_id is not None and re.fullmatch(r"[0-9a-f]{16}", instance_id) is None:
            raise ValueError("image instance 必须是完整小写实例标识")
        prefix = "" if instance_id is None else f"{instance_id}-"
        return f"{prefix}{commit}-{recipe}"


DEPLOYMENT_RELEASE_INPUT_SPECS: Final[tuple[DeploymentReleaseInputSpec, ...]] = (
    DeploymentReleaseInputSpec(
        "compose_digest",
        "deploy/docker-compose.yml",
        True,
        True,
    ),
    DeploymentReleaseInputSpec(
        "runtime_policy_digest",
        "deploy/runtime-policy.json",
        True,
        True,
    ),
    DeploymentReleaseInputSpec(
        "runtime_topology_digest",
        "src/agent_contracts/runtime_topology.json",
        True,
        True,
    ),
    DeploymentReleaseInputSpec(
        "public_surface_policy_digest",
        "scripts/governance/policies/public_surface_policy.json",
        False,
        True,
    ),
    DeploymentReleaseInputSpec(
        "runtime_configuration_deployment_digest",
        "src/agent_contracts/runtime_configuration_deployment.json",
        True,
        False,
    ),
    DeploymentReleaseInputSpec(
        "release_identity_digest",
        RELEASE_IDENTITY_PATH.as_posix(),
        False,
        True,
    ),
    DeploymentReleaseInputSpec(
        "supply_chain_digest",
        "release/supply-chain.lock.json",
        True,
        False,
    ),
)


DEPLOYMENT_PROJECT_NAME_POLICY: Final[DeploymentProjectNamePolicy] = DeploymentProjectNamePolicy(
    namespace="lyraflock",
    candidate_digest_length=20,
)


DEPLOYMENT_IDENTITY_POLICY: Final[DeploymentIdentityPolicy] = DeploymentIdentityPolicy(
    candidate_digest_length=20,
    generation_digest_length=20,
    instance_digest_offset=20,
    instance_digest_length=32,
    release_commit_length=12,
    release_tree_length=12,
    release_seed_length=12,
)


def deployment_release_input_specs_by_digest_key() -> (
    dict[
        str,
        DeploymentReleaseInputSpec,
    ]
):
    """返回经摘要键和相对路径闭合检查的 release 输入目录。

    返回:
        dict[str, DeploymentReleaseInputSpec]: 以 plan 摘要键索引的 release 输入规格副本。
    """

    result: dict[str, DeploymentReleaseInputSpec] = {}
    paths: set[str] = set()
    for spec in DEPLOYMENT_RELEASE_INPUT_SPECS:
        path = spec.relative_path
        if (
            spec.digest_key in result
            or path in paths
            or not is_canonical_deployment_repository_path(path)
            or type(spec.include_in_build_recipe) is not bool
            or type(spec.include_in_active_runtime_contract) is not bool
        ):
            raise RuntimeError("部署 release 输入摘要键或相对路径未闭合")
        result[spec.digest_key] = spec
        paths.add(path)
    return result


__all__ = [
    "DeploymentPlanMode",
    "PRODUCT_VERIFICATION_SCHEMA",
    "PRODUCT_VERIFICATION_REPORT_NAMES",
    "parse_product_verification",
    "deployment_file_tree_digest",
    "DEPLOYMENT_QUERY_EXTERNAL_COMMAND_TIMEOUT_SECONDS",
    "DEPLOYMENT_TRANSACTION_EXTERNAL_COMMAND_TIMEOUT_SECONDS",
    "DEPLOYMENT_PLAN_MODES",
    "DeploymentReleaseInputSpec",
    "DeploymentProjectNamePolicy",
    "DeploymentIdentityPolicy",
    "DEPLOYMENT_RELEASE_INPUT_SPECS",
    "DEPLOYMENT_PROJECT_NAME_POLICY",
    "DEPLOYMENT_IDENTITY_POLICY",
    "deployment_release_input_specs_by_digest_key",
    "validated_docker_compose_project_name",
]
