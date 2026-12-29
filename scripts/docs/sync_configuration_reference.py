"""从 Settings 元数据与部署静态合同生成应用运行配置完整参考。

应用字段与分组来自 Settings；Profile 输入、派生项及 Secret、TLS 和公开身份绑定来自部署合同。
生成过程不读取环境变量、Secret 文件或本地配置。
输出文件带 generated marker；``--check`` 比较字段、默认值、范围、来源和分组与生成结果是否一致。
"""

from __future__ import annotations

import argparse
import re
import unicodedata
from collections.abc import Mapping, Sequence
from functools import cache
from pathlib import Path
from typing import Any, Literal, get_args, get_origin

from pydantic.fields import FieldInfo
from pydantic_core import PydanticUndefined

from agent_contracts.deployment.configuration import (
    DEPLOYMENT_EDGE_PUBLIC_IDENTITY_BINDING,
    DEPLOYMENT_INPUT_SPECS,
    DEPLOYMENT_PROFILE_SCHEMA,
    DEPLOYMENT_SECRET_BINDINGS,
    DEPLOYMENT_TLS_BINDINGS,
    deployment_input_specs_by_role,
)
from agent_contracts.deployment.container import DEPLOYMENT_CONTAINER_FILESYSTEM
from agent_contracts.edge_public_identity import EDGE_PUBLIC_IDENTITY_SCHEMA
from app.settings.config import (
    ConfigDeploymentExposure,
    ConfigInputKind,
    ConfigProjectionNamespace,
    ConfigValueSource,
    Settings,
    config_activation_binding,
    config_deployment_rule,
    config_environment_name,
    config_input_kind,
    config_projection_binding,
    config_value_documentation,
    config_value_policy,
    runtime_config_group_fields,
    runtime_config_invariant_specs,
    runtime_config_value_sources,
    runtime_deployment_environment_rules,
)
from scripts.common.console import print_detail, print_fail, print_pass
from scripts.common.generated_documents import (
    CONFIGURATION_REFERENCE_MARKER,
    CONFIGURATION_REFERENCE_PATH,
)
from scripts.common.repository_layout import REPOSITORY_ROOT as _ROOT
from scripts.common.repository_outputs import (
    read_repository_text_file,
    write_repository_text_file,
)
from scripts.operations.runtime.compose_contract import host_secret_file_requirements

_TARGET = _ROOT / CONFIGURATION_REFERENCE_PATH
_MARKER = CONFIGURATION_REFERENCE_MARKER


