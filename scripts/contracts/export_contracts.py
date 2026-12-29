"""导出可独立消费的契约快照。

依据域模型和工具注册表生成快照，在本地或 CI 中写入或校验 ``contracts/``。
工作台的 OpenAPI 由路由同步脚本单独生成，运行时不依赖导出文档。
"""

from __future__ import annotations

import argparse
import errno
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from pydantic import BaseModel

from agent_contracts.runtime.tool_management import TOOL_CATALOG_RELATIVE_PATH
from app.application.tools.management_models import (
    ToolCatalogDocument,
    ToolDescriptionDocument,
    ToolDiffDocument,
    ToolInstanceSnapshot,
    ToolStatusDocument,
    ToolValidationDocument,
)
from app.composition.tool_catalog import supported_tool_catalog
from app.schemas.attachments import AttachmentCreate, AttachmentData
from app.schemas.capabilities import CapabilityCatalogData, CapabilityItem, CapabilityLimitation
from app.schemas.context import TrustedContext
from app.schemas.conversation import (
    ConversationCitationsData,
    ConversationCreateData,
    ConversationDeleteData,
    ConversationDetailData,
    ConversationListData,
    ConversationMessageCreate,
    ConversationMessageData,
    ConversationMessageDisplay,
    ConversationMessageHistoryItem,
    ConversationSummaryData,
    DisplayAction,
    DisplayCard,
    MessageRefSummary,
)
from app.schemas.health import HealthData
from app.schemas.material_readiness import MaterialReadinessRegistry
from app.schemas.message_knowledge import ConversationMessageKnowledge
from app.schemas.response import ErrorEnvelope, ErrorObject
from app.schemas.task_stream import TaskAnswerStreamError, TaskAnswerStreamEvent
from app.schemas.tasks import (
    TaskContinuationData,
    TaskContinue,
    TaskControl,
    TaskCreate,
    TaskEventData,
    TaskEventsData,
    TaskListData,
    TaskProgressData,
    TaskProgressEventData,
    TaskResultData,
    TaskRoundData,
    TaskSummaryData,
    ToolResultPage,
    ToolResultRead,
)
from app.schemas.window import ConversationCreateRequest
from scripts.common.console import print_detail, print_fail, print_pass
from scripts.common.file_identity import is_filesystem_link_or_reparse_point
from scripts.common.generated_documents import GENERATED_CONTRACT_ROOT
from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.common.repository_outputs import (
    read_repository_text_file,
    validate_repository_output_path,
    write_repository_text_files,
)

ROOT: Final[Path] = REPOSITORY_ROOT
CONTRACT_ROOT: Final[Path] = GENERATED_CONTRACT_ROOT
CONTRACT_README_PATH: Final[Path] = CONTRACT_ROOT / "README.md"
HANDWRITTEN_CONTRACT_PATHS: Final[frozenset[Path]] = frozenset({CONTRACT_README_PATH})


@dataclass(frozen=True)
class SchemaGroup:
    """把一个公共 Schema 目录直接绑定到其 Pydantic 模型闭集。

    字段:
        group_key（str）表示 ``contracts/schemas`` 下的直接子目录名。
        models（tuple[type[BaseModel], ...]）表示该目录负责导出的模型闭集；文件名由模型类名统一派生。
    """

    group_key: str
    models: tuple[type[BaseModel], ...]

    @property
    def directory(self) -> Path:
        """返回该 Schema 分组在 ``contracts/schemas`` 下的唯一生成目录（Path）。"""

        return Path("contracts/schemas") / self.group_key

    @property
    def schemas(self) -> dict[str, type[BaseModel]]:
        """返回由模型类名机械派生文件名的 Schema 映射（dict[str, type[BaseModel]]）。"""

        return {public_schema_filename(model): model for model in self.models}


_GROUP_KEY_PATTERN: Final[re.Pattern[str]] = re.compile(r"[a-z][a-z0-9_]*")
_CAMEL_BOUNDARY_PATTERN: Final[tuple[re.Pattern[str], re.Pattern[str]]] = (
    re.compile(r"(.)([A-Z][a-z]+)"),
    re.compile(r"([a-z0-9])([A-Z])"),
)


