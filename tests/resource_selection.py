"""按真实资源依赖选择本地测试；覆盖率开关不决定是否要求 PostgreSQL。"""

import hashlib
import json
from collections.abc import Generator, Iterable, Sequence
from pathlib import Path
from typing import Literal, Protocol

import pytest


class _Worker(Protocol):
    """xdist 通过退出回执交付状态和资源分类。"""

    config: pytest.Config
    workerinput: dict[str, object]
    workeroutput: dict[str, object]


def _collection_digest(ids: Iterable[str]) -> str:
    """以原始节点名核对两个进程的分工，省去再次传输完整清单。"""
    return hashlib.sha256("\0".join(sorted(ids)).encode("utf-8")).hexdigest()


def postgres_resource_scope(
    fixtures: list[str], *, database_required: bool, cluster_required: bool,
) -> Literal["database", "exclusive_cluster"] | None:
    """静态依赖闭包和动态声明明确区分数据库与物理集群，不从名称或路径猜测。"""
    database = database_required or bool({"postgres_test_binding", "pg18"}.intersection(fixtures))
    cluster = cluster_required or "postgres_exclusive_cluster_binding" in fixtures
    if database and cluster:
        raise pytest.UsageError("同一测试不能混用数据库级与独占 PostgreSQL 集群夹具")
    return "exclusive_cluster" if cluster else "database" if database else None


def pytest_addoption(parser: pytest.Parser) -> None:
    """显式选择资源范围；CI 特权阶段与普通阶段互补。"""
    group = parser.getgroup("local-resources")
    group.addoption("--local-test-resources", choices=("all", "portable", "ci-root", "ci-user"), default="all")
    group.addoption("--local-test-resource-report", type=Path)


def pytest_configure(config: pytest.Config) -> None:
    """显式资源选择或报告请求按会话记录状态。"""
    config.pluginmanager.register(_ResourceEvidence(config), "local-resource-evidence")