def render_configuration_reference() -> str:
    """根据 Settings 字段元数据与部署静态合同渲染完整 Markdown。

    返回:
        str: 带 generated marker、配置表、来源优先级和互斥关系的 UTF-8 Markdown。

    异常:
        RuntimeError: Settings 分组、投影字段、来源映射、Secret 权限合同或字段展示元数据无法形成闭集。
    """

    value_sources_by_field = runtime_config_value_sources()
    lines = [
        _MARKER,
        "# 应用运行配置完整参考",
        "",
        "应用进程将环境变量读入扁平、不可变的 `Settings`。下表按用途列出字段，部署部分列出 Profile 输入、"
        "Plan 派生项以及 Secret、TLS 和公开身份绑定。运行时只接受规范 `LYRAFLOCK_AI_*` 环境变量。"
        "`SECRET_FILE_REFERENCE` 字段只承载私密文件路径，不承载 Secret 内容。未知项目键、未登记别名、非有限浮点数和"
        "互斥开关冲突均启动失败。",
        "",
        "启动器必须显式提供绝对 `application_root`。`_FILE` 相对路径先在该根内展开，再通过统一私密文件"
        "读取边界校验链接、硬链接、owner、POSIX mode 或 Windows ACL 及打开前后文件身份；Settings 中全部"
        "非空 `PATH` 字段由 `local_path` 元数据在组合根一次冻结为绝对路径，相对点段不得逃逸应用根。显式绝对"
        f"路径可指向 `{DEPLOYMENT_CONTAINER_FILESYSTEM.secret_mount_root}` 等受管挂载。"
        "基础设施只消费已经冻结的绝对路径。",
        "",
        _host_secret_permission_summary(),
        "",
        "`python start.py --show-config` 输出设置及来源。凭据通过受管文件绑定，展示的路径也需妥善保管。",
        "",
        "`./lyfk network show` 汇总当前实例的网络、来源和运行证据，仅用于核对配置。"
        "实际连接状态按[运维手册](../../deploy/OPERATIONS.md)验证。",
        "",
        "原生 systemd 安装从 root 持有且权限为 `0600` 的 `EnvironmentFile` 读取已登记的设置。"
        "账号、会话、OCR 与上传按数据库角色绑定。浏览器通过 HTTPS 访问同源工作台。"
        "详见[安装说明](../../deploy/workbench_host/README.md)。",
        "",
        "普通操作员字段列在 `deploy/env.template` 中，由 Compose 传给后端。Compose 管理字段取自固定值、共享"
        "配置或 Secret 挂载。运行时专用字段不在容器部署中暴露。部署预检核对当前 release 的 `deploy/.env` "
        "是否缺少必填键或含有未知键，并检查管理值的来源、服务加固、端口和 Secret 挂载权限。",
        "",
    ]
    lines.extend(_deployment_contract_reference_lines())
    for group_name, field_names in runtime_config_group_fields().items():
        lines.extend(
            (
                f"## {group_name}",
                "",
                "| 环境变量 | 类型 | 默认值 | 合法值与格式 | 单位 | 职责 | 来源 | 容器部署 |",
                "|---|---|---|---|---|---|---|---|",
            )
        )
        for field_name in field_names:
            field = Settings.model_fields[field_name]
            lines.append(
                _field_row(
                    field_name,
                    field,
                    value_sources=value_sources_by_field[field_name],
                )
            )
        lines.append("")
    lines.extend(
        (
            "## 跨边界投影与激活闭包",
            "",
            "每个投影字段在所属命名空间内有一个激活角色。只有 `trigger` 能启用集成，`dependent` 只在启用时"
            "允许填写实现目标。`baseline` 提供非空的安全默认值，`inert` 保存凭证文件引用，两者均不会启用集成。"
            "Settings 按表中的策略规范化取值、校验实现引用并约束本地路径。",
            "",
            "| 环境变量 | 投影命名空间 | 目标字段 | 来源 | activation 角色 | 启用时必填 | "
            "值规范化 | 引用类型 | 路径策略 |",
            "|---|---|---|---|---|---|---|---|---|",
        )
    )
    projection_namespaces: set[ConfigProjectionNamespace] = set()
    for field_name in Settings.model_fields:
        projection = config_projection_binding(field_name)
        if projection is None:
            continue
        activation = config_activation_binding(field_name)
        if activation is None:
            raise RuntimeError(f"配置参考发现未进入 activation 闭包的投影字段: {field_name}")
        value_policy = config_value_policy(field_name)
        projection_namespaces.add(projection.namespace)
        lines.append(
            f"| `{config_environment_name(field_name)}` | `{projection.namespace.value}` | "
            f"`{projection.field_ref}` | `{projection.source_kind.value}` | `{activation.role.value}` | "
            f"{'是' if activation.required else '否'} | `{value_policy.normalizer.value}` | "
            f"`{value_policy.reference_kind.value}` | `{value_policy.path_policy.value}` |"
        )
    missing_namespaces = set(ConfigProjectionNamespace) - projection_namespaces
    if missing_namespaces:
        missing_refs = sorted(namespace.value for namespace in missing_namespaces)
        raise RuntimeError(f"配置参考缺少投影命名空间: {missing_refs}")
    lines.append("")
    lines.extend(
        (
            "## 容器部署暴露例外",
            "",
            "下表列出 Compose 固定设置、共享配置和 Secret 挂载所用的字段，以及容器部署不开放的运行时专用字段。",
            "",
            "| 环境变量 | 暴露方式 | 原因 |",
            "|---|---|---|",
        )
    )
    for environment_name, rule in runtime_deployment_environment_rules().items():
        if rule.exposure is ConfigDeploymentExposure.OPERATOR_ENV:
            continue
        lines.append(
            f"| `{environment_name}` | {_deployment_exposure_label(rule.exposure)} | " f"{_escape_cell(rule.reason)} |"
        )
    lines.append("")
    lines.extend(
        (
            "## 来源与优先级",
            "",
            "Settings 按配置类别选择输入来源。网关认证、模型提供方凭证和备份密钥另由相应组件校验。",
            "",
            "| 配置类别 | 当前字段允许来源 | 缺失与冲突处理 |",
            "|---|---|---|",
            *_input_kind_source_rows(value_sources_by_field),
            "",
            "JSON、`.env` 直读、本地 runtime override 和任何未登记别名均不是应用配置来源。Compose 可以读取"
            "部署 `.env`，但只把规范环境变量与 Secret 文件挂载传给进程。",
            "",
            "## Settings 可执行组合不变量",
            "",
            "Settings 启动时按下表检查字段组合。材料、模型提供方、适配器、就绪状态与 Scope 子集的跨组件校验"
            "见[治理控制与验证矩阵](control_verification_matrix.md)。",
            "",
            "| 规则引用 | 规则域 | 参与字段 | 约束 |",
            "|---|---|---|---|",
        )
    )
    for spec in runtime_config_invariant_specs():
        fields = "、".join(f"`{config_environment_name(field_name)}`" for field_name in spec.field_names)
        lines.append(
            f"| `{spec.invariant_ref}` | {_escape_cell(spec.title)} | {fields} | " f"{_escape_cell(spec.description)} |"
        )
    lines.extend(
        (
            "",
            "## 残余风险",
            "",
            "- Caddy 终止工作台 HTTPS。到应用的 HTTP 仅存在于隔离的容器网络内。",
            "- 正式部署显式登记每个允许访问的客户端 IPv4 `/32`，并在宿主核实 ACL、证书和服务状态。",
            "- PostgreSQL 按实例隔离，当前单机部署尚未提供数据库自动故障转移。",
            "",
            "## 关联运维材料",
            "",
            "- 边缘 TLS、ACL、systemd 与 PKI 的独立机器策略：",
            "  [`runtime-policy.json`](../../deploy/runtime-policy.json)；操作说明：",
            "  [`edge_security/README.md`](../../deploy/edge_security/README.md)。",
            "- 容器实际映射、Secret 挂载与启动验收：[`deploy/OPERATIONS.md`](../../deploy/OPERATIONS.md)。",
            "- 当前 Schema、应用数据库 generation、备份与失败恢复边界：",
            "  [`storage_generation_operations.md`](storage_generation_operations.md)。",
            "- readiness 原因码与公开错误：[`readiness_and_errors.md`](readiness_and_errors.md)。",
            "- 边缘安全环境证据、外部依赖与单机数据库风险：[`residual_risks.md`](residual_risks.md)。",
            "",
        )
    )
    return _format_generated_tables("\n".join(lines))


