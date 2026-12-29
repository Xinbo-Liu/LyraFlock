"""为 ``sync_identity`` 渲染工具链元数据，并以只读 CLI 导出清单中的工具链 JSON。

本模块自身不写仓库文件；标准元数据与版本管理器入口由发布身份同步器统一原子更新。
"""

from __future__ import annotations

import argparse
import json
import re
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Final

from agent_contracts.deployment.repository_path import (
    is_canonical_deployment_repository_path,
)
from agent_contracts.deployment.runtime_layout import CONTAINER_APPLICATION_ROOT

if TYPE_CHECKING:
    from agent_contracts.deployment.container import (
        DeploymentImageSpec,
    )
    from scripts.common.release_identity import ReleaseIdentity
    from scripts.release.supply_chain import DockerfileInstruction

_TOML_ASSIGNMENT_PATTERN: Final[re.Pattern[str]] = re.compile(
    r'(?P<prefix>[A-Za-z0-9_-]+\s*=\s*)"[^"]*"(?P<suffix>\s*(?:#.*)?)'
)
_TOOLCHAIN_VERSION_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
)
_UV_BUILD_REQUIREMENT_PATTERN: Final[re.Pattern[str]] = re.compile(rf"uv_build=={_TOOLCHAIN_VERSION_PATTERN.pattern}")
_BUILD_SYSTEM_REQUIRES_PATTERN: Final[re.Pattern[str]] = re.compile(
    r'(?P<prefix>\s*requires\s*=\s*\[\s*")(?P<requirement>[^"]+)(?P<suffix>"\s*\]\s*(?:#.*)?)'
)
_RUNTIME_STAGER_MODULE: Final[str] = "scripts.operations.runtime.backend_runtime_source"
_RUNTIME_SOURCE_VERIFIER_MODULE: Final[str] = "app.filesystem.runtime_source_verifier"
type _CopySignature = tuple[
    tuple[str, ...],
    str,
    str | None,
    tuple[tuple[str, str | None], ...],
]


@dataclass(frozen=True)
class _RuntimeStagedProjection:
    """一个角色从 terminal stager 投影到 final stage 的临时文件边界。"""

    source_stage: str
    output_root: PurePosixPath
    manifest_destination: str


def _project_build_layout(text: str) -> tuple[str, str]:
    """从 ``pyproject.toml`` 读取正式源码根与构建元数据 README。"""

    try:
        parsed = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError("pyproject.toml 不是合法 TOML") from exc
    tool = parsed.get("tool")
    uv = tool.get("uv") if isinstance(tool, dict) else None
    backend = uv.get("build-backend") if isinstance(uv, dict) else None
    module_root = backend.get("module-root") if isinstance(backend, dict) else None
    project = parsed.get("project")
    readme = project.get("readme") if isinstance(project, dict) else None
    if not is_canonical_deployment_repository_path(module_root) or not is_canonical_deployment_repository_path(readme):
        raise ValueError("pyproject.toml 缺少规范源码根或 README 构建元数据路径")
    return module_root, readme


def render_project_metadata(text: str, identity: ReleaseIdentity) -> str:
    """只更新 ``pyproject.toml`` 的 ``project.version``。

    参数:
        text（str）表示当前完整 TOML 文本。
        identity（ReleaseIdentity）表示当前发布身份真源。

    返回:
        str: 保持其他行不变且项目版本已同步的 TOML 文本。

    异常:
        ValueError: ``[project]`` 版本字段缺失、重复或更新后语义不合法。
    """

    lines = text.splitlines(keepends=True)
    section = ""
    matches: list[int] = []
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped
            continue
        if section == "[project]" and re.fullmatch(r'version\s*=\s*"[^"]*"', stripped):
            matches.append(index)
    if len(matches) != 1:
        raise ValueError("pyproject.toml 必须且只能声明一个 project.version")
    index = matches[0]
    newline = "\r\n" if lines[index].endswith("\r\n") else "\n"
    lines[index] = f'version = "{identity.release_version}"{newline}'
    rendered = "".join(lines)
    parsed = tomllib.loads(rendered)
    project = parsed.get("project")
    if not isinstance(project, dict) or project.get("version") != identity.release_version:
        raise ValueError("同步后的 pyproject.toml 项目版本无效")
    return rendered


def _replace_toml_string_assignment(
    text: str,
    *,
    section_name: str,
    key: str,
    value: str,
) -> str:
    """精确替换一个 TOML 节内的字符串字段并保留其余文本。

    参数:
        text（str）表示待修改的完整 TOML 文本。
        section_name（str）表示包含方括号的目标节名。
        key（str）表示目标字段名。
        value（str）表示不含引号的新字段值。

    返回:
        str: 仅目标字段值发生变化的 TOML 文本。

    异常:
        ValueError: 目标字段缺失、重复或不是简单字符串赋值。
    """

    lines = text.splitlines(keepends=True)
    section = ""
    matches: list[tuple[int, re.Match[str]]] = []
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped
            continue
        if section != section_name:
            continue
        assignment = _TOML_ASSIGNMENT_PATTERN.fullmatch(line.rstrip("\r\n"))
        if assignment is not None and assignment.group("prefix").split("=", 1)[0].strip() == key:
            matches.append((index, assignment))
    if len(matches) != 1:
        raise ValueError(f"{section_name} 必须且只能声明一个字符串字段 {key}")
    index, assignment = matches[0]
    newline = "\r\n" if lines[index].endswith("\r\n") else "\n"
    lines[index] = f'{assignment.group("prefix")}"{value}"{assignment.group("suffix")}{newline}'
    return "".join(lines)


def _replace_uv_build_requirement(text: str, *, version: str) -> str:
    """把唯一 ``uv_build`` 构建依赖同步到发布身份中的 uv 版本。"""

    lines = text.splitlines(keepends=True)
    section = ""
    matches: list[tuple[int, re.Match[str]]] = []
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped
            continue
        if section != "[build-system]":
            continue
        match = _BUILD_SYSTEM_REQUIRES_PATTERN.fullmatch(line.rstrip("\r\n"))
        if match is not None:
            matches.append((index, match))
    if len(matches) != 1 or _UV_BUILD_REQUIREMENT_PATTERN.fullmatch(matches[0][1].group("requirement")) is None:
        raise ValueError("[build-system] 必须且只能声明一个精确 uv_build 三段版本依赖")
    index, match = matches[0]
    newline = "\r\n" if lines[index].endswith("\r\n") else "\n"
    lines[index] = f'{match.group("prefix")}uv_build=={version}{match.group("suffix")}{newline}'
    return "".join(lines)


def render_project_toolchains(text: str, identity: ReleaseIdentity) -> str:
    """同步 uv build backend、精确 Python 要求、ruff 目标和 mypy 目标。

    参数:
        text（str）表示当前 ``pyproject.toml`` 完整文本。
        identity（ReleaseIdentity）表示发布与工具链统一真源。

    返回:
        str: 项目版本、uv build backend 及三个 Python 工具链字段均已同步的 TOML 文本。

    异常:
        ValueError: Python 版本非法，或目标字段结构漂移。
    """

    from agent_contracts.deployment.python_runtime import parse_python_runtime_version

    python_version = parse_python_runtime_version(identity.toolchain_versions.python)
    requires_python = f"=={python_version.value}"

    rendered = render_project_metadata(text, identity)
    rendered = _replace_uv_build_requirement(
        rendered,
        version=identity.toolchain_versions.uv,
    )
    for section_name, key, value in (
        ("[project]", "requires-python", requires_python),
        ("[tool.ruff]", "target-version", python_version.ruff_target),
        ("[tool.mypy]", "python_version", python_version.major_minor),
    ):
        rendered = _replace_toml_string_assignment(
            rendered,
            section_name=section_name,
            key=key,
            value=value,
        )

    parsed = tomllib.loads(rendered)
    build_system = parsed.get("build-system")
    project = parsed.get("project")
    ruff = parsed.get("tool", {}).get("ruff")
    mypy = parsed.get("tool", {}).get("mypy")
    if (
        not isinstance(build_system, dict)
        or build_system.get("requires") != [f"uv_build=={identity.toolchain_versions.uv}"]
        or build_system.get("build-backend") != "uv_build"
        or not isinstance(project, dict)
        or project.get("requires-python") != requires_python
        or not isinstance(ruff, dict)
        or ruff.get("target-version") != python_version.ruff_target
        or not isinstance(mypy, dict)
        or mypy.get("python_version") != python_version.major_minor
    ):
        raise ValueError("同步后的 Python 工具链元数据无效")
    return rendered


def render_node_toolchains(text: str, identity: ReleaseIdentity, *, lock_file: bool) -> str:
    """同步工作台前端的 Node/npm 根元数据，保留包身份、版本与完整依赖树。

    参数:
        text（str）表示现有 package 或 lock 的完整 JSON。
        identity（ReleaseIdentity）表示工具链真源。
        lock_file（bool）表示只更新 lock 根包的 engines；普通 package 更新 engines/packageManager。

    返回:
        str: 仅工具链字段更新的 JSON，缺失版本字段仍保持缺失。
    """
    document: object = json.loads(text)
    if not isinstance(document, dict):
        raise ValueError("Node 包元数据根节点必须是 object")
    versions = identity.toolchain_versions
    engines = {"node": versions.node, "npm": versions.npm}
    if lock_file:
        packages = document.get("packages")
        if not isinstance(packages, dict):
            raise ValueError("Node 锁文件缺少 packages object")
        root_package = packages.get("")
        if not isinstance(root_package, dict):
            raise ValueError("Node 锁文件缺少根包元数据")
        root_package["engines"] = engines
    else:
        document["packageManager"] = f"npm@{versions.npm}"
        document["engines"] = engines
    return json.dumps(document, ensure_ascii=False, indent=2) + "\n"