class _ResourceEvidence:
    """显式排除与执行失败分别记账，未执行节点须核对对应资源环境的实际结果。"""

    def __init__(self, config: pytest.Config) -> None:
        self._profile = config.getoption("--local-test-resources")
        self._path = config.getoption("--local-test-resource-report")
        self._selected: set[str] = set()
        self._excluded: list[str] = []
        self._postgres_resources: dict[str, list[str]] = {"database": [], "exclusive_cluster": []}
        self._outcomes: dict[str, str] = {}
        self._worker_output = getattr(config, "workeroutput", None)
        self._worker_failed = False
        self._ci_resource_workers = self._profile == "ci-user" and config.getoption("dist", default=None) == "each"
        self._ci_collections: dict[bool, tuple[int, str]] = {}
        self._postgres_only: bool | None = getattr(config, "workerinput", {}).get("lyraflock_postgres_only")

    @pytest.hookimpl(optionalhook=True)
    def pytest_configure_node(self, node: _Worker) -> None:
        """CI 两个命名进程分别执行有、无 PostgreSQL 依赖的普通用例。"""
        if self._ci_resource_workers:
            worker = node.workerinput["workerid"]
            if node.workerinput["workercount"] != 2 or worker not in ("main", "portable"):
                raise pytest.UsageError("ci-user 的 each 调度需要 main 和 portable 两个 worker")
            node.workerinput["lyraflock_postgres_only"] = worker == "main"

    @pytest.hookimpl(optionalhook=True)
    def pytest_xdist_node_collection_finished(self, node: _Worker, ids: Sequence[str]) -> None:
        """调度器已收到各 worker 的最终节点清单，控制进程直接复用。"""
        if self._path is not None or self._ci_resource_workers:
            self._selected.update(ids)
        if self._ci_resource_workers:
            self._ci_collections[node.workerinput["workerid"] == "main"] = len(ids), _collection_digest(ids)

    @pytest.hookimpl(wrapper=True)
    def pytest_runtestloop(self, session: pytest.Session) -> Generator[None, bool, bool]:
        """各资源分组可以为空；控制端以全部 worker 收集节点的并集计算本轮总数。"""
        handled = yield
        if self._ci_resource_workers:
            session.testscollected = len(self._selected)
        return handled

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node: _Worker, error: object) -> None:
        """异常退出可能没有回执。正常退出时合并 worker 的数据库分类与排除项。"""
        if error is not None:
            self._worker_failed = True
            return
        status = node.workeroutput.get("exitstatus")
        empty_shard = False
        if self._ci_resource_workers:
            postgres = node.workerinput["workerid"] == "main"
            own, peer = self._ci_collections.get(postgres), self._ci_collections.get(not postgres)
            empty_shard = own is not None and own[0] == 0 and status == pytest.ExitCode.NO_TESTS_COLLECTED
            if peer is None or node.workeroutput.get("lyraflock_peer_collection") != peer[1]:
                self._worker_failed = True
                node.config.hook.pytest_collectreport(report=pytest.CollectReport(
                    nodeid=str(node.workerinput["workerid"]), outcome="failed", result=[],
                    longrepr="CI 资源分组交给另一 worker 的节点与其实际收集清单不一致",
                ))
        self._worker_failed |= status != pytest.ExitCode.OK and not empty_shard
        if self._path is not None:
            selection = node.workeroutput.get("lyraflock_resource_selection")
            if not isinstance(selection, dict):
                self._worker_failed = True
                return
            self._excluded.extend(selection["excluded"])
            for scope, nodes in self._postgres_resources.items():
                nodes.extend(selection["postgres_resources"][scope])

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, config: pytest.Config, items: list[pytest.Item]) -> None:
        """fixture 依赖闭包决定资源要求；动态 fixture 由参数上的显式标记声明。"""
        deselected = []
        delegated = []
        selected = []
        for item in items:
            scope = postgres_resource_scope(
                item.fixturenames if isinstance(item, pytest.Function) else [],
                database_required=item.get_closest_marker("requires_postgres") is not None,
                cluster_required=item.get_closest_marker("requires_postgres_cluster") is not None,
            )
            database = scope is not None
            if scope is not None and self._path is not None:
                self._postgres_resources[scope].append(item.nodeid)
            ci_root = (self._profile in {"ci-root", "ci-user"} and item.get_closest_marker("requires_root") is not None
                       and not database and item.get_closest_marker("release") is None)
            exclude = ((self._profile == "portable" and database)
                       or (self._profile == "ci-root" and not ci_root)
                       or (self._profile == "ci-user" and ci_root))
            if exclude:
                deselected.append(item)
                if self._path is not None:
                    self._excluded.append(item.nodeid)
            elif self._postgres_only is not None and database != self._postgres_only:
                delegated.append(item)
            else:
                selected.append(item)
        items[:] = selected
        if self._postgres_only is not None and self._worker_output is not None:
            self._worker_output["lyraflock_peer_collection"] = _collection_digest(item.nodeid for item in delegated)
            deselected.extend(delegated)
        if deselected:
            config.hook.pytest_deselected(items=deselected)

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        """全部收集选择器完成后固定所选节点；资源分类保留本选择器接收的节点范围。"""
        if self._path is not None and self._worker_output is None:
            self._selected.update(item.nodeid for item in session.items)

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        """记录最终结果，清理失败不能被先前 call 成功覆盖。"""
        if self._path is None or self._worker_output is not None:
            return
        if report.failed:
            self._outcomes[report.nodeid] = "failed"
        elif self._outcomes.get(report.nodeid) != "failed" and (report.when == "call" or report.skipped):
            self._outcomes[report.nodeid] = (
                "xfailed" if report.skipped else "xpassed"
            ) if hasattr(report, "wasxfail") else report.outcome

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        """worker 回传资源分类和最终退出码；控制进程生成资源报告。"""
        if self._worker_failed and session.exitstatus == pytest.ExitCode.OK:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
        if self._worker_output is not None:
            # xdist 在收尾前记录退出码，发送回执前用当前会话终态更新。
            self._worker_output["exitstatus"] = int(session.exitstatus)
            if self._path is not None:
                self._worker_output["lyraflock_resource_selection"] = {
                    "excluded": self._excluded, "postgres_resources": self._postgres_resources,
                }
            return
        if self._path is not None:
            self._path.write_text(
                json.dumps(
                    {
                        "schema": "localTestResources/v3",
                        "profile": self._profile,
                        "exit_code": int(session.exitstatus),
                        "selected": sorted(self._selected),
                        "requires_postgres": sorted(
                            {node for nodes in self._postgres_resources.values() for node in nodes}
                        ),
                        "postgres_resources": {
                            scope: sorted(set(nodes)) for scope, nodes in self._postgres_resources.items()
                        },
                        "excluded": sorted(set(self._excluded)),
                        "outcomes": dict(sorted(self._outcomes.items())),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