def _deployment_contract_reference_lines() -> list[str]:
    """从部署输入、Secret 和 TLS 绑定生成 Profile 控制面参考。

    返回:
        list[str]: 可插入配置参考生成区的 Markdown 行序列。
    """

    role_specs = deployment_input_specs_by_role()
    lines = [
        "## 部署 Profile 控制面",
        "",
        f"`{DEPLOYMENT_PROFILE_SCHEMA}` 保存操作者提供的部署配置。`profile` 字段会写入 resolved env，"
        "`profile_only` 字段只供 plan 派生路径或文件绑定。应用配置见后面的 Settings 字段表。必填字段须显式"
        "提供，可选字段只在覆盖默认值时填写。Profile 中出现未知键、重复键或 Plan 派生键时，导入失败。",
        "",
        "| 环境变量 | Profile 作用域 | 必填 | 值类型 |",
        "|---|---|---|---|",
    ]
    for spec in DEPLOYMENT_INPUT_SPECS:
        if spec.exposure == "derived":
            continue
        lines.append(
            f"| `{spec.name}` | `{spec.exposure}` | " f"{'是' if spec.required else '否'} | `{spec.value_kind}` |"
        )
    lines.extend(
        (
            "",
            f"Profile 必须显式填写 `{role_specs['knowledge_installation'].name}`，引用受管知识库安装记录。"
            "导入时登记路径，计划阶段核验安装身份和读取能力。该输入不注入应用环境，"
            "已登记计划从自身 release 核验冻结绑定，恢复不从当前安装重建。",
            "",
            "## Plan 派生配置",
            "",
            "这些键禁止出现在 Profile。plan 从源码、发布身份、活动状态、拓扑、目录契约和构建配方唯一派生，"
            "并在 candidate、promote 与 rollback 前复核摘要。`deploy/env.template` 只声明对应空键，"
            "Compose 不提供默认值；直接使用模板会失败关闭。",
            "",
            "| 环境变量 | 派生语义 | 进入 backend 环境 |",
            "|---|---|---|",
        )
    )
    for spec in DEPLOYMENT_INPUT_SPECS:
        if spec.exposure != "derived":
            continue
        lines.append(
            f"| `{spec.name}` | `{spec.derived_value_kind}` | "
            f"{'是' if spec.backend_environment_name is not None else '否'} |"
        )
    lines.extend(
        (
            "",
            "## Secret 文件绑定",
            "",
            "下表是宿主路径键、Settings 字段、容器 `_FILE` 键、Compose Secret 与规范文件名的唯一"
            f"投影。Profile 通过 `{role_specs['secret_root'].name}` 指定共享凭据根；数据库角色与备份治理密钥"
            f"位于 `{role_specs['instance_root'].name}` 下的实例控制目录。plan 按 `DeploymentSecretBinding` "
            "声明的归属和规范文件名派生具体宿主路径。",
            "",
            "| 内容角色 | Settings 字段 | 宿主环境键 | 容器环境键 | Compose source/target |"
            " 规范文件名 | 可为空 |",
            "|---|---|---|---|---|---|---|",
        )
    )
    for binding in DEPLOYMENT_SECRET_BINDINGS:
        lines.append(
            f"| `{binding.content_kind}` | `{binding.settings_field_name}` | "
            f"`{binding.host_environment_name}` | `{binding.runtime_environment_name}` | "
            f"`{binding.compose_source_name}` / `{binding.target_name}` | "
            f"`{binding.canonical_file_name}` | {'是' if binding.allow_empty else '否'} | "
        )
    lines.extend(
        (
            "",
            "## TLS 文件绑定",
            "",
            f"Profile 只维护 `{role_specs['edge_tls_root'].name}`；证书、私钥的规范文件名、容器目标和权限均由 "
            "`DeploymentTlsBinding` 派生。宿主监听地址与端口只供部署控制面使用，不进入服务环境。",
            "",
            "| 角色 | 宿主环境键 | 容器目标 | 规范文件名 | 宿主 owner | 宿主 mode |",
            "|---|---|---|---|---|---|",
        )
    )
    for tls_binding in DEPLOYMENT_TLS_BINDINGS:
        lines.append(
            f"| `{tls_binding.role}` | `{tls_binding.host_environment_name}` | "
            f"`{tls_binding.container_path}` | `{tls_binding.canonical_file_name}` | "
            f"`{tls_binding.host_owner_uid}:{tls_binding.host_owner_gid}` | "
            f"`{tls_binding.host_mode:04o}` |"
        )
    public_identity = DEPLOYMENT_EDGE_PUBLIC_IDENTITY_BINDING
    lines.extend(
        (
            "",
            "外部调用方使用的 IPv4 由独立公共身份文档登记；它既不是宿主本地监听地址，也不挂载到 "
            "backend 或 gateway。plan 只冻结规范内容摘要，证书检查与 TLS 探针读取实际值。",
            "",
            "| Schema | 规范文件名 | 宿主 owner | 宿主 mode | 最大字节数 |",
            "|---|---|---|---|---|",
            f"| `{EDGE_PUBLIC_IDENTITY_SCHEMA}` | `{public_identity.canonical_file_name}` | "
            f"`{public_identity.owner_uid}:{public_identity.owner_gid}` | "
            f"`{public_identity.mode:04o}` | `{public_identity.max_bytes}` |",
            "",
        )
    )
    return lines