def _validate_external_container_toolchain(
    text: str,
    identity: ReleaseIdentity,
    container_images: Mapping[str, str],
    *,
    image_spec: DeploymentImageSpec,
) -> None:
    """校验一个 Dockerfile 的外部镜像参数投影及工具链版本。

    参数:
        text（str）表示待校验 Dockerfile 的完整文本。
        identity（ReleaseIdentity）表示工具链版本的唯一发布身份。
        container_images（Mapping[str, str]）表示供应链锁定的外部镜像闭集。
        image_spec（DeploymentImageSpec）表示由目标工具链绑定唯一反查的镜像规格。

    异常:
        ValueError: 构建参数、供应链键、摘要锁定镜像或工具链版本任一漂移时抛出。
    """

    from agent_contracts.deployment.supply_chain import locked_container_image_toolchain_version
    from scripts.release.supply_chain import external_docker_image_arguments

    expected_arguments = {binding.build_argument for binding in image_spec.external_base_images}
    if external_docker_image_arguments(text) != expected_arguments:
        raise ValueError(f"{image_spec.dockerfile} 外部镜像参数与 DeploymentImageSpec 不一致")
    for binding in image_spec.external_base_images:
        if binding.supply_chain_key not in container_images:
            raise ValueError("供应链清单缺少 DeploymentImageSpec 引用的镜像")
        if binding.toolchain_version_field is None:
            continue
        locked_version = locked_container_image_toolchain_version(container_images[binding.supply_chain_key])
        expected_version = getattr(
            identity.toolchain_versions,
            binding.toolchain_version_field,
            None,
        )
        if locked_version is None or not isinstance(expected_version, str) or locked_version != expected_version:
            raise ValueError(f"{image_spec.role} 外部镜像与发布工具链版本不一致")


def _unique_container_toolchain_image_spec(toolchain_version_field: str) -> DeploymentImageSpec:
    """按工具链版本字段反查唯一拥有者镜像规格。

    参数:
        toolchain_version_field（str）表示发布身份中的 Python 或 Go 等工具链版本字段。

    返回:
        DeploymentImageSpec: 唯一登记该工具链外部镜像绑定的中央镜像规格。

    异常:
        ValueError: 字段为空，或没有且仅有一个镜像规格拥有该工具链绑定时抛出。
    """

    from agent_contracts.deployment.container import deployment_image_specs_by_role

    if not toolchain_version_field:
        raise ValueError("容器工具链字段不能为空")
    matching_specs = tuple(
        spec
        for spec in deployment_image_specs_by_role().values()
        if any(binding.toolchain_version_field == toolchain_version_field for binding in spec.external_base_images)
    )
    if len(matching_specs) != 1:
        raise ValueError(f"{toolchain_version_field} 容器工具链必须由唯一根角色登记")
    return matching_specs[0]


def _validate_dockerignore_context_closure(
    instructions: Sequence[DockerfileInstruction],
    dockerignore_text: str,
    *,
    repository_root: Path,
) -> None:
    """把 Dockerfile 全部 context COPY 与 sidecar default-deny 例外精确闭合。"""

    from scripts.common.file_identity import is_filesystem_link_or_reparse_point
    from scripts.release.supply_chain import parse_dockerfile_copy_instruction

    if not repository_root.is_absolute():
        raise ValueError("Docker context 仓库根必须是绝对路径")
    sources: list[str] = []
    for instruction in instructions:
        if instruction.keyword != "COPY":
            continue
        copy = parse_dockerfile_copy_instruction(instruction)
        if copy.from_stage is not None:
            continue
        for source in copy.sources:
            if not is_canonical_deployment_repository_path(source):
                raise ValueError("Docker context COPY source 不是规范仓库相对路径")
            sources.append(source)
    if not sources:
        raise ValueError("Dockerfile 缺少受控 context COPY source")

    exceptions: set[str] = set()

    copied_directory = False
    for source in sources:
        path = PurePosixPath(source)
        for parent in reversed(path.parents):
            if parent.parts:
                exceptions.add(f"!{parent.as_posix()}/")
        source_path = repository_root.joinpath(*path.parts)
        current = repository_root
        linked_ancestor = False
        for part in path.parts:
            current /= part
            if is_filesystem_link_or_reparse_point(current):
                linked_ancestor = True
                break
        if linked_ancestor or not source_path.exists():
            raise ValueError("Docker context COPY source 不存在或为链接")
        if source_path.is_dir():
            copied_directory = True
            exceptions.update((f"!{source}/", f"!{source}/**"))
        elif source_path.is_file():
            exceptions.add(f"!{source}")
        else:
            raise ValueError("Docker context COPY source 不是普通文件或目录")
    # 正向例外按路径稳定排序，避免把 Dockerfile 中彼此独立的 COPY 顺序复制成第二份配方。
    expected_rules = ["**", *sorted(exceptions)]
    if copied_directory:
        expected_rules.extend(("**/__pycache__", "**/*.pyc"))
    observed_rules = tuple(
        line.strip() for line in dockerignore_text.splitlines() if line.strip() and not line.lstrip().startswith("#")
    )
    if observed_rules != tuple(expected_rules):
        raise ValueError("Dockerfile sidecar ignore 与 context COPY 最小闭集不一致")


_SYSTEM_PACKAGE_BUILD_RUN = (
    "--mount=type=bind,from=backend-dependencies,source=system,target=/system-input", "--network=none",
    "python", "-I", "-B", "/system-package-installer.py", "--lock", "/system-packages.lock.json",
    "--input-root", "/system-input", "--profile", "alpine", "&&", "rm",
    "/system-package-installer.py", "/system-packages.lock.json",
)


def _validate_stage_graph(
    instructions: Sequence[DockerfileInstruction],
    *,
    image_specs: Sequence[DeploymentImageSpec],
) -> None:
    """由实际 Dockerfile 验证可达 DAG、锁定外部 FROM 与 role sibling 隔离。"""

    from agent_contracts.deployment.container import (
        DEPLOYMENT_BACKEND_DEPENDENCY_CONTEXT,
        DEPLOYMENT_BACKEND_DEPENDENCY_ROOT,
        DEPLOYMENT_SOURCE_DEPENDENCY_CONTEXT,
        is_canonical_container_stage_alias,
    )
    from scripts.release.supply_chain import (
        dockerfile_run_tokens,
        dockerfile_stage_declarations,
        parse_dockerfile_copy_instruction,
    )

    typed = tuple(instructions)
    declarations = dockerfile_stage_declarations(typed)
    if not declarations or any(declaration.alias is None for declaration in declarations):
        raise ValueError("正式 Dockerfile 的每个 stage 都必须声明规范 alias")
    aliases = {str(declaration.alias).casefold(): declaration.index for declaration in declarations}
    if len(aliases) != len(declarations):
        raise ValueError("Dockerfile stage alias 必须大小写不敏感唯一")
    if {DEPLOYMENT_BACKEND_DEPENDENCY_CONTEXT, DEPLOYMENT_SOURCE_DEPENDENCY_CONTEXT} & aliases.keys():
        raise ValueError("Dockerfile stage 不得遮蔽受管依赖 context")
    python_builders = {
        instruction.stage_alias
        for instruction in typed
        if instruction.keyword == "RUN" and _RUNTIME_STAGER_MODULE in dockerfile_run_tokens(instruction)
    }

    external_arguments = {binding.build_argument for spec in image_specs for binding in spec.external_base_images}
    global_instructions = tuple(instruction for instruction in typed if instruction.stage_index is None)
    global_arguments = tuple(
        instruction.tokens[0]
        for instruction in global_instructions
        if instruction.keyword == "ARG" and len(instruction.tokens) == 1
    )
    if (
        len(global_arguments) != len(global_instructions)
        or len(global_arguments) != len(set(global_arguments))
        or set(global_arguments) != external_arguments
    ):
        raise ValueError("Dockerfile 全局 ARG 必须精确对应锁定外部基础镜像")

    dependencies: dict[int, set[int]] = {declaration.index: set() for declaration in declarations}
    declarations_by_index = {declaration.index: declaration for declaration in declarations}
    for declaration in declarations:
        parent_index = aliases.get(declaration.source.casefold())
        if parent_index is not None:
            if parent_index >= declaration.index:
                raise ValueError("Dockerfile stage 只能继承先前声明的内部 stage")
            dependencies[declaration.index].add(parent_index)
            continue
        match = re.fullmatch(r"\$\{(?P<name>[A-Z][A-Z0-9_]*)\}", declaration.source)
        if declaration.source != "scratch" and (match is None or match.group("name") not in external_arguments):
            raise ValueError("Dockerfile 外部 FROM 未绑定供应链镜像 ARG")

    target_indexes: set[int] = set()
    target_parent_indexes: set[int] = set()
    for spec in image_specs:
        target_index = aliases.get(spec.build_target.casefold())
        if target_index is None:
            raise ValueError("Dockerfile 缺少已登记镜像 target")
        target_indexes.add(target_index)
        parent_index = aliases.get(declarations_by_index[target_index].source.casefold())
        if parent_index is not None:
            target_parent_indexes.add(parent_index)
    if len(image_specs) > 1 and len(target_parent_indexes) != 1:
        raise ValueError("同一构建族的角色 target 必须继承唯一无角色 runtime base")
    if target_indexes & target_parent_indexes:
        raise ValueError("角色 target 不得继承另一个角色 target")

    source_tool_references = {binding.docker_reference for spec in image_specs for binding in spec.source_tools}
    from_instructions = {
        instruction.stage_index: instruction
        for instruction in typed
        if instruction.keyword == "FROM" and instruction.stage_index is not None
    }
    for declaration in declarations:
        from_instruction = from_instructions[declaration.index]
        if "'" in from_instruction.arguments or '"' in from_instruction.arguments:
            raise ValueError("Dockerfile FROM 不得依赖 shell 引号语义")
        if declaration.index in target_indexes or aliases.get(declaration.source.casefold()) is not None:
            continue
        body = tuple(
            instruction
            for instruction in typed
            if instruction.stage_index == declaration.index and instruction.keyword != "FROM"
        )
        consumes_source_tool = any(
            instruction.keyword == "RUN"
            and any(reference in dockerfile_run_tokens(instruction) for reference in source_tool_references)
            for instruction in body
        )
        if body and not consumes_source_tool:
            raise ValueError("不执行锁定源码工具的外部 relay stage 必须保持空声明")

    for instruction in typed:
        if instruction.keyword == "ADD":
            raise ValueError("正式 Dockerfile 不得使用 ADD")
        if instruction.keyword == "COPY":
            copy = parse_dockerfile_copy_instruction(instruction)
            if copy.from_stage is None:
                continue
            if copy.from_stage == DEPLOYMENT_BACKEND_DEPENDENCY_CONTEXT:
                if (
                    any(spec.runtime_module_contract is None for spec in image_specs)
                    or len(python_builders) != 1
                    or instruction.stage_alias not in python_builders
                    or _copy_signature(copy, working_directory=CONTAINER_APPLICATION_ROOT)
                    != (
                        ("/",),
                        DEPLOYMENT_BACKEND_DEPENDENCY_ROOT.as_posix(),
                        DEPLOYMENT_BACKEND_DEPENDENCY_CONTEXT,
                        (("from", DEPLOYMENT_BACKEND_DEPENDENCY_CONTEXT),),
                    )
                ):
                    raise ValueError("依赖 named context 只能完整复制到 Python builder 的受管输入根")
                continue
            if (
                not is_canonical_container_stage_alias(copy.from_stage)
                or instruction.stage_index is None
                or copy.from_stage.casefold() not in aliases
                or aliases[copy.from_stage.casefold()] >= instruction.stage_index
            ):
                raise ValueError("Dockerfile COPY --from 必须引用先前声明的内部 stage")
            dependencies[instruction.stage_index].add(aliases[copy.from_stage.casefold()])
        if instruction.keyword != "RUN":
            continue
        run_tokens = dockerfile_run_tokens(instruction)
        mount_tokens = tuple(token for token in run_tokens if token == "--mount" or token.startswith("--mount="))
        if not mount_tokens:
            continue
        consumes_source_tool = any(reference in run_tokens for reference in source_tool_references)
        source_mount = f"--mount=type=bind,from={DEPLOYMENT_SOURCE_DEPENDENCY_CONTEXT},target=/source-input"
        system_package_mount = run_tokens == _SYSTEM_PACKAGE_BUILD_RUN
        if instruction.stage_index in target_indexes | target_parent_indexes or any(
            not token.startswith("--mount=type=cache,")
            and not (consumes_source_tool and token == source_mount)
            and not (system_package_mount and token == _SYSTEM_PACKAGE_BUILD_RUN[0])
            for token in mount_tokens
        ):
            raise ValueError("Dockerfile 只允许构建 cache mount 或锁定源码工具、系统包的只读输入 mount")

    for target_index in target_indexes:
        target_dependencies: set[int] = set()
        pending_dependencies = list(dependencies[target_index])
        while pending_dependencies:
            selected = pending_dependencies.pop()
            if selected in target_dependencies:
                continue
            target_dependencies.add(selected)
            pending_dependencies.extend(dependencies[selected])
        if target_dependencies & (target_indexes - {target_index}):
            raise ValueError("镜像角色 target 不得直接或间接消费另一角色 target")

    reachable: set[int] = set()
    pending = list(target_indexes)
    while pending:
        selected = pending.pop()
        if selected in reachable:
            continue
        reachable.add(selected)
        pending.extend(dependencies[selected])
    if reachable != set(dependencies):
        raise ValueError("Dockerfile 包含登记 target 不可达的多余 stage")


