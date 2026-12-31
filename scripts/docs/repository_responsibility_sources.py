"""从文件自身或受控机器合同提取仓库职责导航使用的单行摘要。

本模块只解释一个已经进入安全 Git 候选快照的精确字节值，不负责发现文件或决定 README 生命周期。
手写文本复用统一职责解析器；完整生成物、标准依赖清单和具名结构化合同按格式身份提取导航元信息；只有
无法在既有严格格式中嵌入说明的少量机器资产才进入 exact registry。任何未知类型、重复 provider
或空泛摘要都会失败关闭，错误只报告路径、provider 类别和原因，不回显候选正文。完整业务校验由对应合同入口负责。
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Final, Literal, Self

from agent_contracts.deployment.container import DEPLOYMENT_IMAGE_SPECS
from agent_contracts.deployment.python_runtime import RELEASE_IDENTITY_SCHEMA
from agent_contracts.deployment.storage.descriptions import DATABASE_DESCRIPTIONS_SCHEMA
from agent_contracts.deployment.supply_chain import SUPPLY_CHAIN_LOCK_SCHEMA
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.runtime.tool_management import TOOL_CATALOG_SCHEMA
from agent_contracts.runtime_topology import RUNTIME_TOPOLOGY_SCHEMA
from knowledge_base.adapters.postgres.baseline_resources import POSTGRES_BASELINE_MANIFEST_SCHEMA
from scripts.common.generated_documents import (
    DEPENDENCY_LOCK_PATHS,
    EMBEDDING_PROFILE_PATH,
    FULLY_GENERATED_ARTIFACT_PATHS,
    GENERATED_CONTRACT_ROOT,
    UV_LOCK_PATH,
    is_fully_generated_artifact_path,
)
from scripts.common.generated_regions import (
    MarkdownGeneratedRegion,
    strip_markdown_generated_region,
    strip_preparsed_markdown_generated_region,
)
from scripts.common.repository_files import HeaderStyle, classify_governed_text_file
from scripts.common.repository_layout import PUBLIC_SURFACE_POLICY_RELATIVE_PATH
from scripts.common.responsibility_text import (
    markdown_title,
    markdown_title_and_responsibility,
    python_module_responsibility,
    source_header_responsibility,
)
from scripts.common.text_identity import (
    contains_unsafe_visible_text,
    is_unsafe_visible_text_character,
)
from scripts.docs.repository_responsibility_contract import RESPONSIBILITY_REGION_SPEC
from scripts.operations.edge_security.runtime import EDGE_RUNTIME_POLICY_SCHEMA

type ResponsibilityProviderName = Literal[
    "checksum-manifest",
    "dependency-lock",
    "generated-artifact",
    "json-schema-title",
    "license",
    "markdown-prose",
    "opaque-machine-registry",
    "openapi-title",
    "package-manifest",
    "python-docstring",
    "source-header",
    "structured-format",
    "typescript-config",
]
type OpaqueMachineAssetFormat = Literal["binary", "json", "jsonl"]

_MARKDOWN_LINK_PATTERN: Final[re.Pattern[str]] = re.compile(r"!?\[[^\]\r\n]*\]\s*(?:\([^\r\n)]*\)|\[[^\]\r\n]*\])")
_MARKDOWN_BLOCK_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^\s{0,3}(?:#{1,6}\s|[-+*>]\s|[0-9]{1,9}[.)]\s|\[[^\]\r\n]+\]:\s)"
)
_HTML_TAG_PATTERN: Final[re.Pattern[str]] = re.compile(r"<\s*/?\s*[A-Za-z][^>\r\n]*>")
_CHECKSUM_LINE_PATTERN: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{64}  \S(?:.*\S)?")
_GENERIC_SUMMARIES: Final[frozenset[str]] = frozenset(
    {
        "configuration file",
        "data file",
        "document",
        "generated file",
        "module",
        "script file",
        "仅供项目使用",
        "文档",
        "数据文件",
        "模块",
        "用于项目",
        "相关内容",
        "脚本文件",
        "配置文件",
    }
)
_RESPONSIBILITY_BODY_IDENTITY: Final[str] = (
    RESPONSIBILITY_REGION_SPEC.body_signature.partition(":")[2].partition(";")[0].strip().casefold()
)
_RESERVED_SUMMARY_FRAGMENTS: Final[tuple[str, ...]] = (
    "begin generated",
    "end generated",
    _RESPONSIBILITY_BODY_IDENTITY,
    "do not edit",
    "</details",
)


class ResponsibilitySourceError(ValueError):
    """表示一个候选无法形成安全且唯一的职责摘要。"""

    def __init__(self, path: Path, provider: str, reason: str) -> None:
        """使用不含候选正文的稳定三元诊断构造异常。

        参数:
            path（Path）表示无法形成职责摘要的仓库相对候选路径。
            provider（str）表示发现失败的 provider 或分类阶段。
            reason（str）表示不含候选正文的失败原因。
        """

        diagnostic_path = "".join(
            character if not is_unsafe_visible_text_character(character) else f"\\u{ord(character):04x}"
            for character in path.as_posix()
        )
        super().__init__(f"{diagnostic_path} [{provider}]: {reason}")
        self.path = path
        self.provider = provider
        self.reason = reason


@dataclass(frozen=True, slots=True)
class FileResponsibility:
    """文件的职责来源、摘要，以及随 Markdown 摘要解析出的标题。"""

    provider: ResponsibilityProviderName
    summary: str
    title: str | None = None


@dataclass(frozen=True, slots=True)
class OpaqueMachineAssetSpec:
    """一个不能修改既有机器格式来承载人类说明的 exact 登记。"""

    path: Path
    payload_format: OpaqueMachineAssetFormat
    responsibility: str


@dataclass(frozen=True, slots=True)
class _StructuredMachineFormatSpec:
    """一个由文件内 schema 身份选择的机器合同职责。"""

    format_id: str
    responsibility: str


_STRUCTURED_MACHINE_FORMAT_SPECS: Final[tuple[_StructuredMachineFormatSpec, ...]] = (
    _StructuredMachineFormatSpec(
        "lyraflockSystemPackageInputs/v1",
        "锁定镜像系统包、Debian 官方签名索引和 Python 安装工具，供断网升级与完整资产分发消费。",
    ),
    _StructuredMachineFormatSpec(
        DATABASE_DESCRIPTIONS_SCHEMA,
        "维护所属数据库对象的中文语义与实现引用，供原生元数据发布、离线查询和参考文档共同消费。",
    ),
    _StructuredMachineFormatSpec(
        EDGE_RUNTIME_POLICY_SCHEMA,
        "声明边缘入口的 TLS、ACL、Compose、systemd 与 PKI 安全策略，供部署预检和边缘运行校验消费。",
    ),
    _StructuredMachineFormatSpec(
        RELEASE_IDENTITY_SCHEMA,
        "声明当前发布版本、模块实现与工具链身份，供发布同步器、构建和运行时一致性校验消费。",
    ),
    _StructuredMachineFormatSpec(
        RUNTIME_TOPOLOGY_SCHEMA,
        "声明正式服务角色、端口、容器网络和候选地址分配，供 Compose 预检与运行探针共同消费。",
    ),
    _StructuredMachineFormatSpec(
        SUPPLY_CHAIN_LOCK_SCHEMA,
        "锁定容器镜像、源码工具、部署工具和 GitHub Actions 身份，供供应链检查与可复现构建消费。",
    ),
    _StructuredMachineFormatSpec(
        POSTGRES_BASELINE_MANIFEST_SCHEMA,
        "声明 PostgreSQL 建库分片顺序、目录身份和能力授权闭集，供基线安装与目录一致性校验使用。",
    ),
)
_STRUCTURED_MACHINE_FORMAT_BY_ID: Final[Mapping[str, _StructuredMachineFormatSpec]] = MappingProxyType(
    {spec.format_id: spec for spec in _STRUCTURED_MACHINE_FORMAT_SPECS}
)
if len(_STRUCTURED_MACHINE_FORMAT_BY_ID) != len(_STRUCTURED_MACHINE_FORMAT_SPECS):
    raise RuntimeError("结构化机器格式身份不得重复")

PRODUCTION_OPAQUE_MACHINE_ASSET_SPECS: Final[tuple[OpaqueMachineAssetSpec, ...]] = (
    OpaqueMachineAssetSpec(
        path=Path("docs/examples/guide.pdf"), payload_format="binary",
        responsibility="提供虚构图书馆的借阅规则，用于核对 PDF 引用和常规借阅上限。",
    ),
    OpaqueMachineAssetSpec(
        path=Path("docs/examples/visits.xlsx"), payload_format="binary",
        responsibility="提供三日到馆记录，用于核对工作表位置和无记录日期。",
    ),
    OpaqueMachineAssetSpec(
        path=Path("docs/examples/notice.png"), payload_format="binary",
        responsibility="展示临时调整借阅上限的通知，用于比对图片文字和规则的生效日期。",
    ),
    # PNG 原图不嵌入文档标题，替代文字和操作说明由引用它的页面维护。
    OpaqueMachineAssetSpec(
        path=Path("docs/frontend/workbench.png"),
        payload_format="binary",
        responsibility="展示普通成员首次打开工作台时的导航、消息输入区和常用智能体入口。",
    ),
    OpaqueMachineAssetSpec(
        path=Path("docs/frontend/citation.png"),
        payload_format="binary",
        responsibility="展示入门练习中脚注对应的 PDF 摘录与原文位置。",
    ),
    OpaqueMachineAssetSpec(
        path=Path("docs/product-preview/images/workbench.png"),
        payload_format="binary",
        responsibility="在工作台选择智能体、发起对话，查看读书会的三项任务。",
    ),
    OpaqueMachineAssetSpec(
        path=Path("docs/product-preview/images/agent-gallery.png"),
        payload_format="binary",
        responsibility="在智能体广场查看平台助手和个人创建的活动统筹助手。",
    ),
    OpaqueMachineAssetSpec(
        path=Path("docs/product-preview/images/agent-editor.png"),
        payload_format="binary",
        responsibility="为活动统筹助手设置职责、回答风格、开场白和推荐问题。",
    ),
    OpaqueMachineAssetSpec(
        path=Path("docs/product-preview/images/conversation.png"),
        payload_format="binary",
        responsibility="活动统筹助手按签到、开场和散场的时间列出现场分工。",
    ),
    OpaqueMachineAssetSpec(
        path=Path("docs/product-preview/images/workflow.png"),
        payload_format="binary",
        responsibility="把名额复核和起草通知设为汇总步骤的两项前置任务。",
    ),
    OpaqueMachineAssetSpec(
        path=Path("docs/product-preview/images/collaboration.png"),
        payload_format="binary",
        responsibility="查看两个助手并行执行任务时，活动统筹助手等待前两项结果的状态。",
    ),
    OpaqueMachineAssetSpec(
        path=Path("docs/product-preview/images/task-result.png"),
        payload_format="binary",
        responsibility="在任务中心核对确认人数、候补人数和读者签到通知。",
    ),
    OpaqueMachineAssetSpec(
        path=Path("docs/product-preview/images/execution-log.png"),
        payload_format="binary",
        responsibility="查看汇总任务的模型调用和结果核验记录，核对各步骤耗时。",
    ),
    OpaqueMachineAssetSpec(
        path=Path("tests/unit/runtime/caddy-workbench.json"),
        payload_format="json",
        responsibility="记录工作台网关配置经 Caddy 转换的结构，用于检验同源路由、代理范围和访问限制。",
    ),
    OpaqueMachineAssetSpec(
        path=Path("deploy/knowledge_base/external-embedding-images.json"),
        payload_format="json",
        responsibility="按知识库候选摘要和外部镜像 ID 登记实测通过的嵌入运行组件，供实例编译与节点导入核对。",
    ),
    OpaqueMachineAssetSpec(
        path=Path("deploy/workbench-compose-setup-modules.json"),
        payload_format="json",
        responsibility="限定单机容器安装镜像的 Python 入口，供构建工具收集安装与维护所需的源码。",
    ),
    # 角色清单的严格 JSON schema 不接受说明字段；路径随镜像合同派生。
    *(
        OpaqueMachineAssetSpec(
            path=Path(spec.runtime_module_contract),
            payload_format="json",
            responsibility=(
                f"声明 {spec.role} 镜像获准进入角色源码闭包的 Python 入口模块，供运行源码 stager 和容器安全测试校验。"
            ),
        )
        for spec in DEPLOYMENT_IMAGE_SPECS
        if spec.runtime_module_contract is not None
    ),
    # 策略的精确键集合进入发布摘要，不能插入文档字段。
    OpaqueMachineAssetSpec(
        path=PUBLIC_SURFACE_POLICY_RELATIVE_PATH,
        payload_format="json",
        responsibility=("声明网关允许代理和禁止暴露的 HTTP 路径前缀，供公开面治理检查与发布输入摘要共同消费。"),
    ),
    # 包资源由严格策略模型解析，职责说明不能成为额外策略字段。
    OpaqueMachineAssetSpec(
        path=Path("src/app/policies/material_readiness_policy.json"),
        payload_format="json",
        responsibility=("声明已登记材料域是否允许真实集成及其阻断原因，供资源打开、调用和 readiness 判定消费。"),
    ),
    # 校准案例只承载可复建的样本数据，职责说明留在登记处。
    OpaqueMachineAssetSpec(
        path=Path("scripts/knowledge_base/internal_development_calibration_cases.json"),
        payload_format="json",
        responsibility="声明内部校准六题的合成来源、原文事实与两阶段预期，供样本生成和结果核对共用。",
    ),
    # JSONL 的每一行都作为样本消费，文件级说明会被误读为用例。
)


class _UnparsedReadmeRegion:
    """区分尚未解析与已证明不存在生成区的内部 sentinel。"""


_UNPARSED_README_REGION: Final[_UnparsedReadmeRegion] = _UnparsedReadmeRegion()


class RepositoryResponsibilityProvider:
    """解析活动导航闭包中的文件职责，并维护 opaque registry 完整性。"""

    def __init__(self, specs: Sequence[OpaqueMachineAssetSpec] = PRODUCTION_OPAQUE_MACHINE_ASSET_SPECS) -> None:
        """冻结 exact specs，并立即拒绝重复或可由路径类型直接识别的登记。

        参数:
            specs（Sequence[OpaqueMachineAssetSpec]）表示无法内嵌说明的机器资产 exact 登记。

        异常:
            ResponsibilitySourceError: 登记路径重复、字段无效或资产已有其他静态 provider 时抛出。
        """

        self._opaque_specs = tuple(specs)
        self._opaque_by_path = self._validate_spec_definitions(self._opaque_specs)

    @classmethod
    def production(cls, active_paths: Collection[Path]) -> Self:
        """构造生产 provider，并证明每条 exact spec 在活动候选闭包中恰有一个匹配。

        参数:
            active_paths（Collection[Path]）表示全部活动 README 导航闭包中的候选路径。

        返回:
            Self: 已冻结生产登记且验证不存在零匹配条目的职责 provider。

        异常:
            ResponsibilitySourceError: 生产登记自身无效或没有对应活动候选时抛出。
        """

        provider = cls(PRODUCTION_OPAQUE_MACHINE_ASSET_SPECS)
        provider.validate_registry(active_paths)
        return provider

    def validate_registry(self, active_paths: Collection[Path]) -> None:
        """验证 exact registry 没有因文件删除、迁移或转只读而留下零匹配条目。

        参数:
            active_paths（Collection[Path]）表示全部活动 README 导航闭包中的候选路径。

        异常:
            ResponsibilitySourceError: 任一 exact 登记没有对应活动候选时抛出。
        """

        active = frozenset(active_paths)
        stale = tuple(sorted(set(self._opaque_by_path) - active, key=lambda path: path.as_posix()))
        if stale:
            rendered = ", ".join(path.as_posix() for path in stale)
            raise ResponsibilitySourceError(
                stale[0],
                "opaque-machine-registry",
                f"生产登记没有活动候选匹配: {rendered}",
            )

    def describe(
        self,
        path: Path,
        payload: bytes,
        *,
        readme_region: MarkdownGeneratedRegion | None | _UnparsedReadmeRegion = _UNPARSED_README_REGION,
    ) -> FileResponsibility:
        """从候选字节提取职责。README 可传入同一快照解析出的生成区，None 表示已确认无生成区。"""

        self._validate_path(path)
        if path.name != "README.md" and not isinstance(readme_region, _UnparsedReadmeRegion):
            raise ResponsibilitySourceError(path, "markdown-prose", "预解析生成区只适用于 README")
        try:
            classification = classify_governed_text_file(path)
        except (RuntimeError, ValueError):
            raise ResponsibilitySourceError(path, "classification", "统一文本类型合同无法唯一分类") from None
        registered = self._opaque_by_path.get(path)
        if classification is None:
            if registered is None:
                raise ResponsibilitySourceError(path, "classification", "未知机器或二进制资产没有职责 provider")
            _validate_opaque_payload(path, payload, registered.payload_format)
            return self._result(path, "opaque-machine-registry", registered.responsibility)
        if classification.category == "frozen_archive":
            raise ResponsibilitySourceError(path, "lifecycle", "只读子树叶文件不得进入活动职责 provider")

        if classification.category == "derived":
            if registered is not None:
                raise ResponsibilitySourceError(path, "opaque-machine-registry", "完整生成物同时存在 exact 登记")
            if path.suffix.casefold() == ".json":
                payload_object = _parse_json_object(path, payload, "structured-format")
                named_contract = _named_json_contract_responsibility(path, payload_object)
                if named_contract is not None:
                    provider, summary = named_contract
                    return self._result(path, provider, summary)
                if path in FULLY_GENERATED_ARTIFACT_PATHS:
                    return self._result(path, "generated-artifact", self._generated_artifact_summary(path, payload))
                raise ResponsibilitySourceError(
                    path,
                    "generated-artifact",
                    "派生 JSON 不属于可内在验证的 OpenAPI 或 JSON Schema 合同",
                )
            return self._result(path, "generated-artifact", self._generated_artifact_summary(path, payload))
        if classification.category == "header":
            if registered is not None:
                raise ResponsibilitySourceError(path, "opaque-machine-registry", "手写自描述文件同时存在 exact 登记")
            return self._describe_header(
                path,
                payload,
                classification.header_style,
                readme_region=readme_region,
            )
        if classification.category != "machine":
            raise ResponsibilitySourceError(path, "classification", "统一文本类型合同返回未知类别")
        return self._describe_machine(path, payload, registered)

    @staticmethod
    def _validate_spec_definitions(
        specs: Sequence[OpaqueMachineAssetSpec],
    ) -> Mapping[Path, OpaqueMachineAssetSpec]:
        """校验 exact specs 的身份、职责摘要和静态 provider 排他性。"""

        by_path: dict[Path, OpaqueMachineAssetSpec] = {}
        for spec in specs:
            RepositoryResponsibilityProvider._validate_path(spec.path)
            if spec.path in by_path:
                raise ResponsibilitySourceError(spec.path, "opaque-machine-registry", "exact 登记路径重复")
            classification = classify_governed_text_file(spec.path)
            if spec.payload_format == "binary":
                if classification is not None:
                    raise ResponsibilitySourceError(
                        spec.path,
                        "opaque-machine-registry",
                        "binary 登记只能覆盖统一文本分类器无法解码的资产",
                    )
            elif (
                classification is None
                or classification.category != "machine"
                or spec.path.suffix.casefold() != f".{spec.payload_format}"
            ):
                raise ResponsibilitySourceError(
                    spec.path,
                    "opaque-machine-registry",
                    f"{spec.payload_format} 登记不是匹配后缀的未知机器文本",
                )
            if is_fully_generated_artifact_path(spec.path):
                raise ResponsibilitySourceError(spec.path, "opaque-machine-registry", "完整生成物不得进入 exact 登记")
            if _is_standard_manifest_path(spec.path):
                raise ResponsibilitySourceError(
                    spec.path,
                    "opaque-machine-registry",
                    "标准结构化清单不得进入 exact 登记",
                )
            _validate_summary(spec.path, "opaque-machine-registry", spec.responsibility)
            by_path[spec.path] = spec
        return MappingProxyType(by_path)

    @staticmethod
    def _validate_path(path: Path) -> None:
        """拒绝绝对路径、点段与空仓库身份。"""

        if path.is_absolute() or not path.parts or any(part in {"", ".", ".."} for part in path.parts):
            raise ResponsibilitySourceError(path, "path", "候选必须是规范仓库相对路径")

    def _describe_header(
        self,
        path: Path,
        payload: bytes,
        header_style: HeaderStyle | None,
        *,
        readme_region: MarkdownGeneratedRegion | None | _UnparsedReadmeRegion,
    ) -> FileResponsibility:
        """按统一文本分类调用 Python、Markdown 或职责头解析器。"""

        source = _decode_utf8_text(path, payload, "source-header")
        try:
            if header_style == "python":
                summary = python_module_responsibility(path, source)
                provider: ResponsibilityProviderName = "python-docstring"
            elif header_style == "markdown":
                if path.name == "README.md":
                    manual_source = (
                        strip_markdown_generated_region(
                            path,
                            source,
                            spec=RESPONSIBILITY_REGION_SPEC,
                        )
                        if isinstance(readme_region, _UnparsedReadmeRegion)
                        else strip_preparsed_markdown_generated_region(
                            source,
                            region=readme_region,
                        )
                    )
                else:
                    manual_source = source
                title, summary = markdown_title_and_responsibility(path, manual_source)
                return self._result(path, "markdown-prose", summary, title=title)
            elif header_style is not None:
                summary = source_header_responsibility(
                    path,
                    source,
                    header_style,
                )
                provider = "source-header"
            else:
                raise ResponsibilitySourceError(path, "source-header", "header 类别缺少注释语法")
        except ResponsibilitySourceError:
            raise
        except ValueError:
            raise ResponsibilitySourceError(path, "source-header", "手写职责说明缺失或无法解析") from None
        return self._result(path, provider, summary)

    def _describe_machine(
        self,
        path: Path,
        payload: bytes,
        registered: OpaqueMachineAssetSpec | None,
    ) -> FileResponsibility:
        """解析标准机器合同；仅在没有自描述 provider 时使用 exact registry。"""

        if registered is not None:
            payload_object = _validate_opaque_payload(path, payload, registered.payload_format)
            if (
                payload_object is not None
                and _structured_json_responsibility(path, payload_object) is not None
            ):
                raise ResponsibilitySourceError(path, "opaque-machine-registry", "机器资产已有自描述 provider")
            return self._result(path, "opaque-machine-registry", registered.responsibility)

        standard = _standard_machine_responsibility(path, payload)
        if standard is not None:
            provider, summary = standard
            return self._result(path, provider, summary)
        raise ResponsibilitySourceError(path, "machine", "未知机器资产没有类型化职责 provider")

    @staticmethod
    def _generated_artifact_summary(path: Path, payload: bytes) -> str:
        """文档目录采用生成页的标题，其他制品按交付类型说明用途。"""

        suffix = path.suffix.casefold()
        if path.is_relative_to(GENERATED_CONTRACT_ROOT):
            return "由正式合同生成器维护的 API 快照，用于核对跨端接口与发布身份。"
        if suffix == ".md":
            return markdown_title(path, _decode_utf8_text(path, payload, "generated-artifact"))
        if suffix in {".ts", ".tsx"}:
            return "根据工作台 OpenAPI 生成的 TypeScript 接口类型与路径方法定义，供页面编译和接口检查使用。"
        if suffix == ".py":
            return "根据发布身份生成的 Python 常量，供运行时读取和发布一致性检查使用。"
        if path == EMBEDDING_PROFILE_PATH:
            return "从当前知识库候选锁生成的嵌入配置，供建库、查询、评测和索引配对检查使用。"
        if path.name == ".python-version":
            return "锁定受支持的本地工具链版本，供版本管理器和发布身份一致性检查消费。"
        return "由登记生成器维护的运行合同，供部署预检和发布摘要校验使用。"

    @staticmethod
    def _result(
        path: Path,
        provider: ResponsibilityProviderName,
        summary: str,
        *,
        title: str | None = None,
    ) -> FileResponsibility:
        """集中执行摘要安全校验并构造不可变结果。"""

        _validate_summary(path, provider, summary)
        return FileResponsibility(provider=provider, summary=summary, title=title)


def _standard_machine_responsibility(
    path: Path,
    payload: bytes,
) -> tuple[ResponsibilityProviderName, str] | None:
    """识别依赖锁、标准清单及具名 JSON/OpenAPI 格式。"""

    if path == Path("LICENSE"):
        source = _decode_utf8_text(path, payload, "license")
        if not source.startswith("MIT License\n") or "Copyright (c)" not in source:
            raise ResponsibilitySourceError(path, "license", "MIT 许可缺少标题或版权声明")
        return "license", "规定项目代码的 MIT 授权条件、版权声明与免责声明。"

    if path == UV_LOCK_PATH:
        source = _decode_utf8_text(path, payload, "dependency-lock")
        try:
            parsed = tomllib.loads(source)
        except tomllib.TOMLDecodeError:
            raise ResponsibilitySourceError(path, "dependency-lock", "uv 锁文件不是合法 TOML") from None
        if not isinstance(parsed.get("package"), list) or not isinstance(parsed.get("version"), int):
            raise ResponsibilitySourceError(path, "dependency-lock", "uv 锁文件缺少版本或包闭包")
        return (
            "dependency-lock",
            "锁定 Python 依赖的解析版本、来源和校验信息，供 uv 锁定安装与供应链一致性检查消费。",
        )

    if path.name == "package-lock.json":
        payload_object = _parse_json_object(path, payload, "dependency-lock")
        if not isinstance(payload_object.get("name"), str) or not isinstance(
            payload_object.get("lockfileVersion"), int
        ):
            raise ResponsibilitySourceError(path, "dependency-lock", "npm 锁文件缺少包身份或格式版本")
        return (
            "dependency-lock",
            "锁定 npm 依赖闭包、解析版本与完整性信息，供 npm 锁定安装和供应链一致性检查消费。",
        )

    if path.name == "go.mod":
        source = _decode_utf8_text(path, payload, "dependency-lock")
        if len(re.findall(r"(?m)^module\s+\S+\s*$", source)) != 1 or not re.search(r"(?m)^require\s", source):
            raise ResponsibilitySourceError(path, "dependency-lock", "Go 模块清单缺少模块身份或依赖声明")
        return (
            "dependency-lock",
            "锁定 Gateway 构建的 Go 模块版本与依赖图，供离线构建和模块安全升级消费。",
        )

    if path.name == "go.sum":
        source = _decode_utf8_text(path, payload, "dependency-lock")
        lines = tuple(source.splitlines())
        if not lines or any(re.fullmatch(r"\S+ v\S+ h1:[A-Za-z0-9+/]{43}=", line) is None for line in lines):
            raise ResponsibilitySourceError(path, "dependency-lock", "Go 模块校验和格式非法或为空")
        return (
            "dependency-lock",
            "记录 Gateway Go 模块及元数据的官方内容校验和，供 Go 校验离线构建输入。",
        )

    if path in DEPENDENCY_LOCK_PATHS:
        raise ResponsibilitySourceError(path, "dependency-lock", "已登记依赖锁缺少对应标准格式 provider")

    if path.name == "SHA256SUMS.txt":
        source = _decode_utf8_text(path, payload, "checksum-manifest")
        lines = tuple(line for line in source.splitlines() if line)
        if not lines or any(_CHECKSUM_LINE_PATTERN.fullmatch(line) is None for line in lines):
            raise ResponsibilitySourceError(path, "checksum-manifest", "SHA256 清单格式非法或为空")
        return (
            "checksum-manifest",
            "记录固定文档或合同文件的 SHA-256 摘要，供只读内容完整性校验消费。",
        )

    if path.suffix.casefold() not in {".json", ".jsonl"}:
        return None
    if path.suffix.casefold() == ".jsonl":
        return None

    payload_object = _parse_json_object(path, payload, "structured-format")
    if path.name == "package.json":
        name = payload_object.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ResponsibilitySourceError(path, "package-manifest", "npm 清单缺少非空包身份")
        return (
            "package-manifest",
            f"声明 npm 包 {name.strip()} 的身份、依赖及工具配置，供 npm 安装和对应工具入口消费。",
        )

    if path.name == "tsconfig.json" or (path.name.startswith("tsconfig.") and path.name.endswith(".json")):
        if not isinstance(payload_object.get("compilerOptions"), Mapping):
            raise ResponsibilitySourceError(path, "typescript-config", "TypeScript 配置缺少 compilerOptions")
        return (
            "typescript-config",
            "声明 TypeScript 编译器、模块解析和源码包含边界，供前端类型检查与构建消费。",
        )

    return _structured_json_responsibility(path, payload_object)


def _named_json_contract_responsibility(
    path: Path,
    payload_object: Mapping[str, object],
) -> tuple[ResponsibilityProviderName, str] | None:
    """只读取导航所需的合同元信息；完整格式校验归合同入口，不遍历或解析正文引用。"""

    if "openapi" in payload_object:
        openapi_version = payload_object.get("openapi")
        info = payload_object.get("info")
        if not isinstance(openapi_version, str) or re.fullmatch(r"3\.(?:0|1)\.\d+", openapi_version) is None:
            raise ResponsibilitySourceError(path, "openapi-title", "OpenAPI 合同版本不受支持")
        if not isinstance(info, Mapping) or not isinstance(payload_object.get("paths"), Mapping):
            raise ResponsibilitySourceError(path, "openapi-title", "OpenAPI 合同缺少 info 或 paths")
        title = info.get("title")
        version = info.get("version")
        if not isinstance(title, str) or not title.strip() or not isinstance(version, str) or not version.strip():
            raise ResponsibilitySourceError(path, "openapi-title", "OpenAPI 合同缺少 info.title 或 info.version")
        return (
            "openapi-title",
            f"{title.strip()} 的 OpenAPI 合同，供接口实现、客户端生成和协议一致性校验消费。",
        )

    if payload_object.get("schema") == TOOL_CATALOG_SCHEMA:
        return "generated-artifact", "领域工具定义生成的完整软件目录，供宿主工具查询和语义差异比较消费。"

    schema_uri = payload_object.get("$schema")
    schema_title = payload_object.get("title")
    schema_path = path.name.endswith(".schema.json")
    if schema_path or "$schema" in payload_object:
        if schema_uri is not None and schema_uri not in {
            "https://json-schema.org/draft/2020-12/schema",
            "https://json-schema.org/draft/2020-12/schema#",
        }:
            raise ResponsibilitySourceError(path, "json-schema-title", "JSON Schema draft URI 不受支持")
        if not isinstance(schema_title, str) or not schema_title.strip():
            raise ResponsibilitySourceError(path, "json-schema-title", "JSON Schema 缺少非空 title")
        return (
            "json-schema-title",
            f"{schema_title.strip()} 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。",
        )
    return None


def _structured_json_responsibility(
    path: Path,
    payload_object: Mapping[str, object],
) -> tuple[ResponsibilityProviderName, str] | None:
    """按具名 API 合同、测试资料说明或项目 schema 身份选择职责。"""

    named_contract = _named_json_contract_responsibility(path, payload_object)
    if named_contract is not None:
        return named_contract
    if path.is_relative_to(Path("tests/fixtures")) and "fixture_version" in payload_object:
        version = payload_object["fixture_version"]
        description = payload_object.get("description")
        if type(version) is not int or version < 1 or not isinstance(description, str):
            raise ResponsibilitySourceError(path, "structured-format", "测试资料必须声明有效版本和职责说明")
        # 此处只识别资料自描述；事实、场景和预期结果由消费资料的验收程序校验。
        return "structured-format", description
    format_id = payload_object.get("schema")
    if not isinstance(format_id, str):
        return None
    format_spec = _STRUCTURED_MACHINE_FORMAT_BY_ID.get(format_id)
    if format_spec is None:
        return None
    return "structured-format", format_spec.responsibility


def _parse_json_object(path: Path, payload: bytes, provider: str) -> Mapping[str, object]:
    """复用严格 JSON 解析并校验 object 根类型，解析失败转换为不含正文的职责来源错误。"""

    source = _decode_utf8_text(path, payload, provider)
    try:
        parsed = loads_strict_json(source)
    except ValueError:
        raise ResponsibilitySourceError(path, provider, "机器文件不是无重复键的合法 JSON") from None
    if not isinstance(parsed, Mapping):
        raise ResponsibilitySourceError(path, provider, "机器 JSON 顶层必须是 object")
    normalized: dict[str, object] = {}
    for key, value in parsed.items():
        if not isinstance(key, str):
            raise ResponsibilitySourceError(path, provider, "机器 JSON object 的键必须是字符串")
        normalized[key] = value
    return MappingProxyType(normalized)


def _validate_opaque_payload(
    path: Path,
    payload: bytes,
    payload_format: OpaqueMachineAssetFormat,
) -> Mapping[str, object] | None:
    """证明 exact 登记只覆盖其声明格式，并返回可检查自描述身份的 JSON object。"""

    if payload_format == "binary":
        return None
    if payload_format == "json":
        return _parse_json_object(path, payload, "opaque-machine-registry")
    if payload_format == "jsonl":
        source = _decode_utf8_text(path, payload, "opaque-machine-registry")
        lines = tuple(line for line in source.splitlines() if line.strip())
        if not lines:
            raise ResponsibilitySourceError(path, "opaque-machine-registry", "JSONL 机器资产不得为空")
        for line in lines:
            try:
                loads_strict_json(line)
            except ValueError:
                raise ResponsibilitySourceError(
                    path,
                    "opaque-machine-registry",
                    "JSONL 机器资产含非法或重复键记录",
                ) from None
        return None
    raise AssertionError(f"未处理的 opaque 机器格式: {payload_format}")


def _decode_utf8_text(path: Path, payload: bytes, provider: str) -> str:
    """只为已分类文本严格解码 UTF-8，并先拒绝明显二进制字节。"""

    if b"\0" in payload or payload.startswith((b"\xff\xfe", b"\xfe\xff")):
        raise ResponsibilitySourceError(path, provider, "候选是二进制或非 UTF-8 文本")
    try:
        return payload.decode("utf-8")
    except UnicodeDecodeError:
        raise ResponsibilitySourceError(path, provider, "候选不是合法 UTF-8 文本") from None


def _validate_summary(path: Path, provider: str, summary: str) -> None:
    """拒绝空泛、路径复述、控制字符及可改变 README 结构的摘要。"""

    normalized = " ".join(summary.split()).strip()
    if normalized != summary.strip() or len(normalized) < 8:
        raise ResponsibilitySourceError(path, provider, "职责摘要必须是具体的单行说明")
    if normalized.casefold() in _GENERIC_SUMMARIES:
        raise ResponsibilitySourceError(path, provider, "职责摘要过于空泛")
    if contains_unsafe_visible_text(summary):
        raise ResponsibilitySourceError(path, provider, "职责摘要含控制或不可见字符")
    lowered = normalized.casefold()
    if any(fragment in lowered for fragment in _RESERVED_SUMMARY_FRAGMENTS):
        raise ResponsibilitySourceError(path, provider, "职责摘要含生成区或 details 保留声明")
    if _HTML_TAG_PATTERN.search(normalized) is not None or "<!--" in normalized or "-->" in normalized:
        raise ResponsibilitySourceError(path, provider, "职责摘要含 HTML 注入")
    if _MARKDOWN_LINK_PATTERN.search(normalized) is not None or "](" in normalized:
        raise ResponsibilitySourceError(path, provider, "职责摘要含 Markdown 链接注入")
    if _MARKDOWN_BLOCK_PATTERN.search(normalized) is not None:
        raise ResponsibilitySourceError(path, provider, "职责摘要含 Markdown 块级注入")
    path_forms = {
        path.as_posix().casefold(),
        path.name.casefold(),
        path.stem.casefold(),
        f"文件名 {path.name}".casefold(),
        f"文件名：{path.name}".casefold(),
        f"file {path.name}".casefold(),
    }
    if normalized.strip("`'\" ").casefold() in path_forms:
        raise ResponsibilitySourceError(path, provider, "职责摘要只能复述路径或文件名")


def _is_standard_manifest_path(path: Path) -> bool:
    """判断路径身份已经足以选择标准机器 provider。"""

    return (
        path in DEPENDENCY_LOCK_PATHS
        or path == Path("LICENSE")
        or path.name in {"package-lock.json", "package.json", "go.mod", "go.sum", "SHA256SUMS.txt", "tsconfig.json"}
        or (path.name.startswith("tsconfig.") and path.name.endswith(".json"))
    )