def _host_secret_permission_summary() -> str:
    """从 Compose 宿主 Secret 合同生成 Linux 文件与父目录权限说明。

    返回:
        str: 包含统一 owner、group、文件 mode、父目录 mode 和祖先目录约束的当前部署说明。

    异常:
        RuntimeError: Compose 未登记宿主 Secret，或各 Secret 的文件与父目录权限合同不一致时抛出。
    """

    requirements = host_secret_file_requirements()
    signatures = {
        (
            requirement.owner_uid,
            requirement.owner_gid,
            requirement.mode,
            requirement.parent_owner_uid,
            requirement.parent_owner_gid,
            requirement.parent_mode,
        )
        for requirement in requirements
    }
    if not requirements or len(signatures) != 1:
        raise RuntimeError("宿主 Secret 权限说明要求全部 Compose Secret 使用同一文件和父目录合同")
    owner_uid, owner_gid, mode, parent_owner_uid, parent_owner_gid, parent_mode = next(iter(signatures))
    return (
        "Linux 容器部署的全部宿主 Secret 文件使用同一权限合同：文件为 "
        f"`{owner_uid}:{owner_gid}/{mode:04o}`，直接父目录为 "
        f"`{parent_owner_uid}:{parent_owner_gid}/{parent_mode:04o}`；全部祖先必须无链接、不可由 group/other "
        "写入，并可由固定运行身份按实际 owner/group/other execute 位安全遍历。该父目录只开放 group "
        "execute，不开放目录枚举；root wrapper 降权后的存储进程因此读取原密钥文件，不复制 Secret。"
    )