def _validate_system_package_stage(instructions: Sequence[DockerfileInstruction], python_base: str) -> str:
    """要求 Python 外部 relay 之后只有一个完整断网系统升级 stage，供所有角色共同继承。"""
    from scripts.release.supply_chain import dockerfile_run_tokens, dockerfile_stage_declarations

    derived = tuple(stage for stage in dockerfile_stage_declarations(instructions)
                    if stage.source.casefold() == python_base.casefold())
    if len(derived) != 1 or derived[0].alias is None:
        raise ValueError("Python 基础 relay 必须只派生唯一系统包升级 stage")
    alias = derived[0].alias
    _typed, body = _dockerfile_stage_body(instructions, alias)
    if (
        tuple(instruction.keyword for instruction in body) != ("COPY", "COPY", "RUN")
        or body[0].tokens != ("deploy/install_system_packages.py", "/system-package-installer.py")
        or body[1].tokens != ("deploy/system-packages.lock.json", "/system-packages.lock.json")
        or dockerfile_run_tokens(body[2]) != _SYSTEM_PACKAGE_BUILD_RUN
    ):
        raise ValueError("系统升级 stage 必须精确消费原锁、安装器及断网只读输入")
    return alias


def _dockerfile_stage_body(
    instructions: Sequence[DockerfileInstruction],
    alias: str,
) -> tuple[tuple[DockerfileInstruction, ...], tuple[DockerfileInstruction, ...]]:
    """返回经唯一 alias 定位的完整指令流与 stage body。"""

    from scripts.release.supply_chain import dockerfile_stage_declarations

    typed = tuple(instructions)
    indexes = tuple(
        declaration.index
        for declaration in dockerfile_stage_declarations(typed)
        if declaration.alias is not None and declaration.alias.casefold() == alias.casefold()
    )
    if len(indexes) != 1:
        raise ValueError("Dockerfile stage alias 不唯一")
    return typed, tuple(
        instruction for instruction in typed if instruction.stage_index == indexes[0] and instruction.keyword != "FROM"
    )


def _copy_signature(
    copy: object,
    *,
    working_directory: PurePosixPath,
) -> _CopySignature:
    """把 COPY 目标解析到绝对路径，形成不依赖相对路径拼写的语义签名。"""

    from scripts.release.supply_chain import DockerfileCopyInstruction

    if not isinstance(copy, DockerfileCopyInstruction):
        raise TypeError("COPY 语义签名只接受严格解析结果")
    destination = PurePosixPath(copy.destination)
    if not destination.is_absolute():
        destination = working_directory / destination
    return (
        copy.sources,
        destination.as_posix(),
        copy.from_stage,
        copy.options,
    )


def _context_file_chmod(
    destination: PurePosixPath,
    *,
    working_directory: PurePosixPath,
    octal_mode: str,
    symbolic_mode: str,
) -> str:
    """为单文件 context COPY 选择不会污染缺失父目录的 mode 表达。

    锁定 BuildKit frontend 会把八进制 mode 投影给其创建的缺失父目录；symbolic mode 只作用于
    叶文件，父目录保持 ``0755``。工作目录自身已由 ``WORKDIR`` 合同建立，只有更深目标必须使用
    symbolic 形式，因而无需维护基础镜像目录假设或额外路径表。
    """

    resolved = destination if destination.is_absolute() else working_directory / destination
    return octal_mode if resolved.parent == working_directory else symbolic_mode


def _stage_environment_values(
    instructions: Sequence[DockerfileInstruction],
) -> tuple[str, ...]:
    """严格读取每条单赋值 ENV，拒绝多赋值及遗留 ``ENV name value`` 形式。"""

    environment_instructions = tuple(instruction for instruction in instructions if instruction.keyword == "ENV")
    if any(
        len(instruction.tokens) != 1 or "=" not in instruction.tokens[0] for instruction in environment_instructions
    ):
        raise ValueError("Dockerfile ENV 必须逐条声明唯一 name=value")
    return tuple(instruction.tokens[0] for instruction in environment_instructions)


def _python_offline_run_invocations(instruction: DockerfileInstruction) -> tuple[tuple[str, ...], ...]:
    """解析 Python 配方断网 RUN 中由原 shell AND-IF 顺序连接的命令。

    参数:
        instruction（DockerfileInstruction）表示待验证的完整 RUN 指令。
    返回:
        tuple[tuple[str, ...], ...]: 去掉唯一断网选项后的有序命令参数。
    异常:
        ValueError: 未固定断网、空命令或 shell 形式不符合原解析器约束时抛出。
    """
    from scripts.release.supply_chain import dockerfile_run_tokens

    tokens = dockerfile_run_tokens(instruction)
    if not tokens or tokens[0] != "--network=none":
        raise ValueError("Python 配方每个受管 RUN 必须显式 --network=none")
    invocations: list[tuple[str, ...]] = []
    current: list[str] = []
    for token in tokens[1:]:
        if token != "&&":
            current.append(token)
        else:
            if not current:
                raise ValueError("Python 配方 && 两侧必须是完整 argv")
            invocations.append(tuple(current))
            current = []
    if not current:
        raise ValueError("Python 配方 && 两侧必须是完整 argv")
    return (*invocations, tuple(current))


def _require_uv_install_options(
    invocation: tuple[str, ...],
    command: tuple[str, ...],
    *,
    flags: frozenset[str],
    values: Mapping[str, str],
    operands: tuple[str, ...] = (),
) -> None:
    """按职责核对一个 uv 安装命令，拒绝重复或额外参数而不绑定选项排列。

    参数:
        invocation（tuple[str, ...]）表示原 RUN 解析出的一个完整命令。
        command（tuple[str, ...]）表示此安装阶段的固定 uv 子命令。
        flags（frozenset[str]）表示必须且仅出现一次的无值选项。
        values（Mapping[str, str]）表示必须且仅出现一次的选项及精确值。
        operands（tuple[str, ...]）表示按序出现的文件或目录操作数。
    异常:
        ValueError: 命令、安装约束、参数次数或输入位置不一致时抛出。
    """
    reason = "Python builder 必须执行受管离线导出、hash 依赖安装与无 source 覆盖的项目安装"
    if invocation[: len(command)] != command:
        raise ValueError(reason)
    observed: set[str] = set()
    arguments: list[str] = []
    index = len(command)
    while index < len(invocation):
        token = invocation[index]
        if token in flags or token in values:
            if token in observed:
                raise ValueError(reason)
            observed.add(token)
            if token in values:
                index += 1
                if index >= len(invocation) or invocation[index] != values[token]:
                    raise ValueError(reason)
        else:
            arguments.append(token)
        index += 1
    if observed != flags | values.keys() or tuple(arguments) != operands:
        raise ValueError(reason)