def public_schema_filename(model: type[BaseModel]) -> str:
    """从 Pydantic 模型类名派生唯一 snake_case Schema 文件名。

    参数:
        model（type[BaseModel]）表示公共 Schema 的权威 Pydantic 模型。

    返回:
        str: 形如 ``conversation_message_data.schema.json`` 的简单文件名。
    """

    snake_name = _CAMEL_BOUNDARY_PATTERN[0].sub(r"\1_\2", model.__name__)
    snake_name = _CAMEL_BOUNDARY_PATTERN[1].sub(r"\1_\2", snake_name).lower()
    return f"{snake_name}.schema.json"


def validate_public_schema_groups(groups: tuple[SchemaGroup, ...]) -> None:
    """验证公共 Schema 分组、模型和派生输出路径形成无重复闭集。

    参数:
        groups（tuple[SchemaGroup, ...]）表示导出器实际消费的分组绑定。

    异常:
        ValueError: 分组为空、目录名非法、模型重复或派生文件路径冲突时抛出。
    """

    failures: list[str] = []
    group_keys: set[str] = set()
    model_owners: dict[type[BaseModel], str] = {}
    path_owners: dict[Path, type[BaseModel]] = {}
    for group in groups:
        if _GROUP_KEY_PATTERN.fullmatch(group.group_key) is None:
            failures.append(f"{group.group_key!r} 分组目录名非法")
        if group.group_key in group_keys:
            failures.append(f"{group.group_key!r} 分组目录重复")
        group_keys.add(group.group_key)
        if not group.models:
            failures.append(f"{group.group_key!r} 分组不得为空")
        for model in group.models:
            previous_group = model_owners.get(model)
            if previous_group is not None:
                failures.append(f"{model.__name__} 同时归属 {previous_group!r} 和 {group.group_key!r}")
            model_owners[model] = group.group_key
            path = group.directory / public_schema_filename(model)
            previous_model = path_owners.get(path)
            if previous_model is not None:
                failures.append(f"{path.as_posix()} 同时由 {previous_model.__name__} 和 {model.__name__} 生成")
            path_owners[path] = model
    if failures:
        raise ValueError("公共 Schema 分组绑定无效: " + "; ".join(failures))


PUBLIC_SCHEMA_GROUPS: Final[tuple[SchemaGroup, ...]] = (
    SchemaGroup(
        group_key="capabilities",
        models=(CapabilityCatalogData, CapabilityItem, CapabilityLimitation),
    ),
    SchemaGroup(group_key="context", models=(TrustedContext,)),
    SchemaGroup(
        group_key="conversation",
        models=(
            AttachmentCreate,
            AttachmentData,
            ConversationCitationsData,
            ConversationCreateData,
            ConversationDeleteData,
            ConversationDetailData,
            ConversationListData,
            ConversationMessageCreate,
            ConversationMessageKnowledge,
            ConversationMessageData,
            ConversationMessageHistoryItem,
            ConversationMessageDisplay,
            ConversationSummaryData,
            DisplayAction,
            DisplayCard,
            MessageRefSummary,
        ),
    ),
    SchemaGroup(
        "tasks",
        (TaskCreate, TaskControl, TaskContinue, TaskContinuationData, TaskSummaryData, TaskResultData, TaskRoundData,
         TaskEventData, TaskEventsData, TaskListData, TaskProgressData, TaskProgressEventData,
         TaskAnswerStreamEvent, TaskAnswerStreamError, ToolResultRead, ToolResultPage),
    ),
    SchemaGroup(group_key="readiness", models=(MaterialReadinessRegistry,)),
    SchemaGroup(
        group_key="runtime",
        models=(
            ErrorEnvelope,
            ErrorObject,
            HealthData,
        ),
    ),
    SchemaGroup(group_key="window", models=(ConversationCreateRequest,)),
)

validate_public_schema_groups(PUBLIC_SCHEMA_GROUPS)