def _format_generated_tables(text: str) -> str:
    """将生成文档中的 Markdown 表格统一为稳定视觉对齐格式。

    参数:
        text（str）表示已完成内容渲染、但表格仍使用紧凑分隔行的 Markdown。

    返回:
        str: 表头、分隔行与数据行按最大单元格宽度对齐后的 Markdown；
        非表格文本与末尾换行保持不变。
    """

    trailing_newline = text.endswith("\n")
    cell_width = cache(_generated_cell_display_width)
    lines = text.splitlines()
    output: list[str] = []
    index = 0
    while index < len(lines):
        if index + 1 >= len(lines):
            output.append(lines[index])
            break
        header = _split_generated_table_row(lines[index])
        separator = _split_generated_table_row(lines[index + 1])
        if not _is_generated_separator(separator) or len(header) != len(separator):
            output.append(lines[index])
            index += 1
            continue
        rows = [header]
        cursor = index + 2
        while cursor < len(lines) and lines[cursor].strip() and "|" in lines[cursor]:
            row = _split_generated_table_row(lines[cursor])
            if len(row) != len(header):
                break
            rows.append(row)
            cursor += 1
        widths = [max(map(cell_width, column)) for column in zip(*rows, strict=True)]
        table_lines = [
            "| "
            + " | ".join(cell + " " * (width - cell_width(cell)) for cell, width in zip(row, widths, strict=True))
            + " |"
            for row in rows
        ]
        table_lines.insert(1, "|" + "|".join("-" * (width + 2) for width in widths) + "|")
        output.extend(table_lines)
        index = cursor
    rendered = "\n".join(output)
    return rendered + ("\n" if trailing_newline else "")


def _split_generated_table_row(line: str) -> list[str]:
    """按本生成器的表格语法切分一行，并保留已转义的竖线。

    参数:
        line（str）表示可能带有首尾竖线的 Markdown 表格行。

    返回:
        list[str]: 去除单元格外层空白后的按列内容；``\\|`` 不作为分隔符。
    """

    value = line.strip().removeprefix("|").removesuffix("|")
    return [cell.strip() for cell in re.split(r"(?<!\\)\|", value)]


def _is_generated_separator(cells: list[str]) -> bool:
    """判断切分结果是否为合法 Markdown 表头分隔行。

    参数:
        cells（list[str]）表示待判定的分隔行单元格集合。

    返回:
        bool: 至少两列且每列都是三个以上连字号时为 ``True``。
    """

    return len(cells) > 1 and all(re.fullmatch(r":?-{3,}:?", cell) for cell in cells)


def _generated_cell_display_width(value: str) -> int:
    """按等宽编辑器显示列数计算生成表格单元格宽度。

    参数:
        value（str）表示不含 Markdown 边界空格的单元格源码。

    返回:
        int: 宽字符和全角字符计为两列、组合标记与格式控制字符计为零列后的宽度。
    """

    if value.isascii():
        return len(value)
    width = 0
    for character in value:
        category = unicodedata.category(character)
        if category in {"Mn", "Mc", "Me", "Cf"}:
            continue
        width += 2 if unicodedata.east_asian_width(character) in {"W", "F"} else 1
    return width