def _validate_runtime_module_stager_contract(
    instructions: Sequence[DockerfileInstruction],
    *,
    image_specs: Sequence[DeploymentImageSpec],
) -> dict[str, _RuntimeStagedProjection]:
    """从实际指令闭合角色合同、唯一 stager 输出与 final manifest 路径。"""

    from scripts.release.supply_chain import (
        dockerfile_run_tokens,
        parse_dockerfile_copy_instruction,
    )

    contracts_by_role = {
        spec.role: spec.runtime_module_contract for spec in image_specs if spec.runtime_module_contract is not None
    }
    if len(contracts_by_role) != len(image_specs) or len(set(contracts_by_role.values())) != len(image_specs):
        raise ValueError("Python 镜像角色必须全部登记 runtime module 合同")
    stager_module = _RUNTIME_STAGER_MODULE
    stager_runs = tuple(
        instruction
        for instruction in instructions
        if instruction.keyword == "RUN" and stager_module in dockerfile_run_tokens(instruction)
    )
    if len(stager_runs) != 1:
        raise ValueError("Dockerfile runtime stager 必须位于唯一命名构建 stage")
    terminal_stager = stager_runs[0]
    stager_alias = terminal_stager.stage_alias
    if stager_alias is None:
        raise ValueError("Dockerfile runtime stager 必须位于唯一命名构建 stage")
    _typed, stager_instructions = _dockerfile_stage_body(
        instructions,
        stager_alias,
    )
    if terminal_stager is not stager_instructions[-1]:
        raise ValueError("Dockerfile runtime stager 必须是构建 stage 的 terminal RUN")

    observed_invocations = _python_offline_run_invocations(terminal_stager)
    if len(observed_invocations) != len(image_specs):
        raise ValueError("Dockerfile runtime stager 必须逐角色运行一次")

    expected_contract_paths = {
        CONTAINER_APPLICATION_ROOT.joinpath(str(contract)).as_posix(): role
        for role, contract in contracts_by_role.items()
    }
    outputs_by_role: dict[str, PurePosixPath] = {}
    for invocation in observed_invocations:
        if invocation[:3] != ("python", "-m", stager_module):
            raise ValueError("Dockerfile runtime stager 必须直接执行登记模块")
        arguments = invocation[3:]
        if len(arguments) % 2 != 0 or any(not argument.startswith("--") for argument in arguments[::2]):
            raise ValueError("Dockerfile runtime stager 参数闭集非法")
        options = dict(zip(arguments[::2], arguments[1::2], strict=True))
        if len(options) * 2 != len(arguments) or set(options) != {
            "--repository-root",
            "--contract",
            "--output",
        }:
            raise ValueError("Dockerfile runtime stager 参数闭集非法")
        role = expected_contract_paths.get(options["--contract"])
        output = PurePosixPath(options["--output"])
        if (
            role is None
            or role in outputs_by_role
            or options["--repository-root"] != CONTAINER_APPLICATION_ROOT.as_posix()
            or not output.is_absolute()
            or output.parent != CONTAINER_APPLICATION_ROOT
        ):
            raise ValueError("Dockerfile runtime stager 合同与输出根映射非法")
        outputs_by_role[role] = output
    if len(set(outputs_by_role.values())) != len(image_specs):
        raise ValueError("Dockerfile runtime stager 输出根必须按角色互斥")

    projections: dict[str, _RuntimeStagedProjection] = {}
    for spec in image_specs:
        output = outputs_by_role[spec.role]
        _typed, role_instructions = _dockerfile_stage_body(
            instructions,
            spec.build_target,
        )
        selected = []
        for instruction in role_instructions:
            if instruction.keyword != "COPY":
                continue
            copy = parse_dockerfile_copy_instruction(instruction)
            if copy.from_stage != terminal_stager.stage_alias:
                continue
            source_paths = tuple(PurePosixPath(source) for source in copy.sources)
            if any(source.parent == output for source in source_paths):
                selected.append(copy)
        if len(selected) != 2:
            raise ValueError("Python 角色必须只接收自己的 staged scripts 与 manifest")
        scripts = tuple(copy for copy in selected if copy.sources == ((output / "scripts").as_posix(),))
        manifests = tuple(copy for copy in selected if copy.sources == ((output / "manifest.json").as_posix(),))
        if len(scripts) != 1 or len(manifests) != 1:
            raise ValueError("Python 角色 staged scripts/manifest 投影非法")
        manifest_destination = manifests[0].destination
        expected_manifest_destination = (PurePosixPath("/tmp") / f"{output.name}-manifest.json").as_posix()
        if manifest_destination != expected_manifest_destination:
            raise ValueError("Python 角色 manifest 必须使用按输出根派生的临时路径")
        projections[spec.role] = _RuntimeStagedProjection(
            source_stage=stager_alias,
            output_root=output,
            manifest_destination=manifest_destination,
        )
    if len({item.manifest_destination for item in projections.values()}) != len(image_specs):
        raise ValueError("Python 角色 manifest 临时路径不得共享")
    return projections


def _validate_python_builder_post_install_closure(
    instructions: Sequence[DockerfileInstruction],
    *,
    image_spec: DeploymentImageSpec,
    image_specs: Sequence[DeploymentImageSpec],
    project_source_root: str,
    project_readme_path: str,
    uv_base_alias: str,
    dependency_extras: tuple[str, ...],
) -> None:
    """校验原 wheel 输入、离线 hash 安装和 terminal stager 的阶段顺序。"""

    from scripts.release.supply_chain import (
        dockerfile_run_tokens,
        parse_dockerfile_copy_instruction,
    )

    stager_module = _RUNTIME_STAGER_MODULE
    stager_runs = tuple(
        instruction
        for instruction in instructions
        if instruction.keyword == "RUN" and stager_module in dockerfile_run_tokens(instruction)
    )
    if len(stager_runs) != 1:
        raise ValueError("Python builder 缺少唯一 runtime stager")
    builder_alias = stager_runs[0].stage_alias
    if builder_alias is None:
        raise ValueError("Python builder 缺少唯一 runtime stager")
    _typed, builder = _dockerfile_stage_body(
        instructions,
        builder_alias,
    )
    if any(instruction.keyword not in {"ARG", "COPY", "ENV", "RUN", "WORKDIR"} for instruction in builder):
        raise ValueError("Python builder 包含未授权文件系统或运行语义指令")
    if _stage_environment_values(builder) != image_spec.build_stage_environment:
        raise ValueError("Python builder ENV 未由中央镜像规格精确形成")
    arguments = tuple(
        instruction.tokens[0]
        for instruction in builder
        if instruction.keyword == "ARG" and len(instruction.tokens) == 1
    )
    if (
        len(arguments) != sum(instruction.keyword == "ARG" for instruction in builder)
        or len(arguments) != len(set(arguments))
        or set(arguments) != set(image_spec.build_source_environment_names)
    ):
        raise ValueError("Python builder ARG 未由中央构建源规格精确形成")
    if tuple(instruction.tokens for instruction in builder if instruction.keyword == "WORKDIR") != (
        (CONTAINER_APPLICATION_ROOT.as_posix(),),
    ):
        raise ValueError("Python builder 必须使用唯一应用工作目录")
    copies = tuple(
        (instruction, parse_dockerfile_copy_instruction(instruction))
        for instruction in builder
        if instruction.keyword == "COPY"
    )
    from agent_contracts.deployment.container import (
        DEPLOYMENT_BACKEND_DEPENDENCY_CONTEXT,
        DEPLOYMENT_BACKEND_DEPENDENCY_ROOT,
        DEPLOYMENT_BUILD_RECIPE_SPEC,
    )

    # 宿主配方也绑定资产选择策略；那些输入不属于 uv 读取的标准包元数据，不能据此扩大镜像 COPY。
    package_metadata = ("pyproject.toml", "uv.lock")
    if not set(package_metadata) <= set(DEPLOYMENT_BUILD_RECIPE_SPEC.shared_input_paths):
        raise ValueError("Python 包元数据必须进入原配方身份")
    metadata_sources = tuple(dict.fromkeys((*package_metadata, project_readme_path, "LICENSE")))
    scripts_source_root = stager_module.partition(".")[0]
    runtime_contracts = tuple(
        str(spec.runtime_module_contract) for spec in image_specs if spec.runtime_module_contract is not None
    )
    expected_copy_signatures: set[_CopySignature] = {
        (
            ("/uv", "/uvx"),
            "/bin",
            uv_base_alias,
            (("from", uv_base_alias),),
        ),
        (metadata_sources, CONTAINER_APPLICATION_ROOT.as_posix(), None, ()),
        (
            ("/",),
            DEPLOYMENT_BACKEND_DEPENDENCY_ROOT.as_posix(),
            DEPLOYMENT_BACKEND_DEPENDENCY_CONTEXT,
            (("from", DEPLOYMENT_BACKEND_DEPENDENCY_CONTEXT),),
        ),
        (
            (project_source_root,),
            (CONTAINER_APPLICATION_ROOT / project_source_root).as_posix(),
            None,
            (),
        ),
        (
            (scripts_source_root,),
            (CONTAINER_APPLICATION_ROOT / scripts_source_root).as_posix(),
            None,
            (),
        ),
        *(
            (
                (contract,),
                (CONTAINER_APPLICATION_ROOT / contract).as_posix(),
                None,
                (),
            )
            for contract in runtime_contracts
        ),
    }
    observed_copy_signatures = {
        _copy_signature(copy, working_directory=CONTAINER_APPLICATION_ROOT) for _instruction, copy in copies
    }
    if len(copies) != len(observed_copy_signatures) or observed_copy_signatures != expected_copy_signatures:
        raise ValueError("Python builder COPY 未形成唯一最小构建输入闭包")

    source_copies = tuple(
        instruction
        for instruction, copy in copies
        if _copy_signature(copy, working_directory=CONTAINER_APPLICATION_ROOT)[0] == (project_source_root,)
    )

    runs = tuple(instruction for instruction in builder if instruction.keyword == "RUN")
    if len(runs) != 3 or len(stager_runs) != 1 or stager_runs[0] is not builder[-1]:
        raise ValueError("Python builder 只允许受管离线依赖/项目安装与 terminal stager")
    dependency_run, project_run = runs[:2]
    dependencies = _python_offline_run_invocations(dependency_run)
    projects = _python_offline_run_invocations(project_run)
    if len(dependencies) != 4 or len(projects) != 1:
        raise ValueError("Python builder 只允许受管离线导出、venv、hash 安装、依赖字节码与项目安装")
    wheel_root = (DEPLOYMENT_BACKEND_DEPENDENCY_ROOT / "wheels").as_posix()
    requirements = (DEPLOYMENT_BACKEND_DEPENDENCY_ROOT / "requirements.txt").as_posix()
    venv = CONTAINER_APPLICATION_ROOT / ".venv"
    python = (venv / "bin/python").as_posix()
    _require_uv_install_options(
        dependencies[0],
        ("uv", "export"),
        flags=frozenset(
            {
                "--locked",
                "--no-dev",
                "--no-default-groups",
                "--no-sources",
                "--no-emit-project",
                "--no-header",
                "--no-annotate",
                "--offline",
                *(f"--extra={extra}" for extra in dependency_extras),
            }
        ),
        values={"--format": "requirements-txt", "--output-file": requirements},
    )
    offline_flags = frozenset({"--offline", "--no-python-downloads"})
    _require_uv_install_options(
        dependencies[1],
        ("uv", "venv"),
        flags=offline_flags,
        values={},
        operands=(venv.as_posix(),),
    )
    _require_uv_install_options(
        dependencies[2],
        ("uv", "pip", "sync"),
        flags=offline_flags | {"--no-index", "--require-hashes"},
        values={"--only-binary": ":all:", "--find-links": wheel_root, "--python": python},
        operands=(requirements,),
    )
    _require_uv_install_options(
        projects[0],
        ("uv", "pip", "install"),
        flags=offline_flags | {"--no-index", "--no-deps", "--no-sources"},
        values={"--find-links": wheel_root, "--python": python},
        operands=(".",),
    )
    if dependencies[3] != (
        "python",
        "-B",
        "-m",
        "compileall",
        "-q",
        "-f",
        "--invalidation-mode",
        "checked-hash",
        (venv / "lib").as_posix(),
    ):
        raise ValueError("Python builder 必须仅在项目安装前编译依赖 checked-hash 字节码")
    dependency_index = builder.index(dependency_run)
    project_index = builder.index(project_run)
    source_index = builder.index(source_copies[0])
    metadata_copy = next(instruction for instruction, copy in copies if copy.sources == metadata_sources)
    dependency_copy = next(
        instruction for instruction, copy in copies if copy.from_stage == DEPLOYMENT_BACKEND_DEPENDENCY_CONTEXT
    )
    post_install_copies = tuple(
        instruction
        for instruction, copy in copies
        if copy.sources == (scripts_source_root,) or copy.sources in {(contract,) for contract in runtime_contracts}
    )
    stager_index = builder.index(stager_runs[0])
    if not (
        max(builder.index(metadata_copy), builder.index(dependency_copy))
        < dependency_index
        < source_index
        < project_index
        < min(builder.index(instruction) for instruction in post_install_copies)
        <= max(builder.index(instruction) for instruction in post_install_copies)
        < stager_index
    ):
        raise ValueError("Python builder dependency/project 安装边界顺序非法")


