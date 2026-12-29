"""pytest 异步后端、测试类别与平台安全 fixture 配置。

测试不向进程环境隐式注入任何认证材料。需要 ``Settings`` 的用例必须通过
``tests.settings_test_support`` 显式构造四类互异的合成 Secret，防止环境残留掩盖配置缺失或方向复用。
"""

import os
import re
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

pytest_plugins = ("tests.postgres_test_support", "tests.resource_selection")

ROOT = Path(__file__).resolve().parents[1]

_EXECUTION_CATEGORY_MARKERS = frozenset(("contract", "security", "integration", "unit"))
_UNSAFE_NODE_ID_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "ai_token_shape",
        re.compile(r"(?<![A-Za-z0-9_-])aiat_[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])"),
    ),
    (
        "authorization_header_shape",
        re.compile(r"authorization\s*:\s*bearer\s+", re.IGNORECASE),
    ),
)


@pytest.fixture
def anyio_backend() -> str:
    """异步用例与产品任务、连接池共用 asyncio，不按宿主安装的其他后端重复执行。"""
    return "asyncio"


def pytest_sessionstart(session: pytest.Session) -> None:
    """JUnit 按父节点的生命周期计时。子用例耗时仍供 pytest 的慢阶段报告使用。"""
    from _pytest.junitxml import xml_key

    writer = session.config.stash.get(xml_key, None)
    if writer is None:
        return
    record_duration = writer.update_testcase_duration

    def record_phase(report: pytest.TestReport) -> None:
        if not isinstance(report, pytest.SubtestReport):
            record_duration(report)

    patch = pytest.MonkeyPatch()
    patch.setattr(writer, "update_testcase_duration", record_phase)
    session.config.add_cleanup(patch.undo)


@pytest.fixture
def symlink_path() -> Callable[..., None]:
    """创建真实链接，目标类型默认推断；仅 Windows 缺少链接权限时跳过，其他错误照常失败。"""
    def create(path: Path, target: Path, *, target_is_directory: bool | None = None) -> None:
        if target_is_directory is None:
            target_is_directory = (path.parent / target).is_dir()
        try:
            path.symlink_to(target, target_is_directory=target_is_directory)
        except OSError as error:
            if os.name == "nt" and getattr(error, "winerror", None) == 1314:
                pytest.skip("Windows 测试进程没有创建符号链接的权限")
            raise

    return create


def _unsafe_node_id_category_counts(node_ids: Iterator[str]) -> dict[str, int]:
    """汇总 pytest 节点 ID 中的敏感形态，不保留或回显节点原文。

    参数:
        node_ids（Iterator[str]）表示本轮已经收集的 pytest 节点标识迭代器。

    返回:
        dict[str, int]: 以敏感形态类别为键、命中节点数为值的非零计数；安全时返回空字典。

    安全:
        返回值只包含固定类别和数量。调用方不得把命中节点原文写入异常、JUnit 或其他证据。
    """

    counts: Counter[str] = Counter()
    for node_id in node_ids:
        for category, pattern in _UNSAFE_NODE_ID_PATTERNS:
            if pattern.search(node_id) is not None:
                counts[category] += 1
    return dict(sorted(counts.items()))


def _assign_test_category(item: pytest.Item, path_categories: dict[Path, str]) -> None:
    """保留节点的显式类别，没有声明时才按 tests 首级目录补标。

    仓库父目录与测试更深子目录不参与分类；unit 及未声明类别的目录保留显式 marker 覆盖。

    参数:
        item（pytest.Item）表示 pytest 收集到的测试项；其路径和 marker 决定唯一执行类别。
        path_categories（dict[Path, str]）表示本次收集独占的目录分类缓存；不保存单项 marker 裁决。

    异常:
        pytest.UsageError: 一个测试声明多个执行类别，或与 ``contract/security/integration`` 目录冲突时
        抛出。
    """

    path_category = path_categories.get(item.path)
    if path_category is None:
        path = item.path.resolve()
        try:
            relative_parts = path.relative_to(ROOT / "tests").parts
        except ValueError:
            relative_parts = ()
        path_category = (
            relative_parts[0]
            if len(relative_parts) > 1 and relative_parts[0] in _EXECUTION_CATEGORY_MARKERS
            else "unit"
        )
        path_categories[item.path] = path_category

    explicit_categories = _EXECUTION_CATEGORY_MARKERS.intersection(marker.name for marker in item.iter_markers())
    if len(explicit_categories) > 1:
        raise pytest.UsageError("pytest 节点不得声明多个执行类别 marker")
    if explicit_categories:
        if path_category != "unit" and path_category not in explicit_categories:
            raise pytest.UsageError("pytest 执行类别 marker 与测试目录冲突")
    else:
        item.add_marker(getattr(pytest.mark, path_category))


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """先阻断敏感节点名，再注入供本地与 CI 共用的互斥类别。

    参数:
        items（list[pytest.Item]）表示 pytest 本轮完成收集、尚未执行或写入 JUnit 的测试节点。

    异常:
        pytest.UsageError: 任一参数化节点 ID 含 token 或认证 Header 形态时，在证据生成前失败关闭；
        异常只报告固定类别计数，不回显节点原文。
    """

    unsafe_counts = _unsafe_node_id_category_counts(iter(item.nodeid for item in items))
    if unsafe_counts:
        summary = "、".join(f"{category}={count}" for category, count in unsafe_counts.items())
        raise pytest.UsageError(f"pytest 节点 ID 含敏感形态，已在证据生成前阻断：{summary}")

    # 参数化节点共享源码路径，但显式 marker 属于单项；缓存随本轮收集释放，不能跨根目录复用。
    path_categories: dict[Path, str] = {}
    for item in items:
        _assign_test_category(item, path_categories)


@pytest.fixture
def prevalidated_windows_private_acl(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """隔离非 ACL 文件消费测试中的 Windows 权限查询。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示只在当前用例内替换私密文件读取模块的 ACL 校验引用。

    产出:
        POSIX 使用真实权限校验；Windows 仅替代与断言目标无关的 DACL 查询，文件准备仍由各用例负责。

    边界:
        本 fixture 仅供显式声明依赖的非 ACL 文件消费测试使用。真实 DACL 查询、继承
        阻断和 Everyone 负向语义继续由 ``test_windows_acl.py`` 的 Windows 集成组执行。
    """

    if os.name == "nt":
        import app.filesystem.private_files as private_files

        def accept_prevalidated_acl(_path: Path) -> None:
            """略过不属于当前断言目标的 Windows DACL 查询。

            参数:
                _path（Path）表示当前文件消费路径；本回调不读取或修改文件。
            """

        monkeypatch.setattr(private_files, "validate_windows_private_file_acl", accept_prevalidated_acl)
    yield