def _field_row(
    field_name: str,
    field: FieldInfo,
    *,
    value_sources: tuple[ConfigValueSource, ...],
) -> str:
    """把一个 Pydantic 字段转换为 Markdown 表格行。

    参数:
        field_name（str）表示 Settings 模型中的字段名，据此派生规范环境变量名。
        field（FieldInfo）表示字段的类型、默认值、约束与说明元数据。
        value_sources（tuple[ConfigValueSource, ...]）表示一次性派生映射中该字段的有序来源。

    返回:
        str: 包含类型、默认值、合法值、单位、职责、来源与部署边界且已转义 Markdown 的单行表格文本。
    """

    env_name = config_environment_name(field_name)
    value_type = _format_annotation(field.annotation)
    input_kind = config_input_kind(field_name)
    default = _format_default(field.default, input_kind=input_kind)
    constraints = _format_constraints(field_name, field)
    unit = _format_unit(field_name, field)
    description = _escape_cell(field.description or "由 Settings 类型声明")
    source = _input_source_label(input_kind, value_sources)
    deployment = _deployment_exposure_label(config_deployment_rule(field_name).exposure)
    return (
        f"| `{env_name}` | `{_escape_cell(value_type)}` | {_escape_cell(default)} | "
        f"{_escape_cell(constraints)} | {_escape_cell(unit)} | {description} | {source} | {deployment} |"
    )


def _deployment_exposure_label(exposure: ConfigDeploymentExposure) -> str:
    """把字段级部署暴露枚举转换为稳定中文表格标签。

    参数:
        exposure（ConfigDeploymentExposure）表示配置 Schema 声明的容器部署暴露方式。

    返回:
        str: ``env.template + Compose``、``Compose 受管注入`` 或 ``容器不暴露`` 三种稳定标签。
    """

    labels = {
        ConfigDeploymentExposure.OPERATOR_ENV: "`env.template` + Compose",
        ConfigDeploymentExposure.COMPOSE_MANAGED: "Compose 受管注入",
        ConfigDeploymentExposure.RUNTIME_ONLY: "容器不暴露",
    }
    return labels[exposure]


def _format_annotation(annotation: Any) -> str:
    """生成适合表格显示的紧凑类型文本。

    参数:
        annotation（Any）表示 Pydantic 字段保存的 Python 类型注解对象。

    返回:
        str: 去除 ``typing.`` 和类对象外层表示后的稳定类型文本。
    """

    text = str(annotation).replace("typing.", "")
    return text.replace("<class '", "").replace("'>", "")


def _input_source_label(input_kind: ConfigInputKind, value_sources: tuple[ConfigValueSource, ...]) -> str:
    """把字段输入语义转换为配置表来源说明。

    参数:
        input_kind（ConfigInputKind）表示字段 Schema 显式声明的输入安全语义。
        value_sources（tuple[ConfigValueSource, ...]）表示统一配置入口派生的环境、Secret 文件和默认值来源。

    返回:
        str: 不依赖字段名猜测的环境、Secret 或私密文件路径来源说明。
    """

    rendered_sources = _value_sources_label(value_sources)
    if input_kind is ConfigInputKind.SECRET_VALUE:
        return f"Secret（{rendered_sources}，冲突失败）"
    if input_kind is ConfigInputKind.SECRET_FILE_REFERENCE:
        return f"私密文件路径（{rendered_sources}）"
    return rendered_sources


def _value_sources_label(value_sources: tuple[ConfigValueSource, ...]) -> str:
    """把来源类别元组转换为不包含字段名或路径的稳定中文说明。

    参数:
        value_sources（tuple[ConfigValueSource, ...]）表示字段真源派生的有序来源类别。

    返回:
        str: 使用 ``环境``、``_FILE`` 和 ``默认`` 标签按原顺序连接的说明。

    异常:
        KeyError: 调用方传入类型合同之外的来源时抛出，禁止生成器静默展示未知来源。
    """

    source_labels = {
        "environment": "环境",
        "secret_file": "`_FILE`",
        "default": "默认",
    }
    return " / ".join(source_labels[source] for source in value_sources)