def _validate_runtime_base_venv_terminal_copy(
    instructions: Sequence[DockerfileInstruction],
    *,
    runtime_base: str,
    builder_alias: str,
    image_specs: Sequence[DeploymentImageSpec],
) -> None:
    """要求无角色 runtime base 预编译标准库并接收原路径 venv 与中央环境投影。"""

    from agent_contracts.deployment.configuration import (
        deployment_input_specs_by_derived_value_kind,
    )
    from agent_contracts.deployment.container import (
        DEPLOYMENT_IMAGE_BUILD_COMMIT_LABEL,
        DEPLOYMENT_IMAGE_BUILD_TIME_LABEL,
        DEPLOYMENT_IMAGE_RECIPE_DIGEST_LABEL,
    )
    from app.settings.config import (
        ConfigComposeManagedValueKind,
        runtime_compose_managed_environment_value_kinds,
    )
    from scripts.release.supply_chain import parse_dockerfile_copy_instruction

    _typed, stage_instructions = _dockerfile_stage_body(instructions, runtime_base)
    venv_path = CONTAINER_APPLICATION_ROOT.joinpath(".venv").as_posix()
    root_image_specs = tuple(spec for spec in image_specs if spec.build_family_root_role is None)
    if len(root_image_specs) != 1:
        raise ValueError("Python runtime-base 必须由唯一构建族根角色拥有")
    if (
        not stage_instructions
        or any(
            instruction.keyword not in {"ARG", "COPY", "ENV", "LABEL", "RUN", "WORKDIR"}
            for instruction in stage_instructions
        )
        or tuple(instruction.keyword for instruction in stage_instructions if instruction.keyword == "COPY")
        != ("COPY",)
        or stage_instructions[-1].keyword != "COPY"
    ):
        raise ValueError("runtime-base 只能预编译标准库、声明运行元数据并以唯一 venv COPY 结束")
    runs = tuple(instruction for instruction in stage_instructions if instruction.keyword == "RUN")
    if len(runs) != 1 or _python_offline_run_invocations(runs[0]) != (
        ("python", "-B", "-m", "compileall", "-q", "-f", "--invalidation-mode", "checked-hash", "/usr/local/lib"),
    ):
        raise ValueError("runtime-base 只允许断网预编译标准库 checked-hash 字节码")
    copy_instruction = next(instruction for instruction in stage_instructions if instruction.keyword == "COPY")
    copy = parse_dockerfile_copy_instruction(copy_instruction)
    if (
        copy.sources != (venv_path,)
        or copy.destination != venv_path
        or copy.from_stage != builder_alias
        or copy.options != (("from", builder_alias), ("chown", root_image_specs[0].runtime_user))
    ):
        raise ValueError("runtime-base 必须从构建 stage 原路径复制唯一正式 venv")
    environment_values = _stage_environment_values(stage_instructions)
    offline_runtime_specs = tuple(spec.container_runtime for spec in image_specs if spec.container_runtime is not None)
    if len(offline_runtime_specs) != 1:
        raise ValueError("Python 构建族必须登记唯一离线运行环境")
    managed_environments = {kind: name for name, kind in runtime_compose_managed_environment_value_kinds().items()}
    derived_inputs = deployment_input_specs_by_derived_value_kind()
    expected_environment_values = (
        *offline_runtime_specs[0].static_environment,
        f"PATH={venv_path}/bin:${{PATH}}",
        f"{managed_environments[ConfigComposeManagedValueKind.BUILD_COMMIT]}="
        f"${{{derived_inputs['build_commit'].name}}}",
        f"{managed_environments[ConfigComposeManagedValueKind.BUILD_TIME]}="
        f"${{{derived_inputs['build_time'].name}}}",
    )
    if environment_values != expected_environment_values:
        raise ValueError("runtime-base 环境未由中央运行与构建身份投影精确形成")
    expected_arguments = (
        derived_inputs["build_commit"].name,
        derived_inputs["build_time"].name,
        derived_inputs["build_recipe_digest"].name,
    )
    actual_arguments = tuple(
        instruction.tokens[0]
        for instruction in stage_instructions
        if instruction.keyword == "ARG" and len(instruction.tokens) == 1
    )
    if actual_arguments != expected_arguments or len(actual_arguments) != sum(
        instruction.keyword == "ARG" for instruction in stage_instructions
    ):
        raise ValueError("runtime-base ARG 未由中央构建身份投影精确形成")
    expected_labels = (
        f"{DEPLOYMENT_IMAGE_BUILD_COMMIT_LABEL}=${{{expected_arguments[0]}}}",
        f"{DEPLOYMENT_IMAGE_BUILD_TIME_LABEL}=${{{expected_arguments[1]}}}",
        f"{DEPLOYMENT_IMAGE_RECIPE_DIGEST_LABEL}=${{{expected_arguments[2]}}}",
    )
    actual_labels = tuple(
        instruction.tokens[0]
        for instruction in stage_instructions
        if instruction.keyword == "LABEL" and len(instruction.tokens) == 1
    )
    if actual_labels != expected_labels or len(actual_labels) != sum(
        instruction.keyword == "LABEL" for instruction in stage_instructions
    ):
        raise ValueError("runtime-base LABEL 未由中央构建身份投影精确形成")
    workdirs = tuple(instruction.tokens for instruction in stage_instructions if instruction.keyword == "WORKDIR")
    if workdirs != ((CONTAINER_APPLICATION_ROOT.as_posix(),),):
        raise ValueError("runtime-base 必须声明唯一中央应用工作目录")


def _validate_runtime_source_verifier_contract(
    instructions: Sequence[DockerfileInstruction],
    *,
    image_specs: Sequence[DeploymentImageSpec],
    staged_projections: Mapping[str, _RuntimeStagedProjection],
) -> None:
    """要求每个 Python 角色以唯一 verifier 闭合本角色 stager manifest。"""

    from scripts.release.supply_chain import dockerfile_run_tokens

    verifier_module = _RUNTIME_SOURCE_VERIFIER_MODULE
    for spec in image_specs:
        _typed, role_instructions = _dockerfile_stage_body(
            instructions,
            spec.build_target,
        )
        projection = staged_projections.get(spec.role)
        if projection is None:
            raise ValueError("Python 角色缺少 stager manifest 投影")
        manifest_destination = projection.manifest_destination
        verifier_indexes = tuple(
            index
            for index, instruction in enumerate(role_instructions)
            if instruction.keyword == "RUN" and verifier_module in dockerfile_run_tokens(instruction)
        )
        if len(verifier_indexes) != 1:
            raise ValueError("Python 角色必须声明唯一 runtime source verifier RUN")
        verifier_index = verifier_indexes[0]
        verifier = role_instructions[verifier_index]
        verifier_commands = _python_offline_run_invocations(verifier)
        expected_tokens = (
            "python",
            "-m",
            verifier_module,
            "--source-root",
            (CONTAINER_APPLICATION_ROOT / "scripts").as_posix(),
            "--manifest",
            manifest_destination,
        )
        if verifier_commands != (expected_tokens, ("rm", "-f", manifest_destination)):
            raise ValueError("Python runtime source verifier 与唯一 manifest 清理命令未精确闭合")
        if any(
            instruction.keyword == "RUN" and index != verifier_index
            for index, instruction in enumerate(role_instructions)
        ):
            raise ValueError("Python 角色不得存在 verifier 之外的自由 RUN")
        after_verifier = role_instructions[verifier_index + 1 :]
        trailing_keywords = tuple(instruction.keyword for instruction in after_verifier)
        if any(keyword not in {"ENTRYPOINT", "CMD"} for keyword in trailing_keywords) or len(trailing_keywords) != len(
            set(trailing_keywords)
        ):
            raise ValueError("Python 角色 verifier 后只允许声明一次入口与默认参数")