def stable_json(data: object) -> str:
    """把对象序列化为稳定 JSON 文本。

    参数:
        data（object）表示可 JSON 序列化的 Python 对象。

    返回:
        str: 带排序键和结尾换行的 UTF-8 JSON 文本。
    """

    return (
        json.dumps(
            data,
            allow_nan=False,
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )


def build_contracts() -> dict[Path, str]:
    """生成平台数据模型及可用工具目录的快照。

    返回:
        dict[Path, str]: 相对仓库根目录的目标路径到文件内容的映射。
    """
    tool_schemas: dict[Path, type[BaseModel]] = {
        Path("contracts/tools/management/schemas") / public_schema_filename(model): model for model in (
            ToolCatalogDocument, ToolDescriptionDocument, ToolValidationDocument,
            ToolStatusDocument, ToolDiffDocument, ToolInstanceSnapshot,
        )
    }
    contracts: dict[Path, str] = {
        Path(TOOL_CATALOG_RELATIVE_PATH): stable_json(supported_tool_catalog().document()),
    }
    for group in PUBLIC_SCHEMA_GROUPS:
        for filename, model in group.schemas.items():
            contracts[group.directory / filename] = stable_json(model.model_json_schema())
    for relative_path, model in tool_schemas.items():
        contracts[relative_path] = stable_json(model.model_json_schema())
    return contracts


def write_contracts(contracts: dict[Path, str]) -> None:
    """以进程内可恢复事务发布完整契约文件闭集。

    参数:
        contracts（dict[Path, str]）表示相对仓库根目录的目标路径到文件内容的映射。

    副作用:
        先只读冻结当前 stale 文件，再预物化全部新内容与回滚副本；同一事务完成预期文件替换和
        stale 删除后，才清理不再承载文件的空目录。
    """

    expected_paths = set(contracts)
    stale_paths = _freeze_unexpected_generated_file_paths(expected_paths)
    ordered_outputs = tuple(sorted(contracts.items(), key=lambda item: item[0].as_posix()))
    write_repository_text_files(
        ROOT,
        ordered_outputs,
        remove_paths=stale_paths,
    )
    _remove_empty_contract_directories()


def check_contracts(contracts: dict[Path, str]) -> list[str]:
    """检查契约快照是否与当前 Schema 一致。

    参数:
        contracts（dict[Path, str]）表示当前代码生成的契约快照。

    返回:
        list[str]: 不一致或缺失的契约文件路径列表。
    """

    failures: list[str] = []
    for relative_path, expected in contracts.items():
        try:
            actual = read_repository_text_file(ROOT, relative_path)
        except (OSError, ValueError) as exc:
            failures.append(f"{relative_path} 路径不安全: {exc}")
            continue
        if actual is None:
            failures.append(f"{relative_path} 缺失")
            continue
        if actual != expected:
            failures.append(f"{relative_path} 与当前 Schema 不一致")
    failures.extend(find_unexpected_generated_files(set(contracts)))
    return failures


def find_unexpected_generated_files(expected_paths: set[Path]) -> list[str]:
    """查找契约根中未登记、非普通或经链接访问的文件。

    参数:
        expected_paths（set[Path]）表示当前代码生成的契约文件相对路径集合。

    返回:
        list[str]: 契约根中不属于当前生成集合或唯一手写入口的文件说明。
    """

    try:
        stale_paths = _freeze_unexpected_generated_file_paths(expected_paths)
    except FileNotFoundError:
        return [f"{CONTRACT_README_PATH} 缺失"]
    except (OSError, ValueError) as exc:
        return [f"{CONTRACT_ROOT} 契约根或 README 不安全: {exc}"]
    return [f"{relative_path} 不属于当前生成契约集合" for relative_path in stale_paths]


def remove_unexpected_generated_files(expected_paths: set[Path]) -> None:
    """以可恢复删除事务清理契约根中未登记的派生文件与空目录。

    参数:
        expected_paths（set[Path]）表示当前代码生成的契约文件相对路径集合。

    副作用:
        先只读冻结 stale 文件并为每项保留回滚副本；全部删除成功后才清理空目录，且不会删除
        契约根本身。

    异常:
        FileNotFoundError: 手写契约入口在清理开始前缺失，或待删除节点在安全复核时消失。
        ValueError: 契约根、README、目录父链或待删除节点含链接、类型异常、越界或身份漂移。
        OSError: 契约树枚举、元数据读取、文件删除或非空以外的目录删除失败时原样传播。
    """

    stale_paths = _freeze_unexpected_generated_file_paths(expected_paths)
    if stale_paths:
        write_repository_text_files(
            ROOT,
            (),
            remove_paths=stale_paths,
        )
    _remove_empty_contract_directories()


def _freeze_unexpected_generated_file_paths(expected_paths: set[Path]) -> tuple[Path, ...]:
    """只读扫描契约树并冻结本轮闭集事务必须删除的 stale 文件路径。

    参数:
        expected_paths（set[Path]）表示当前生成器拥有的全部预期文件相对路径。

    返回:
        tuple[Path, ...]: 稳定排序且不含唯一手写 README 的仓库相对 stale 文件路径。

    异常:
        FileNotFoundError: 手写契约入口缺失，或扫描期间现存节点消失。
        ValueError: 契约根、README 或树内任一节点含链接、特殊类型或越界身份。
        OSError: 契约树枚举或元数据读取失败时原样传播。
    """

    allowed_paths = expected_paths | set(HANDWRITTEN_CONTRACT_PATHS)
    contract_root = ROOT / CONTRACT_ROOT
    validate_repository_output_path(
        ROOT,
        CONTRACT_README_PATH,
        require_existing=True,
    )
    if not contract_root.is_dir() or is_filesystem_link_or_reparse_point(contract_root):
        raise ValueError("contracts 契约根必须是无链接目录")
    paths = _scan_contract_tree_without_links(contract_root)
    return tuple(
        relative_path
        for path in paths
        if path.is_file() and (relative_path := path.relative_to(ROOT)) not in allowed_paths
    )


def _remove_empty_contract_directories() -> None:
    """在文件闭集事务成功后清理不再承载任何文件的契约子目录。

    副作用:
        从最深层开始删除空目录；契约根及仍含文件的目录保持不变。

    异常:
        ValueError: 目录在清理前变成链接、越界或其他不可信身份。
        OSError: 契约树枚举或非空以外的目录删除失败时原样传播。
    """

    contract_root = ROOT / CONTRACT_ROOT
    paths = _scan_contract_tree_without_links(contract_root)
    directories = sorted(
        (path for path in paths if path.is_dir()),
        key=lambda path: len(path.parts),
        reverse=True,
    )
    for directory in directories:
        if is_filesystem_link_or_reparse_point(directory) or not directory.resolve(strict=True).is_relative_to(
            contract_root.resolve(strict=True)
        ):
            raise ValueError(f"契约目录清理前身份异常: {directory.relative_to(ROOT)}")
        try:
            directory.rmdir()
        except OSError as exc:
            if exc.errno not in {errno.EEXIST, errno.ENOTEMPTY}:
                raise


def _scan_contract_tree_without_links(contract_root: Path) -> tuple[Path, ...]:
    """以不跟随链接的方式读取契约树完整闭包。

    参数:
        contract_root（Path）表示已经验证的真实契约根目录。

    返回:
        tuple[Path, ...]: 稳定排序的全部真实子目录和单链接普通文件。

    异常:
        ValueError: 任一节点是链接、reparse point、硬链接或特殊文件。
        OSError: 目录枚举或元数据读取失败时原样传播。
    """

    discovered: list[Path] = []
    pending = [contract_root]
    while pending:
        directory = pending.pop()
        with os.scandir(directory) as iterator:
            entries = sorted(iterator, key=lambda entry: entry.name)
        child_directories: list[Path] = []
        for entry in entries:
            path = Path(entry.path)
            relative_path = path.relative_to(ROOT)
            if is_filesystem_link_or_reparse_point(path):
                raise ValueError(f"契约根不得包含链接: {relative_path}")
            status = os.lstat(path)
            if entry.is_dir(follow_symlinks=False):
                discovered.append(path)
                child_directories.append(path)
            elif entry.is_file(follow_symlinks=False) and stat.S_ISREG(status.st_mode) and status.st_nlink == 1:
                discovered.append(path)
            else:
                raise ValueError(f"契约根只允许真实目录和单链接普通文件: {relative_path}")
        pending.extend(reversed(child_directories))
    return tuple(sorted(discovered))


def parse_args() -> argparse.Namespace:
    """解析命令行参数。

    返回:
        argparse.Namespace: 命令行选项命名空间，`write` 表示写入契约快照，`check` 表示校验契约快照。
    """

    parser = argparse.ArgumentParser(description="导出或校验契约快照")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true", help="写入 contracts 快照")
    mode.add_argument("--check", action="store_true", help="校验 contracts 快照")
    return parser.parse_args()


def main() -> int:
    """执行契约导出命令。

    返回:
        int: 写入或校验成功返回 `0`；校验失败返回 `1`。

    副作用:
        ``--write`` 模式以进程内可恢复事务发布当前生成契约并删除未登记派生文件，成功后清理
        空目录；该多目录协议不宣称是单个文件系统原子操作。两种模式都会向标准输出写入结果明细。
    """

    args = parse_args()
    contracts = build_contracts()
    if args.write:
        write_contracts(contracts)
        print_pass("契约快照已导出")
        return 0
    failures = check_contracts(contracts)
    if failures:
        print_fail("契约快照")
        for failure in failures:
            print_detail(failure)
        return 1
    print_pass("契约快照一致")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