def _input_kind_source_rows(
    value_sources_by_field: Mapping[str, tuple[ConfigValueSource, ...]],
) -> tuple[str, ...]:
    """从所有 Settings 字段派生输入类别来源摘要行。

    参数:
        value_sources_by_field（Mapping[str, tuple[ConfigValueSource, ...]]）表示一次性派生的字段来源全集。

    返回:
        tuple[str, ...]: 只为当前实际使用的 ``ConfigInputKind`` 生成表格行；来源顺序继承字段级
        :func:`config_value_sources`，不维护字段名或环境变量清单。

    异常:
        RuntimeError: 当前 Settings 没有任何输入字段，或某个已使用类别无法生成来源时抛出。
    """

    source_fields = set(value_sources_by_field)
    settings_fields = set(Settings.model_fields)
    if source_fields != settings_fields:
        missing = settings_fields - source_fields
        unknown = source_fields - settings_fields
        raise RuntimeError(f"配置参考来源映射与 Settings 不一致: missing={len(missing)}, unknown={len(unknown)}")
    kind_labels = {
        ConfigInputKind.VALUE: "普通值",
        ConfigInputKind.SECRET_VALUE: "Secret 值",
        ConfigInputKind.SECRET_FILE_REFERENCE: "私密文件路径",
    }
    handling_labels = {
        ConfigInputKind.VALUE: "字段未提供且声明默认值时使用默认；必填值缺失则启动失败",
        ConfigInputKind.SECRET_VALUE: "直接环境值与已登记 `_FILE` 同时出现失败；必填 Secret 缺失则启动失败",
        ConfigInputKind.SECRET_FILE_REFERENCE: "环境值只承载路径；字段未提供且声明默认值时使用默认路径",
    }
    rows: list[str] = []
    for input_kind in ConfigInputKind:
        sources: list[ConfigValueSource] = []
        for field_name in Settings.model_fields:
            if config_input_kind(field_name) is not input_kind:
                continue
            try:
                field_sources = value_sources_by_field[field_name]
            except KeyError as exc:
                raise RuntimeError(f"配置参考来源映射遗漏字段: {field_name}") from exc
            for source in field_sources:
                if source not in sources:
                    sources.append(source)
        if not sources:
            continue
        rows.append(
            f"| {kind_labels[input_kind]} | {_value_sources_label(tuple(sources))} | "
            f"{handling_labels[input_kind]} |"
        )
    if not rows:
        raise RuntimeError("配置参考没有可展示的 Settings 输入来源")
    return tuple(rows)


def _format_default(default: Any, *, input_kind: ConfigInputKind) -> str:
    """按字段输入语义显示安全默认值。

    参数:
        default（Any）表示 Pydantic 声明的默认值或 ``PydanticUndefined``。
        input_kind（ConfigInputKind）表示普通值、Secret 本身或私密文件引用。

    返回:
        str: 可安全放入配置表的默认值文本；Secret 不包含原值。
    """

    if input_kind is ConfigInputKind.SECRET_VALUE:
        return "必填 Secret"
    if default is PydanticUndefined:
        return "必填"
    if isinstance(default, tuple):
        return "`" + (", ".join(str(item) for item in default) or "空集合") + "`"
    if isinstance(default, str):
        return "`" + (default or "空") + "`"
    return f"`{default}`"


def _format_constraints(field_name: str, field: FieldInfo) -> str:
    """合并类型、Pydantic 连续边界与字段 Schema 声明的合法值合同。

    参数:
        field_name（str）表示 Settings 字段名，只用于读取同字段文档元数据和失败定位。
        field（FieldInfo）表示待读取数值和长度约束的 Pydantic 字段元数据。

    返回:
        str: 按自动派生、连续边界和显式补充合同顺序连接的完整合法值说明。

    异常:
        RuntimeError: 字段既没有可自动派生的合法值，也没有显式补充合同时抛出，禁止生成占位文案。
    """

    constraints: list[str] = []
    annotation = field.annotation
    if get_origin(annotation) is Literal:
        literal_values = "、".join(_format_literal_value(value) for value in get_args(annotation))
        constraints.append(f"仅允许 {literal_values}")
    elif annotation is bool:
        constraints.append("布尔输入：true/false、1/0、yes/no、on/off、y/n、t/f（不区分大小写）")
    for metadata in field.metadata:
        constraint_attributes = (
            ("gt", ">"),
            ("ge", "≥"),
            ("lt", "<"),
            ("le", "≤"),
            ("min_length", "最短"),
            ("max_length", "最长"),
        )
        for name, operator in constraint_attributes:
            value = getattr(metadata, name, None)
            if value is not None:
                constraints.append(f"{operator} {value}")
    documentation = config_value_documentation(field_name)
    if documentation.value_contract:
        constraints.append(documentation.value_contract)
    if not constraints:
        raise RuntimeError(f"配置字段缺少可执行的合法值合同: {field_name}")
    return "；".join(constraints)