def _validate_final_runtime_boundary(
    instructions: Sequence[DockerfileInstruction],
    *,
    image_spec: DeploymentImageSpec,
    staged_projections: Mapping[str, _RuntimeStagedProjection] | None = None,
) -> None:
    """从中央运行规格闭合 final target 的能力指令、环境、用户与入口。"""

    _typed, role_instructions = _dockerfile_stage_body(
        instructions,
        image_spec.build_target,
    )
    runtime_user: object
    if image_spec.container_runtime is not None:
        runtime_user = image_spec.container_runtime.user
    elif image_spec.compose_runtime is not None:
        runtime_user = image_spec.compose_runtime.compose_runtime_projection().get("user")
    else:
        runtime_user = None
    users = tuple(instruction.tokens for instruction in role_instructions if instruction.keyword == "USER")
    if not isinstance(runtime_user, str) or users != ((runtime_user,),):
        raise ValueError("镜像 final target 必须声明唯一中央运行用户")

    if image_spec.container_runtime is None:
        allowed_keywords = {
            "ARG",
            "CMD",
            "COPY",
            "ENTRYPOINT",
            "LABEL",
            "RUN",
            "USER",
        }
    else:
        allowed_keywords = {
            "ARG",
            "CMD",
            "COPY",
            "ENTRYPOINT",
            "ENV",
            "LABEL",
            "RUN",
            "USER",
            "WORKDIR",
        }
    if any(instruction.keyword not in allowed_keywords for instruction in role_instructions):
        raise ValueError("镜像 final target 包含未获职责授权的能力指令")

    from agent_contracts.deployment.container import DEPLOYMENT_IMAGE_ROLE_LABEL
    from agent_contracts.deployment.release import (
        deployment_release_input_specs_by_digest_key,
    )
    from scripts.release.supply_chain import parse_dockerfile_copy_instruction

    expected_arguments: tuple[str, ...] = ()
    expected_labels: tuple[str, ...] = (f"{DEPLOYMENT_IMAGE_ROLE_LABEL}={image_spec.role}",)
    if image_spec.build_family_root_image_id_build_argument is not None:
        expected_arguments = (image_spec.build_family_root_image_id_build_argument,)
        if image_spec.build_family_root_image_id_label is None:
            raise ValueError("构建族成员缺少根镜像 ID 标签")
        expected_labels = (
            *expected_labels,
            f"{image_spec.build_family_root_image_id_label}="
            f"${{{image_spec.build_family_root_image_id_build_argument}}}",
        )
    actual_arguments = tuple(
        instruction.tokens[0]
        for instruction in role_instructions
        if instruction.keyword == "ARG" and len(instruction.tokens) == 1
    )
    actual_labels = tuple(
        instruction.tokens[0]
        for instruction in role_instructions
        if instruction.keyword == "LABEL" and len(instruction.tokens) == 1
    )
    if image_spec.runtime_module_contract is None:
        # 非 Python final target 由所属工具链校验器闭合自己的构建身份语义。
        expected_arguments = actual_arguments
        expected_labels = actual_labels
    if (
        actual_arguments != expected_arguments
        or len(actual_arguments) != sum(instruction.keyword == "ARG" for instruction in role_instructions)
        or actual_labels != expected_labels
        or len(actual_labels) != sum(instruction.keyword == "LABEL" for instruction in role_instructions)
    ):
        raise ValueError("Python final target 的 ARG/LABEL 未由中央角色身份精确形成")

    if image_spec.runtime_module_contract is not None:
        if staged_projections is None or image_spec.role not in staged_projections:
            raise ValueError("Python final target 缺少 staged projection")
        projection = staged_projections[image_spec.role]
        staged_options = (
            ("from", projection.source_stage),
            ("chown", image_spec.runtime_user),
        )
        expected_copy_signatures: set[_CopySignature] = {
            (
                ((projection.output_root / "scripts").as_posix(),),
                (CONTAINER_APPLICATION_ROOT / "scripts").as_posix(),
                projection.source_stage,
                staged_options,
            ),
            (
                ((projection.output_root / "manifest.json").as_posix(),),
                projection.manifest_destination,
                projection.source_stage,
                staged_options,
            ),
        }
        direct_sources = tuple(
            argument
            for argument in image_spec.runtime_validation_command or ()
            if argument.endswith(".py") and is_canonical_deployment_repository_path(argument)
        )
        release_inputs = deployment_release_input_specs_by_digest_key()
        application_sources = tuple(
            release_inputs[key].relative_path for key in image_spec.runtime_application_input_digest_keys
        )
        for source in (*direct_sources, *application_sources):
            destination = CONTAINER_APPLICATION_ROOT / source
            expected_copy_signatures.add(
                (
                    (source,),
                    destination.as_posix(),
                    None,
                    (
                        ("chown", image_spec.runtime_user),
                        (
                            "chmod",
                            _context_file_chmod(
                                destination,
                                working_directory=CONTAINER_APPLICATION_ROOT,
                                octal_mode="0644",
                                symbolic_mode="u=rw,go=r",
                            ),
                        ),
                    ),
                )
            )
        copies = tuple(
            parse_dockerfile_copy_instruction(instruction)
            for instruction in role_instructions
            if instruction.keyword == "COPY"
        )
        observed_copy_signatures = {
            _copy_signature(copy, working_directory=CONTAINER_APPLICATION_ROOT) for copy in copies
        }
        if len(copies) != len(observed_copy_signatures) or observed_copy_signatures != expected_copy_signatures:
            raise ValueError("Python final target COPY 未形成角色最小文件闭包")

    entry_instructions = tuple(
        instruction for instruction in role_instructions if instruction.keyword in {"ENTRYPOINT", "CMD"}
    )
    if image_spec.container_runtime is None:
        if entry_instructions:
            raise ValueError("Compose 角色的入口只能由 Compose 运行规格拥有")
        return
    environment_values = tuple(
        instruction.tokens[0]
        for instruction in role_instructions
        if instruction.keyword == "ENV" and len(instruction.tokens) == 1
    )
    expected_environment_values = (
        *image_spec.container_runtime.static_environment,
        f"PATH={image_spec.container_runtime.path_environment}",
    )
    if environment_values != expected_environment_values:
        raise ValueError("离线角色 ENV 必须由中央容器运行规格精确形成")
    workdirs = tuple(instruction.tokens for instruction in role_instructions if instruction.keyword == "WORKDIR")
    if workdirs != ((image_spec.container_runtime.working_directory,),):
        raise ValueError("离线角色 WORKDIR 必须由中央容器运行规格唯一形成")
    if (
        tuple(instruction.keyword for instruction in role_instructions[-2:]) != ("ENTRYPOINT", "CMD")
        or entry_instructions != role_instructions[-2:]
    ):
        raise ValueError("离线角色必须以唯一 ENTRYPOINT/CMD 结束")
    try:
        entrypoint: object = json.loads(entry_instructions[0].arguments)
        command: object = json.loads(entry_instructions[1].arguments)
    except json.JSONDecodeError as exc:
        raise ValueError("离线角色 ENTRYPOINT/CMD 必须是 JSON argv") from exc
    if entrypoint != list(image_spec.container_runtime.entrypoint) or command != list(
        image_spec.container_runtime.command
    ):
        raise ValueError("离线角色 ENTRYPOINT/CMD 必须由中央容器运行规格精确形成")


