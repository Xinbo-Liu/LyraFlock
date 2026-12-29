"""校验容器镜像、内置 Dockerfile frontend、Caddy 与 Action 的统一供应链清单。

本模块只读取 ``release/supply-chain.lock.json`` 及其明确消费者，拒绝未知字段、重复键、未锁
digest、未锁 Action 提交或消费者漂移。它不联网解析“最新”版本，也不重写 Dockerfile 或 workflow，
避免供应链更新隐式改变可执行文件。
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Final

from agent_contracts.deployment.container import (
    deployment_image_specs_by_role,
    is_canonical_container_stage_alias,
)
from agent_contracts.deployment.release import deployment_release_input_specs_by_digest_key
from agent_contracts.deployment.supply_chain import (
    SupplyChainLock,
    parse_pinned_github_action_reference,
    parse_supply_chain_lock_document,
)
from scripts.common.console import print_detail, print_fail, print_pass
from scripts.common.repository_layout import (
    GITHUB_WORKFLOW_ROOT,
    REPOSITORY_ROOT,
)
from scripts.common.repository_outputs import read_required_repository_text_file

SUPPLY_CHAIN_LOCK_PATH: Final[Path] = Path(
    deployment_release_input_specs_by_digest_key()["supply_chain_digest"].relative_path
)
_LOCAL_REFERENCE_COMPONENT_PATTERN: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9_.-]+")
_DOCKERFILE_KEYWORD_PATTERN: Final[re.Pattern[str]] = re.compile(r"[A-Za-z]+")
_DOCKERFILE_COPY_OPTION_PATTERN: Final[re.Pattern[str]] = re.compile(r"[a-z][a-z0-9-]*")


@dataclass(frozen=True)
class DockerfileInstruction:
    """一条已经完成续行折叠并绑定所属 stage 的 Dockerfile 指令。"""

    keyword: str
    arguments: str
    tokens: tuple[str, ...]
    line_number: int
    stage_index: int | None
    stage_alias: str | None


@dataclass(frozen=True)
class DockerfileStageDeclaration:
    """一个 Dockerfile stage 的来源、序号、FROM 选项与可选别名。"""

    index: int
    source: str
    alias: str | None
    options: tuple[tuple[str, str], ...]
    line_number: int


@dataclass(frozen=True)
class DockerfileCopyInstruction:
    """一条 ``COPY`` 指令的静态 source、destination 与可选 stage 来源。"""

    sources: tuple[str, ...]
    destination: str
    from_stage: str | None
    options: tuple[tuple[str, str | None], ...]
    line_number: int
    stage_index: int | None
    stage_alias: str | None


@lru_cache(maxsize=128)
def _dockerfile_tokens(arguments: str, *, comments: bool) -> tuple[str, ...]:
    """按完整参数与注释模式有限复用不可变词法结果，避免多层配方校验重复分词。"""

    try:
        return tuple(shlex.split(arguments, comments=comments, posix=True))
    except ValueError as exc:
        raise ValueError("Dockerfile 指令参数引号未闭合") from exc


def _dockerfile_from_parts(
    tokens: tuple[str, ...],
) -> tuple[str, str | None, tuple[tuple[str, str], ...]]:
    """严格解析 ``FROM`` 的镜像来源、可选别名与规范化选项。"""

    remaining = list(tokens)
    options: list[tuple[str, str]] = []
    while remaining and remaining[0].startswith("--"):
        option = remaining.pop(0)
        raw_name, separator, value = option.removeprefix("--").partition("=")
        if (
            not separator
            or _DOCKERFILE_COPY_OPTION_PATTERN.fullmatch(raw_name) is None
            or not value
            or any(name == raw_name for name, _value in options)
        ):
            raise ValueError("Dockerfile FROM option 必须使用 --name=value 形式")
        options.append((raw_name, value))
    if len(remaining) == 1:
        return remaining[0], None, tuple(options)
    if len(remaining) != 3 or remaining[1].upper() != "AS":
        raise ValueError("Dockerfile FROM 必须声明规范 source 与可选 AS alias")
    alias = remaining[2]
    if not is_canonical_container_stage_alias(alias):
        raise ValueError("Dockerfile stage alias 必须是非数字开头的规范名称")
    return remaining[0], alias, tuple(options)


def parse_dockerfile_instructions(text: str) -> tuple[DockerfileInstruction, ...]:
    """把 Dockerfile 解析为唯一的逻辑指令序列。

    整行注释和空行不参与语义；反斜杠续行在 token 化前折叠。为了防止解析规则、检查级别或
    可执行 frontend 与 BuildKit 分叉，本仓库拒绝 ``syntax``、``escape``、``check`` parser
    directive；当前正式配方不需要其中任何一项。

    参数:
        text（str）表示待解析的完整 Dockerfile 文本。

    返回:
        tuple[DockerfileInstruction, ...]: 保持源码顺序并绑定 stage 身份的逻辑指令。

    异常:
        ValueError: parser directive、续行、指令、token 或 stage 声明无法静态闭合时抛出。
    """

    if re.search(
        r"(?mi)^[ \t]*#[ \t]*(?:syntax|escape|check)[ \t]*=",
        text,
    ) is not None:
        raise ValueError("正式 Dockerfile 不得声明未锁定 parser directive")

    logical_lines: list[tuple[int, str]] = []
    fragments: list[str] = []
    first_line = 0
    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not fragments:
            first_line = line_number
        continued = raw_line.rstrip().endswith("\\")
        fragment = raw_line.rstrip()
        if continued:
            fragment = fragment[:-1].rstrip()
        fragments.append(fragment.strip())
        if continued:
            continue
        logical_lines.append((first_line, " ".join(fragments)))
        fragments = []
    if fragments:
        raise ValueError(f"Dockerfile 第 {first_line} 行存在未闭合续行")

    instructions: list[DockerfileInstruction] = []
    current_stage_index: int | None = None
    current_stage_alias: str | None = None
    normalized_aliases: set[str] = set()
    for line_number, logical_line in logical_lines:
        parts = logical_line.split(maxsplit=1)
        keyword = parts[0].upper()
        if _DOCKERFILE_KEYWORD_PATTERN.fullmatch(keyword) is None or len(parts) != 2 or not parts[1].strip():
            raise ValueError(f"Dockerfile 第 {line_number} 行不是规范非空指令")
        if keyword == "ONBUILD":
            raise ValueError("正式 Dockerfile 不得用 ONBUILD 隐藏后续 stage 指令")
        arguments = parts[1].strip()
        tokens = _dockerfile_tokens(arguments, comments=False)
        if not tokens:
            raise ValueError(f"Dockerfile 第 {line_number} 行缺少指令参数")
        if keyword == "FROM":
            _source, alias, _options = _dockerfile_from_parts(tokens)
            current_stage_index = 0 if current_stage_index is None else current_stage_index + 1
            current_stage_alias = alias
            if alias is not None:
                normalized_alias = alias.casefold()
                if normalized_alias in normalized_aliases:
                    raise ValueError(f"Dockerfile 第 {line_number} 行重复声明 stage alias")
                normalized_aliases.add(normalized_alias)
        instructions.append(
            DockerfileInstruction(
                keyword=keyword,
                arguments=arguments,
                tokens=tokens,
                line_number=line_number,
                stage_index=current_stage_index,
                stage_alias=current_stage_alias,
            )
        )
    return tuple(instructions)


def dockerfile_stage_declarations(
    instructions: Sequence[DockerfileInstruction],
) -> tuple[DockerfileStageDeclaration, ...]:
    """从逻辑指令形成保持 Docker stage 序号的声明序列。

    参数:
        instructions（Sequence[DockerfileInstruction]）表示已解析并绑定 stage 的逻辑指令。

    返回:
        tuple[DockerfileStageDeclaration, ...]: 按 Dockerfile 顺序排列的 stage 声明。

    异常:
        ValueError: ``FROM`` 指令缺少解析期 stage 身份时抛出。
    """

    declarations: list[DockerfileStageDeclaration] = []
    for instruction in instructions:
        if instruction.keyword != "FROM":
            continue
        if instruction.stage_index is None:
            raise ValueError("Dockerfile FROM 未绑定 stage 序号")
        source, alias, options = _dockerfile_from_parts(instruction.tokens)
        declarations.append(
            DockerfileStageDeclaration(
                index=instruction.stage_index,
                source=source,
                alias=alias,
                options=options,
                line_number=instruction.line_number,
            )
        )
    return tuple(declarations)


def parse_dockerfile_copy_instruction(instruction: DockerfileInstruction) -> DockerfileCopyInstruction:
    """严格解析一条 shell-form ``COPY`` 指令。

    参数:
        instruction（DockerfileInstruction）表示待解析的逻辑 ``COPY`` 指令。

    返回:
        DockerfileCopyInstruction: 已拆分来源、目标、stage 来源和所属 stage 的复制指令。

    异常:
        ValueError: 指令类型、JSON form、选项或 source/destination 闭集非法时抛出。
    """

    if instruction.keyword != "COPY":
        raise ValueError("只有 COPY 指令可以解析复制来源")
    if instruction.arguments.lstrip().startswith("["):
        raise ValueError("正式 Dockerfile 不支持 JSON COPY")
    remaining = list(instruction.tokens)
    from_stage: str | None = None
    options: list[tuple[str, str | None]] = []
    while remaining and remaining[0].startswith("--"):
        option = remaining.pop(0)
        if option == "--from":
            if not remaining or from_stage is not None:
                raise ValueError("Dockerfile COPY --from 必须且只能声明一次来源")
            from_stage = remaining.pop(0)
            if not from_stage or from_stage.startswith("--"):
                raise ValueError("Dockerfile COPY --from 来源不能为空")
            options.append(("from", from_stage))
            continue
        raw_name, separator, raw_value = option.removeprefix("--").partition("=")
        if _DOCKERFILE_COPY_OPTION_PATTERN.fullmatch(raw_name) is None:
            raise ValueError("Dockerfile COPY option 名称非法")
        value: str | None
        if separator:
            if not raw_value:
                raise ValueError("Dockerfile COPY option 值不能为空")
            value = raw_value
        elif raw_name in {"link", "parents"}:
            value = None
        else:
            raise ValueError("Dockerfile COPY option 必须使用可静态解析的形式")
        if raw_name == "from":
            if from_stage is not None:
                raise ValueError("Dockerfile COPY --from 必须且只能声明一次来源")
            from_stage = value
        options.append((raw_name, value))
    if len(remaining) < 2 or any(not value for value in remaining):
        raise ValueError("Dockerfile COPY 必须声明 source 与 destination")
    if from_stage == "":
        raise ValueError("Dockerfile COPY --from 来源不能为空")
    return DockerfileCopyInstruction(
        sources=tuple(remaining[:-1]),
        destination=remaining[-1],
        from_stage=from_stage,
        options=tuple(options),
        line_number=instruction.line_number,
        stage_index=instruction.stage_index,
        stage_alias=instruction.stage_alias,
    )


def dockerfile_run_tokens(instruction: DockerfileInstruction) -> tuple[str, ...]:
    """返回一条 shell-form ``RUN`` 的完整 token，不解释 ``#`` 注释。

    参数:
        instruction（DockerfileInstruction）表示待解析的逻辑 ``RUN`` 指令。

    返回:
        tuple[str, ...]: shell form 保留 ``#`` 的全部 token。

    异常:
        ValueError: 指令类型、执行形式或 shell token 不符合闭合语法时抛出。
    """

    if instruction.keyword != "RUN":
        raise ValueError("只有 RUN 指令可以解析执行 token")
    if instruction.arguments.lstrip().startswith("["):
        # 受管命令均依赖 shell 的 ``&&``、``if`` 或 BuildKit mount 语义。若把
        # JSON argv 与 shell token 当作等价，字符串 ``&&`` 会变成普通参数，校验
        # 虽通过但实际执行边界完全不同；正式配方因此只接受 shell form。
        raise ValueError("正式 Dockerfile 不支持 JSON RUN")
    tokens = _dockerfile_tokens(instruction.arguments, comments=False)
    if tokens.count("&&") != _unquoted_shell_and_if_operator_count(
        instruction.arguments
    ):
        raise ValueError("Dockerfile RUN 的 && 必须是未引用、未转义的 shell 控制符")
    return tokens


@lru_cache(maxsize=128)
def _unquoted_shell_and_if_operator_count(arguments: str) -> int:
    """统计 shell form 中真正作为控制符出现的未引用 ``&&``。

    ``shlex.split`` 会把裸 ``&&``、``"&&"`` 与 ``\\&\\&`` 都还原成同一个 token；后两者在
    ``/bin/sh`` 中只是普通参数。这里仅闭合当前正式配方使用的 AND-IF 控制符，不尝试实现完整
    shell parser，也不会拒绝引号内普通参数携带的标点。计数按完整原文有限复用；具有相同 token
    的不同引用或转义写法仍分别扫描，不能借用未引用控制符的检查结果。
    """

    count = 0
    quote: str | None = None
    index = 0
    while index < len(arguments):
        character = arguments[index]
        if quote == "'":
            if character == "'":
                quote = None
            index += 1
            continue
        if quote == '"':
            if character == '"':
                quote = None
                index += 1
                continue
            if character == "\\":
                index += 2
                continue
            index += 1
            continue
        if character in {"'", '"'}:
            quote = character
            index += 1
            continue
        if character == "\\":
            index += 2
            continue
        if arguments.startswith("&&", index):
            count += 1
            index += 2
            continue
        index += 1
    return count


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """构造无重复键 JSON object。

    参数:
        pairs（list[tuple[str, object]]）表示 JSON 解码器保留顺序的对象键值对。

    返回:
        dict[str, object]: 无重复键的普通字典。

    异常:
        ValueError: 任一层级出现重复键时抛出。
    """

    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"供应链清单包含重复键: {key}")
        result[key] = value
    return result


def load_supply_chain_lock(path: Path) -> SupplyChainLock:
    """严格读取供应链锁定清单。

    参数:
        path（Path）表示 UTF-8 JSON 清单路径。

    返回:
        SupplyChainLock: 已通过 Schema、闭集和字面格式校验的锁定值。

    异常:
        OSError: 清单不可读取时原样传播。
        ValueError: JSON、字段闭集、镜像、提交摘要或版本格式不合法时抛出。
    """

    try:
        document: object = json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=lambda value: (_ for _ in ()).throw(ValueError(f"供应链清单包含非标准 JSON 常量: {value}")),
        )
    except json.JSONDecodeError as exc:
        raise ValueError("供应链清单不是合法 UTF-8 JSON") from exc
    return parse_supply_chain_lock_document(document)


def _workflow_uses_references(text: str) -> tuple[str, ...]:
    """解析一个 workflow 文档中的全部 ``uses`` 标量。

    参数:
        text（str）表示完整 workflow YAML。

    返回:
        tuple[str, ...]: 按 YAML 节点遍历顺序保留的本地或外部引用。

    异常:
        ValueError: YAML 不是单文档、映射键重复或 ``uses`` 不是规范非空标量时抛出。
    """

    # CI 在安装开发依赖之前只需导出两个已校验的 JSON 锁定值；YAML 解析器仅在
    # 完整消费者检查时加载，避免导出动作反向依赖整套治理依赖。
    import yaml
    from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

    try:
        documents = tuple(yaml.compose_all(text, Loader=yaml.BaseLoader))
    except yaml.YAMLError as exc:
        raise ValueError("workflow 不是合法 YAML") from exc
    if len(documents) != 1 or documents[0] is None:
        raise ValueError("workflow 必须包含唯一非空 YAML 文档")

    references: list[str] = []
    visited: set[int] = set()

    def visit(node: Node) -> None:
        """遍历 YAML 节点并收集映射中的 ``uses`` 字段。

        参数:
            node（Node）表示当前待检查的标量、序列或映射节点。
        """

        node_identity = id(node)
        if node_identity in visited:
            return
        visited.add(node_identity)
        if isinstance(node, MappingNode):
            keys: set[str] = set()
            for key_node, value_node in node.value:
                if not isinstance(key_node, ScalarNode) or not key_node.value:
                    raise ValueError("workflow 映射键必须是非空标量")
                key = key_node.value
                if key in keys:
                    raise ValueError("workflow 映射键不得重复")
                keys.add(key)
                if key == "uses":
                    if (
                        not isinstance(value_node, ScalarNode)
                        or not value_node.value
                        or value_node.value != value_node.value.strip()
                    ):
                        raise ValueError("workflow uses 必须是规范非空标量")
                    references.append(value_node.value)
                visit(value_node)
            return
        if isinstance(node, SequenceNode):
            for value_node in node.value:
                visit(value_node)
            return
        if not isinstance(node, ScalarNode):
            raise ValueError("workflow 包含不受支持的 YAML 节点")

    visit(documents[0])
    return tuple(references)


def find_supply_chain_failures(
    lock: SupplyChainLock,
    *,
    root: Path = REPOSITORY_ROOT,
) -> tuple[str, ...]:
    """比较供应链清单与 Dockerfile、workflow 的真实消费者。

    参数:
        lock（SupplyChainLock）表示已严格解析的统一锁定值。
        root（Path）表示待审计仓库根；测试可注入隔离根。

    返回:
        tuple[str, ...]: 稳定排序的脱敏漂移原因；空元组表示全部消费者一致。

    异常:
        OSError: 消费者文件不可读取时原样传播。
        ValueError: 消费者不是受支持的 UTF-8 文本时由读取入口抛出。
    """

    failures: list[str] = []

    image_specs = deployment_image_specs_by_role()
    dockerfiles = {
        role: read_required_repository_text_file(
            root,
            Path(image_spec.dockerfile),
        )
        for role, image_spec in image_specs.items()
    }
    parsed_dockerfiles: dict[str, tuple[DockerfileInstruction, ...]] = {}
    for role, dockerfile in dockerfiles.items():
        if re.search(r"(?mi)^[ \t]*#[ \t]*syntax[ \t]*=", dockerfile) is not None:
            failures.append(
                f"{role} Dockerfile 不得绕过锁定 BuildKit 加载远程 frontend"
            )
        try:
            instructions = parse_dockerfile_instructions(dockerfile)
        except ValueError:
            failures.append(f"{role} Dockerfile 逻辑指令结构非法")
            continue
        parsed_dockerfiles[role] = instructions
        image_spec = image_specs[role]
        target_declarations = tuple(
            declaration
            for declaration in dockerfile_stage_declarations(instructions)
            if declaration.alias is not None and declaration.alias.casefold() == image_spec.build_target.casefold()
        )
        if len(target_declarations) != 1:
            failures.append(f"{role} Dockerfile target 与部署镜像目录不一致")
    for image_spec in image_specs.values():
        if not image_spec.external_base_images:
            continue
        if image_spec.role not in parsed_dockerfiles:
            continue
        dockerfile = dockerfiles[image_spec.role]
        expected_arguments = {binding.build_argument for binding in image_spec.external_base_images}
        if external_docker_image_arguments(dockerfile) != expected_arguments:
            failures.append(f"{image_spec.role} Dockerfile 外部镜像参数与部署镜像目录不一致")

    for image_spec in image_specs.values():
        if not image_spec.source_tools:
            continue
        source_instructions = parsed_dockerfiles.get(image_spec.role)
        if source_instructions is None:
            continue
        run_tokens = tuple(
            token
            for instruction in source_instructions
            if instruction.keyword == "RUN"
            for token in dockerfile_run_tokens(instruction)
        )
        for binding in image_spec.source_tools:
            argument_declarations = tuple(
                instruction
                for instruction in source_instructions
                if instruction.keyword == "ARG" and instruction.tokens == (binding.build_argument,)
            )
            if len(argument_declarations) != 1 or run_tokens.count(binding.docker_reference) != 1:
                failures.append(f"{image_spec.role} Dockerfile 源码工具参数与供应链绑定不一致")

    workflow_root = root / GITHUB_WORKFLOW_ROOT
    workflow_paths = tuple(
        sorted(
            (path.relative_to(root) for path in workflow_root.iterdir() if path.suffix.casefold() in {".yml", ".yaml"}),
            key=Path.as_posix,
        )
    )
    actual_actions: dict[str, set[str]] = {}
    for workflow_path in workflow_paths:
        workflow = read_required_repository_text_file(root, workflow_path)
        try:
            references = _workflow_uses_references(workflow)
        except ValueError:
            failures.append(f"{workflow_path.as_posix()} YAML 或 uses 结构非法")
            continue
        for reference in references:
            if reference.startswith("./"):
                local_path = PurePosixPath(reference[2:])
                if (
                    not local_path.parts
                    or local_path.as_posix() != reference[2:]
                    or any(
                        part in {"", ".", ".."} or _LOCAL_REFERENCE_COMPONENT_PATTERN.fullmatch(part) is None
                        for part in local_path.parts
                    )
                ):
                    failures.append(f"{workflow_path.as_posix()} 本地 uses 引用非法")
                continue
            pinned_action = parse_pinned_github_action_reference(reference)
            if pinned_action is None:
                failures.append(f"{workflow_path.as_posix()} 外部 uses 引用必须固定完整提交")
                continue
            action_name, action_commit = pinned_action
            actual_actions.setdefault(action_name, set()).add(action_commit)
    if set(actual_actions) != set(lock.github_actions):
        failures.append("GitHub Actions 消费者集合与供应链清单不一致")
    else:
        for name, expected_commit in lock.github_actions.items():
            if actual_actions[name] != {expected_commit}:
                failures.append(f"GitHub Action {name} 提交锁定值漂移")

    return tuple(failures)


def external_docker_image_arguments(text: str) -> set[str]:
    """从 Docker stage 提取外部镜像构建参数。

    参数:
        text（str）表示完整 Dockerfile。

    返回:
        set[str]: 首次引用且不是先前 stage 的 ``${ARG}`` 名称集合；出现字面镜像时
            返回不可与合法参数名相等的标记，使调用方失败关闭。
    """

    instructions = parse_dockerfile_instructions(text)
    stages: set[str] = set()
    global_arguments: set[str] = set()
    arguments: set[str] = set()
    for instruction in instructions:
        if (
            instruction.keyword == "ARG"
            and instruction.stage_index is None
            and len(instruction.tokens) == 1
            and "=" not in instruction.tokens[0]
        ):
            global_arguments.add(instruction.tokens[0])
            continue
        if instruction.keyword != "FROM":
            continue
        source, alias, _options = _dockerfile_from_parts(instruction.tokens)
        if source.casefold() not in stages and source.casefold() != "scratch":
            match = re.fullmatch(r"\$\{(?P<name>[A-Z][A-Z0-9_]*)\}", source)
            arguments.add(
                match.group("name")
                if match is not None and match.group("name") in global_arguments
                else f"<literal:{source}>"
            )
        if alias is not None:
            stages.add(alias.casefold())
    return arguments


def main(argv: Sequence[str] | None = None) -> int:
    """检查供应链锁定值及消费者一致性。

    参数:
        argv（Sequence[str] | None）表示测试可注入参数；为空时读取进程参数。

    返回:
        int: 检查成功返回 ``0``；输入或漂移失败返回 ``1``。
    """

    parser = argparse.ArgumentParser(description="检查统一供应链锁定值及其消费者")
    parser.add_argument("--check", action="store_true", required=True)
    parser.parse_args(argv)
    try:
        lock = load_supply_chain_lock(REPOSITORY_ROOT / SUPPLY_CHAIN_LOCK_PATH)
    except (OSError, ValueError) as exc:
        print_fail("供应链锁定清单")
        print_detail(str(exc))
        return 1
    try:
        failures = find_supply_chain_failures(lock)
    except (OSError, ValueError) as exc:
        print_fail("供应链消费者")
        print_detail(str(exc))
        return 1
    if failures:
        print_fail("供应链锁定值漂移")
        for failure in failures:
            print_detail(failure)
        return 1
    print_pass("供应链锁定值无漂移")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