def _format_literal_value(value: object) -> str:
    """把 Literal 成员渲染为不会与自然语言混淆的紧凑文本。

    参数:
        value（object）表示类型注解中的一个 Literal 成员。

    返回:
        str: 字符串使用反引号包围，其他标量使用稳定文本表示。

    异常:
        RuntimeError: ``value`` 不是配置 Literal 允许的字符串、数值、布尔值或 ``None``。
    """

    if isinstance(value, str):
        return f"`{value}`"
    if value is None or isinstance(value, bool | int | float):
        return repr(value)
    raise RuntimeError("配置 Literal 只允许字符串、数值、布尔值或 None")


def _format_unit(field_name: str, field: FieldInfo) -> str:
    """从字段 Schema 读取计量单位，并对所有数值配置执行全集门禁。

    参数:
        field_name（str）表示 Settings 字段名，用于读取同字段元数据和失败定位。
        field（FieldInfo）表示当前 Pydantic 字段及其数值类型。

    返回:
        str: 数值字段的明确业务单位；非数值字段返回长破折号。

    异常:
        RuntimeError: int/float 字段没有声明单位，或非数值字段声明了误导性单位时抛出。
    """

    documentation = config_value_documentation(field_name)
    is_numeric = field.annotation in {int, float}
    if is_numeric and not documentation.value_unit:
        raise RuntimeError(f"数值配置字段缺少计量单位: {field_name}")
    if not is_numeric and documentation.value_unit:
        raise RuntimeError(f"非数值配置字段不得声明计量单位: {field_name}")
    return documentation.value_unit or "—"


def _escape_cell(value: str) -> str:
    """转义 Markdown 表格分隔符并压平换行。

    参数:
        value（str）表示尚未进入 Markdown 表格单元格的文本。

    返回:
        str: 已转义竖线并将换行替换为空格的单元格文本。
    """

    return value.replace("|", "\\|").replace("\n", " ")


def _target_relative_path() -> Path:
    """从当前仓库根与目标一次派生安全写入所需的相对路径。

    返回:
        Path: `_TARGET` 相对 `_ROOT` 的词法路径，后续仍由仓库输出边界逐级验证。

    异常:
        ValueError: 目标不位于当前仓库根内时抛出。
    """

    try:
        return _TARGET.relative_to(_ROOT)
    except ValueError as exc:
        raise ValueError("运行配置参考目标必须位于仓库根内") from exc


def main(argv: Sequence[str] | None = None) -> int:
    """执行运行配置参考的写入或漂移检查。

    参数:
        argv（Sequence[str] | None）表示可注入的命令行参数；为 ``None`` 时读取当前进程参数。

    返回:
        int: 写入成功或无漂移时为 0，目标缺失或内容漂移时为 1。

    副作用:
        ``--write`` 模式原子重写运行配置参考；两种模式都会向标准输出写入结果与失败明细。
    """

    parser = argparse.ArgumentParser(description="生成或检查运行配置参考")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true", help="写入配置参考")
    mode.add_argument("--check", action="store_true", help="检查配置参考漂移")
    arguments = parser.parse_args(argv)
    current: str | None = None
    try:
        target_relative_path = _target_relative_path()
        rendered = render_configuration_reference()
        if arguments.write:
            write_repository_text_file(
                _ROOT,
                target_relative_path,
                rendered,
            )
        else:
            current = read_repository_text_file(
                _ROOT,
                target_relative_path,
            )
    except (OSError, ValueError) as exc:
        print_fail("运行配置参考输入或输出")
        print_detail(str(exc))
        return 1
    if arguments.write:
        print_pass("运行配置参考已同步")
        return 0
    if current != rendered:
        print_fail("运行配置参考漂移")
        print_detail(target_relative_path.as_posix())
        return 1
    print_pass("运行配置参考无漂移")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