def _validate_gateway_build_stage_closure(
    instructions: Sequence[DockerfileInstruction],
    *,
    image_spec: DeploymentImageSpec,
) -> None:
    """闭合 Caddy 构建信任根、受控源码工具命令及完整两阶段 DAG。"""

    from agent_contracts.deployment.container import DEPLOYMENT_SOURCE_DEPENDENCY_CONTEXT
    from scripts.release.supply_chain import (
        dockerfile_run_tokens,
        dockerfile_stage_declarations,
        parse_dockerfile_copy_instruction,
    )

    typed = tuple(instructions)
    go_bindings = tuple(
        binding for binding in image_spec.external_base_images if binding.toolchain_version_field == "go"
    )
    runtime_bindings = tuple(
        binding for binding in image_spec.external_base_images if binding.toolchain_version_field is None
    )
    if len(go_bindings) != 1 or len(runtime_bindings) != 1 or len(image_spec.source_tools) != 1:
        raise ValueError("gateway build stage 输入规格未形成唯一闭集")
    tool = image_spec.source_tools[0]
    build_runs = tuple(
        instruction
        for instruction in typed
        if instruction.keyword == "RUN" and tool.docker_reference in dockerfile_run_tokens(instruction)
    )
    if len(build_runs) != 1:
        raise ValueError("gateway 锁定源码工具必须由唯一命名构建 stage 消费")
    build_alias = build_runs[0].stage_alias
    if build_alias is None:
        raise ValueError("gateway 锁定源码工具必须由唯一命名构建 stage 消费")
    declarations = {
        str(declaration.alias).casefold(): declaration
        for declaration in dockerfile_stage_declarations(typed)
        if declaration.alias is not None
    }
    build_declaration = declarations.get(build_alias.casefold())
    runtime_declaration = declarations.get(image_spec.build_target.casefold())
    if (
        build_declaration is None
        or runtime_declaration is None
        or build_declaration.source != f"${{{go_bindings[0].build_argument}}}"
        or runtime_declaration.source != f"${{{runtime_bindings[0].build_argument}}}"
    ):
        raise ValueError("gateway build/runtime stage 与外部镜像职责映射不一致")
    _typed, build_instructions = _dockerfile_stage_body(instructions, build_alias)
    if any(instruction.keyword not in {"ARG", "ENV", "COPY", "RUN"} for instruction in build_instructions):
        raise ValueError("gateway build stage 只允许登记 ENV/ARG、Go 锁和唯一 build RUN")
    build_copies = tuple(instruction for instruction in build_instructions if instruction.keyword == "COPY")
    if len(build_copies) != 1 or build_copies[0].tokens != (
        "deploy/gateway/go.mod", "deploy/gateway/go.sum", "/build-module/",
    ):
        raise ValueError("gateway build COPY 必须精确消费项目 Go 依赖锁")
    if _stage_environment_values(build_instructions) != image_spec.build_stage_environment:
        raise ValueError("gateway build ENV 未由中央镜像规格精确形成")
    expected_build_arguments = (
        *image_spec.build_source_environment_names,
        *(binding.build_argument for binding in image_spec.source_tools),
    )
    actual_build_arguments = tuple(
        instruction.tokens[0]
        for instruction in build_instructions
        if instruction.keyword == "ARG" and len(instruction.tokens) == 1
    )
    if actual_build_arguments != expected_build_arguments or len(actual_build_arguments) != sum(
        instruction.keyword == "ARG" for instruction in build_instructions
    ):
        raise ValueError("gateway build ARG 未由中央构建源与源码工具规格精确形成")
    runs = tuple(instruction for instruction in build_instructions if instruction.keyword == "RUN")
    tokens = dockerfile_run_tokens(runs[0]) if len(runs) == 1 else ()
    if len(image_spec.build_source_environment_names) != 1:
        raise ValueError("gateway 构建必须登记唯一可选模块源")
    proxy_argument = image_spec.build_source_environment_names[0]
    tool_argument = tool.build_argument
    expected_tokens = (
        f"--mount=type=bind,from={DEPLOYMENT_SOURCE_DEPENDENCY_CONTEXT},target=/source-input",
        "--mount=type=cache,target=/root/.cache/go-build",
        "if",
        "[",
        "-n",
        f"${{{proxy_argument}}}",
        "];",
        "then",
        "export",
        f"GOPROXY=${{{proxy_argument}}}",
        "GOSUMDB=sum.golang.org;",
        "fi;",
        "test",
        "-n",
        f"${{{tool_argument}}}",
        "&&",
        "go",
        "mod",
        "download",
        tool.docker_reference,
        "&&",
        f"module_dir=$(go list -m -f '{{{{.Dir}}}}' {tool.docker_reference})",
        "&&",
        "test",
        "-n",
        "$module_dir",
        "&&",
        "cp",
        "$module_dir/cmd/caddy/main.go",
        "/build-module/",
        "&&",
        "cd",
        "/build-module",
        "&&",
        "test",
        "$(go list -m -f '{{.Version}}' github.com/caddyserver/caddy/v2)",
        "=",
        f"v${{{tool_argument}}}",
        "&&",
        "go",
        "build",
        "-mod=readonly",
        "-o",
        "/go/bin/caddy",
        ".",
    )
    if len(runs) != 1 or tokens != expected_tokens or runs[0] is not build_instructions[-1]:
        raise ValueError("gateway build stage 必须以唯一锁定源码工具 RUN 结束")

    from agent_contracts.deployment.configuration import (
        deployment_input_specs_by_derived_value_kind,
        deployment_tls_bindings_by_role,
    )
    from agent_contracts.deployment.container import (
        DEPLOYMENT_IMAGE_BUILD_COMMIT_LABEL,
        DEPLOYMENT_IMAGE_BUILD_TIME_LABEL,
        DEPLOYMENT_IMAGE_RECIPE_DIGEST_LABEL,
        DEPLOYMENT_IMAGE_ROLE_LABEL,
    )

    _typed, runtime_instructions = _dockerfile_stage_body(
        instructions,
        image_spec.build_target,
    )
    derived_inputs = deployment_input_specs_by_derived_value_kind()
    runtime_arguments = (
        derived_inputs["build_commit"].name,
        derived_inputs["build_time"].name,
        derived_inputs["build_recipe_digest"].name,
    )
    actual_runtime_arguments = tuple(
        instruction.tokens[0]
        for instruction in runtime_instructions
        if instruction.keyword == "ARG" and len(instruction.tokens) == 1
    )
    expected_runtime_labels = (
        f"{DEPLOYMENT_IMAGE_BUILD_COMMIT_LABEL}=${{{runtime_arguments[0]}}}",
        f"{DEPLOYMENT_IMAGE_BUILD_TIME_LABEL}=${{{runtime_arguments[1]}}}",
        f"{DEPLOYMENT_IMAGE_ROLE_LABEL}={image_spec.role}",
        f"{DEPLOYMENT_IMAGE_RECIPE_DIGEST_LABEL}=${{{runtime_arguments[2]}}}",
    )
    actual_runtime_labels = tuple(
        instruction.tokens[0]
        for instruction in runtime_instructions
        if instruction.keyword == "LABEL" and len(instruction.tokens) == 1
    )
    if (
        actual_runtime_arguments != runtime_arguments
        or len(actual_runtime_arguments) != sum(instruction.keyword == "ARG" for instruction in runtime_instructions)
        or actual_runtime_labels != expected_runtime_labels
        or len(actual_runtime_labels) != sum(instruction.keyword == "LABEL" for instruction in runtime_instructions)
    ):
        raise ValueError("gateway final 构建身份未由中央参数与标签精确形成")

    tls_roots = {PurePosixPath(binding.container_path).parent for binding in deployment_tls_bindings_by_role().values()}
    if len(tls_roots) != 1:
        raise ValueError("gateway TLS 容器文件必须共享唯一运行目录")
    tls_root = next(iter(tls_roots))
    runtime_runs = tuple(instruction for instruction in runtime_instructions if instruction.keyword == "RUN")
    if len(runtime_runs) != 1 or dockerfile_run_tokens(runtime_runs[0]) != (
        "mkdir",
        "-p",
        tls_root.as_posix(),
        "&&",
        "chown",
        image_spec.runtime_user,
        tls_root.as_posix(),
    ):
        raise ValueError("gateway final 只允许初始化中央 TLS 运行目录")

    if image_spec.compose_runtime is None or image_spec.validation_command is None:
        raise ValueError("gateway 缺少 Compose 入口或验收命令")
    entrypoints = image_spec.compose_runtime.entrypoint
    try:
        config_index = image_spec.validation_command.index("--config")
        config_destination = PurePosixPath(image_spec.validation_command[config_index + 1])
    except (ValueError, IndexError) as exc:
        raise ValueError("gateway 验收命令缺少唯一配置路径") from exc
    if entrypoints is None or len(entrypoints) != 1 or not config_destination.is_absolute():
        raise ValueError("gateway 入口与配置目标必须是唯一绝对路径")
    entrypoint_destination = PurePosixPath(entrypoints[0])
    dockerfile_parent = PurePosixPath(image_spec.dockerfile).parent
    executable = image_spec.validation_command[0]
    build_options = (("from", build_alias),)
    expected_runtime_copies: set[_CopySignature] = {
        (
            (f"/go/bin/{executable}",),
            f"/usr/bin/{executable}",
            build_alias,
            build_options,
        ),
        (
            ("/etc/ssl/certs/ca-certificates.crt",),
            "/etc/ssl/certs/ca-certificates.crt",
            build_alias,
            build_options,
        ),
        (
            ((dockerfile_parent / config_destination.name).as_posix(),),
            config_destination.as_posix(),
            None,
            (
                ("chown", image_spec.runtime_user),
                (
                    "chmod",
                    _context_file_chmod(
                        config_destination,
                        working_directory=CONTAINER_APPLICATION_ROOT,
                        octal_mode="0644",
                        symbolic_mode="u=rw,go=r",
                    ),
                ),
            ),
        ),
        (
            ((dockerfile_parent / entrypoint_destination.name).as_posix(),),
            entrypoint_destination.as_posix(),
            None,
            (
                ("chown", image_spec.runtime_user),
                (
                    "chmod",
                    _context_file_chmod(
                        entrypoint_destination,
                        working_directory=CONTAINER_APPLICATION_ROOT,
                        octal_mode="0755",
                        symbolic_mode="u=rwx,go=rx",
                    ),
                ),
            ),
        ),
    }
    runtime_copies = tuple(
        parse_dockerfile_copy_instruction(instruction)
        for instruction in runtime_instructions
        if instruction.keyword == "COPY"
    )
    observed_runtime_copies = {
        _copy_signature(copy, working_directory=CONTAINER_APPLICATION_ROOT) for copy in runtime_copies
    }
    if len(runtime_copies) != len(observed_runtime_copies) or observed_runtime_copies != expected_runtime_copies:
        raise ValueError("gateway final COPY 未形成唯一运行文件闭包")


def validate_python_container_toolchain(
    text: str,
    identity: ReleaseIdentity,
    container_images: Mapping[str, str],
    *,
    project_source_root: str,
    project_readme_path: str,
    dockerignore_text: str,
    repository_root: Path,
) -> None:
    """校验 Python 根角色及其同配方角色共享发布清单声明的精确运行基础。

    参数:
        text（str）表示登记 Python 工具链的根角色 Dockerfile 完整文本。
        identity（ReleaseIdentity）表示发布与工具链统一真源。
        container_images（Mapping[str, str]）表示供应链清单中的外部镜像闭集。
        project_source_root（str）表示项目构建后端登记的唯一源码根。
        project_readme_path（str）表示项目元数据登记的仓库相对 README 路径。
        dockerignore_text（str）表示 Dockerfile 同名 sidecar 的完整文本。
        repository_root（Path）表示 context COPY source 所属的绝对仓库根。

    异常:
        ValueError: Python/uv 镜像缺失、未锁 digest、版本漂移或阶段未共享基础镜像。
    """

    from agent_contracts.deployment.container import deployment_image_specs_by_role
    from scripts.assets.locked_inputs import python_dependency_selection
    from scripts.release.supply_chain import (
        dockerfile_stage_declarations,
        parse_dockerfile_instructions,
    )

    image_specs = deployment_image_specs_by_role()
    runtime_root_spec = _unique_container_toolchain_image_spec("python")
    dockerfile_label = runtime_root_spec.dockerfile
    _validate_external_container_toolchain(
        text,
        identity,
        container_images,
        image_spec=runtime_root_spec,
    )
    instructions = parse_dockerfile_instructions(text)
    stages = dockerfile_stage_declarations(instructions)
    python_binding = next(
        binding for binding in runtime_root_spec.external_base_images if binding.toolchain_version_field == "python"
    )
    python_base_aliases = {
        declaration.alias
        for declaration in stages
        if declaration.alias is not None and declaration.source == f"${{{python_binding.build_argument}}}"
    }
    if len(python_base_aliases) != 1:
        raise ValueError(f"{dockerfile_label} 的 Python 基础镜像必须登记唯一 stage")
    python_base = _validate_system_package_stage(instructions, next(iter(python_base_aliases)))
    derived_aliases = {
        declaration.alias
        for declaration in stages
        if declaration.alias is not None and declaration.source.casefold() == python_base.casefold()
    }
    runtime_specs = tuple(spec for spec in image_specs.values() if spec.dockerfile == runtime_root_spec.dockerfile)
    _validate_stage_graph(instructions, image_specs=runtime_specs)
    stager_module = _RUNTIME_STAGER_MODULE
    stager_aliases = {
        instruction.stage_alias
        for instruction in instructions
        if instruction.keyword == "RUN" and stager_module in instruction.tokens and instruction.stage_alias is not None
    }
    if len(stager_aliases) != 1:
        raise ValueError(f"{dockerfile_label} 的 runtime stager stage 不唯一")
    stager_alias = next(iter(stager_aliases))
    derived_aliases_by_fold = {alias.casefold(): alias for alias in derived_aliases}
    canonical_stager_alias = derived_aliases_by_fold.get(stager_alias.casefold())
    runtime_base_aliases = derived_aliases - ({canonical_stager_alias} if canonical_stager_alias is not None else set())
    if canonical_stager_alias is None or len(runtime_base_aliases) != 1:
        raise ValueError(f"{dockerfile_label} 的 builder/runtime base 必须共享唯一 Python 基础 stage")
    runtime_base = next(iter(runtime_base_aliases))
    runtime_targets = {
        declaration.alias
        for declaration in stages
        if declaration.alias is not None and declaration.source.casefold() == runtime_base.casefold()
    }
    expected_runtime_targets = {
        spec.build_target for spec in image_specs.values() if spec.dockerfile == runtime_root_spec.dockerfile
    }
    if runtime_targets != expected_runtime_targets:
        raise ValueError(f"{dockerfile_label} 的角色 target 必须分别派生自无角色源码 runtime base")
    uv_bindings = tuple(
        binding for binding in runtime_root_spec.external_base_images if binding.toolchain_version_field == "uv"
    )
    if len(uv_bindings) != 1:
        raise ValueError(f"{dockerfile_label} 缺少唯一 uv 外部镜像绑定")
    uv_base_aliases = tuple(
        declaration.alias
        for declaration in stages
        if declaration.alias is not None and declaration.source == f"${{{uv_bindings[0].build_argument}}}"
    )
    if len(uv_base_aliases) != 1:
        raise ValueError(f"{dockerfile_label} 缺少唯一 uv relay stage")
    staged_projections = _validate_runtime_module_stager_contract(
        instructions,
        image_specs=runtime_specs,
    )
    dependency_extras, dependency_groups = python_dependency_selection(repository_root, "backend/build")
    if dependency_groups:
        raise ValueError("正式 Python 镜像不得包含开发依赖组")
    _validate_python_builder_post_install_closure(
        instructions,
        image_spec=runtime_root_spec,
        image_specs=runtime_specs,
        project_source_root=project_source_root,
        project_readme_path=project_readme_path,
        uv_base_alias=str(uv_base_aliases[0]),
        dependency_extras=dependency_extras,
    )
    _validate_runtime_base_venv_terminal_copy(
        instructions,
        runtime_base=runtime_base,
        builder_alias=stager_alias,
        image_specs=runtime_specs,
    )
    _validate_runtime_source_verifier_contract(
        instructions,
        image_specs=runtime_specs,
        staged_projections=staged_projections,
    )
    for spec in runtime_specs:
        _validate_final_runtime_boundary(
            instructions,
            image_spec=spec,
            staged_projections=staged_projections,
        )
    _validate_dockerignore_context_closure(
        instructions,
        dockerignore_text,
        repository_root=repository_root,
    )


def validate_gateway_container_toolchain(
    text: str,
    identity: ReleaseIdentity,
    container_images: Mapping[str, str],
    *,
    dockerignore_text: str,
    repository_root: Path,
) -> None:
    """校验登记 Go 工具链的构建镜像使用发布清单声明的版本。

    参数:
        text（str）表示登记 Go 工具链的根角色 Dockerfile 完整文本。
        identity（ReleaseIdentity）表示发布与工具链统一真源。
        container_images（Mapping[str, str]）表示供应链清单中的外部镜像闭集。
        dockerignore_text（str）表示 Dockerfile 同名 sidecar 的完整文本。
        repository_root（Path）表示 context COPY source 所属的绝对仓库根。

    异常:
        ValueError: Go 构建镜像缺失、未锁 digest，或三段版本与发布清单漂移时抛出。
    """

    image_spec = _unique_container_toolchain_image_spec("go")
    _validate_external_container_toolchain(
        text,
        identity,
        container_images,
        image_spec=image_spec,
    )
    from scripts.release.supply_chain import parse_dockerfile_instructions

    instructions = parse_dockerfile_instructions(text)
    _validate_stage_graph(instructions, image_specs=(image_spec,))
    _validate_gateway_build_stage_closure(
        instructions,
        image_spec=image_spec,
    )
    _validate_final_runtime_boundary(instructions, image_spec=image_spec)
    _validate_dockerignore_context_closure(
        instructions,
        dockerignore_text,
        repository_root=repository_root,
    )


def build_toolchain_outputs(identity: ReleaseIdentity, root: Path) -> dict[Path, str]:
    """构造工具链版本的全部静态派生副本。

    CI、本地验证和启动入口在运行时直接读取发布清单，不进入本映射；标准包元数据、锁文件根
    元数据和版本管理器使用的纯版本文件由同步器写入。

    参数:
        identity（ReleaseIdentity）表示已经严格解析的统一发布身份。
        root（Path）表示包含现有标准元数据的仓库根。

    返回:
        dict[Path, str]: 仓库相对路径到期望完整文本的映射。

    异常:
        OSError: 现有标准元数据不可读取时原样传播。
        ValueError: 任一标准元数据结构漂移时失败关闭。
        RuntimeError: 实际输出路径与统一工具链输出闭集不相等。
    """

    from scripts.common.generated_documents import (
        BUSINESS_WORKBENCH_PACKAGE_LOCK_PATH,
        BUSINESS_WORKBENCH_PACKAGE_PATH,
        PYPROJECT_PATH,
        PYTHON_VERSION_PATH,
        TOOLCHAIN_OUTPUT_PATHS,
    )
    from scripts.common.repository_outputs import read_required_repository_text_file
    from scripts.release.supply_chain import (
        SUPPLY_CHAIN_LOCK_PATH,
        load_supply_chain_lock,
    )

    python_spec = _unique_container_toolchain_image_spec("python")
    go_spec = _unique_container_toolchain_image_spec("go")
    python_dockerfile_path = Path(python_spec.dockerfile)
    go_dockerfile_path = Path(go_spec.dockerfile)
    versions = identity.toolchain_versions
    container_images = load_supply_chain_lock(root / SUPPLY_CHAIN_LOCK_PATH).container_images
    pyproject_text = read_required_repository_text_file(root, PYPROJECT_PATH)
    project_source_root, project_readme_path = _project_build_layout(pyproject_text)
    validate_python_container_toolchain(
        read_required_repository_text_file(root, python_dockerfile_path),
        identity,
        container_images,
        project_source_root=project_source_root,
        project_readme_path=project_readme_path,
        dockerignore_text=read_required_repository_text_file(
            root,
            Path(python_spec.dockerignore),
        ),
        repository_root=root,
    )
    validate_gateway_container_toolchain(
        read_required_repository_text_file(root, go_dockerfile_path),
        identity,
        container_images,
        dockerignore_text=read_required_repository_text_file(
            root,
            Path(go_spec.dockerignore),
        ),
        repository_root=root,
    )
    outputs = {
        BUSINESS_WORKBENCH_PACKAGE_PATH: render_node_toolchains(
            read_required_repository_text_file(root, BUSINESS_WORKBENCH_PACKAGE_PATH), identity, lock_file=False,
        ),
        BUSINESS_WORKBENCH_PACKAGE_LOCK_PATH: render_node_toolchains(
            read_required_repository_text_file(root, BUSINESS_WORKBENCH_PACKAGE_LOCK_PATH), identity, lock_file=True,
        ),
        PYPROJECT_PATH: render_project_toolchains(
            pyproject_text,
            identity,
        ),
        PYTHON_VERSION_PATH: f"{versions.python}\n",
    }
    if frozenset(outputs) != TOOLCHAIN_OUTPUT_PATHS:
        raise RuntimeError("工具链同步器实际输出与统一生成物闭集不一致")
    return outputs


def render_toolchain_versions_json(identity: ReleaseIdentity) -> str:
    """把已严格校验的工具链版本导出为 PowerShell 可消费的稳定 JSON。

    参数:
        identity（ReleaseIdentity）表示已经通过发布清单字段闭包与版本格式校验的身份。

    返回:
        str: 保持 ``ToolchainVersions`` 字段顺序的单行 JSON。
    """

    return json.dumps(asdict(identity.toolchain_versions), separators=(",", ":"))


def main(argv: Sequence[str] | None = None) -> int:
    """严格读取发布身份并向动态消费者导出工具链版本。

    参数:
        argv（Sequence[str] | None）表示可选命令行参数；为空时读取当前进程参数。

    返回:
        int: 成功输出返回 ``0``；发布清单错误由统一解析器失败关闭。
    """

    parser = argparse.ArgumentParser(description="导出 release/current.json 中已校验的工具链版本")
    parser.add_argument(
        "--format",
        choices=("json",),
        default="json",
        help="json 供本地与 CI 的 PowerShell 消费",
    )
    parser.parse_args(argv)
    from scripts.common.release_identity import load_release_for_current_python
    from scripts.common.repository_layout import REPOSITORY_ROOT

    identity = load_release_for_current_python(REPOSITORY_ROOT)
    print(render_toolchain_versions_json(identity))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
