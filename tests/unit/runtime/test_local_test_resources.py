"""验证资源选择不启动数据库、保留参数维度并准确汇总按文件或资源分工的 worker 证据。"""

import json
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from tests.resource_selection import postgres_resource_scope

_CI_RESOURCE_WORKERS = ("--dist=each", "--tx=popen//id=main", "--tx=popen//id=portable", "--max-worker-restart=0")


def _run_workers(
    tmp_path: Path, *options: str, workers: tuple[str, ...] = ("-n", "2"),
) -> subprocess.CompletedProcess[str]:
    """子 pytest 只加载资源插件和 xdist，在本用例的目录内收集和执行。"""
    plugin = Path(__file__).resolve().parents[2] / "resource_selection.py"
    (tmp_path / "resource_selection.py").write_bytes(plugin.read_bytes())
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\nmarkers =\n requires_postgres\n requires_postgres_cluster\n requires_root\n", encoding="utf-8",
    )
    environment = {**os.environ, "PYTHONUTF8": "1"}
    for key in (
        "PYTEST_ADDOPTS", "PYTEST_PLUGINS", "COVERAGE_PROCESS_START", "COVERAGE_PROCESS_CONFIG", "PYTEST_CURRENT_TEST",
    ):
        environment.pop(key, None)
    return subprocess.run(
        [sys.executable, "-B", "-m", "pytest", "--disable-plugin-autoload", "-p", "xdist.plugin", *workers,
         "-c", str(tmp_path / "pytest.ini"), "-q", *options],
        cwd=tmp_path, env=environment, capture_output=True, text=True, encoding="utf-8", timeout=30, check=False,
    )


def test_portable_xdist_reports_actual_selection_without_loading_database(tmp_path: Path) -> None:
    """真实 pytest 及两个 worker 证明依赖闭包、动态参数、失败终态和清单汇总。"""
    (tmp_path / "conftest.py").write_text('pytest_plugins = ("resource_selection",)\n', encoding="utf-8")
    (tmp_path / "test_examples.py").write_text(
        """import pytest
@pytest.fixture
def postgres_test_binding():
    raise AssertionError("不得启动数据库")
@pytest.fixture
def nested(postgres_test_binding):
    return postgres_test_binding
@pytest.fixture
def pg18():
    raise AssertionError("不得启动数据库")
@pytest.fixture
def postgres_exclusive_cluster_binding():
    raise AssertionError("不得启动物理集群")
@pytest.fixture
def postgres_process_root():
    return "fake-process"
def test_real_dependency(nested):
    assert False
def test_pg18_dependency(pg18):
    assert False
def test_physical_dependency(postgres_exclusive_cluster_binding):
    assert False
@pytest.mark.requires_postgres_cluster
def test_dynamic_cluster():
    assert False
@pytest.mark.parametrize("backend", ["memory", pytest.param("postgres", marks=pytest.mark.requires_postgres)])
def test_dynamic(backend):
    assert backend == "memory"
def test_process_fake(postgres_process_root):
    assert postgres_process_root == "fake-process"
def test_failed():
    assert False, "injected-failure"
@pytest.mark.xfail(reason="explicit expected failure")
def test_expected_failure():
    assert False
@pytest.mark.xfail(reason="unexpected success must remain visible")
def test_unexpected_success():
    pass
""",
        encoding="utf-8",
    )
    report = tmp_path / "resources.json"
    result = _run_workers(tmp_path, "--local-test-resources", "portable", "--local-test-resource-report", str(report))
    assert result.returncode == 1, result.stdout + result.stderr
    assert list(tmp_path.glob("resources*.json")) == [report]
    evidence = json.loads(report.read_text(encoding="utf-8"))
    assert len(evidence["selected"]) == 5
    assert evidence["requires_postgres"] == evidence["excluded"] == [
        "test_examples.py::test_dynamic[postgres]",
        "test_examples.py::test_dynamic_cluster",
        "test_examples.py::test_pg18_dependency",
        "test_examples.py::test_physical_dependency",
        "test_examples.py::test_real_dependency",
    ]
    assert evidence["schema"] == "localTestResources/v3"
    assert evidence["postgres_resources"] == {
        "database": ["test_examples.py::test_dynamic[postgres]", "test_examples.py::test_pg18_dependency",
                     "test_examples.py::test_real_dependency"],
        "exclusive_cluster": ["test_examples.py::test_dynamic_cluster", "test_examples.py::test_physical_dependency"],
    }
    assert sorted(evidence["outcomes"].values()) == ["failed", "passed", "passed", "xfailed", "xpassed"]
    assert evidence["exit_code"] == 1
    assert "不得启动数据库" not in result.stdout
    assert "不得启动物理集群" not in result.stdout


@pytest.mark.parametrize("focus", ("all", "portable", "postgres", "empty"))
def test_ci_workers_execute_complementary_resource_groups(tmp_path: Path, focus: str) -> None:
    """两个命名 worker 各自消费真实分组，JUnit 与资源报告按原节点逐一对应。"""
    (tmp_path / "conftest.py").write_text('pytest_plugins = ("resource_selection",)\n', encoding="utf-8")
    (tmp_path / "test_work.py").write_text(
        """import pytest

@pytest.fixture
def postgres_test_binding(request):
    return request.config.workerinput["workerid"]

@pytest.fixture
def database(postgres_test_binding):
    return postgres_test_binding

def test_postgres(database):
    assert database == "main"

@pytest.mark.requires_postgres_cluster
def test_postgres_physical(request):
    assert request.config.workerinput["workerid"] == "main"

def test_portable(request):
    assert request.config.workerinput["workerid"] == "portable"

@pytest.mark.requires_root
def test_root_only():
    pytest.fail("特权用例应由 ci-root 执行")
""", encoding="utf-8",
    )
    report, junit = tmp_path / "resources.json", tmp_path / "junit.xml"
    filters = () if focus == "all" else ("-k", focus)
    result = _run_workers(
        tmp_path, "--local-test-resources", "ci-user", "--local-test-resource-report", str(report),
        f"--junitxml={junit}", *filters,
        workers=_CI_RESOURCE_WORKERS,
    )
    expected = {
        "all": ["test_portable", "test_postgres", "test_postgres_physical"], "portable": ["test_portable"],
        "postgres": ["test_postgres", "test_postgres_physical"], "empty": [],
    }[focus]
    assert result.returncode == (0 if expected else pytest.ExitCode.NO_TESTS_COLLECTED), result.stdout + result.stderr
    evidence = json.loads(report.read_bytes())
    assert evidence["selected"] == [f"test_work.py::{name}" for name in expected]
    assert evidence["outcomes"] == dict.fromkeys(evidence["selected"], "passed")
    assert evidence["exit_code"] == result.returncode
    assert sorted(case.attrib["name"] for case in ET.parse(junit).iter("testcase")) == expected
    if focus == "all":
        assert evidence["excluded"] == ["test_work.py::test_root_only"]
        assert evidence["postgres_resources"] == {
            "database": ["test_work.py::test_postgres"], "exclusive_cluster": ["test_work.py::test_postgres_physical"],
        }


def test_ci_workers_reject_missing_peer_collection(tmp_path: Path) -> None:
    """一侧漏收本应执行的用例时，即使其余断言通过也必须报告收集失败。"""
    (tmp_path / "conftest.py").write_text(
        """import pytest
pytest_plugins = ("resource_selection",)

@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config, items):
    if getattr(config, "workerinput", {}).get("workerid") == "portable":
        items[:] = [item for item in items if item.name != "test_missing"]
""", encoding="utf-8",
    )
    (tmp_path / "test_work.py").write_text("def test_missing(): pass\ndef test_retained(): pass\n", encoding="utf-8")
    result = _run_workers(tmp_path, "--local-test-resources", "ci-user", workers=_CI_RESOURCE_WORKERS)
    assert result.returncode != 0
    assert "实际收集清单不一致" in result.stdout


@pytest.mark.parametrize("fault", ["crash", "exitstatus"])
def test_xdist_late_worker_failure_cannot_pass(tmp_path: Path, fault: str) -> None:
    """全部节点通过后，缺少退出回执或非零终态仍须失败。"""
    failure = "os._exit(43)" if fault == "crash" else "session.exitstatus = pytest.ExitCode.TESTS_FAILED"
    (tmp_path / "conftest.py").write_text(
        f'''import os
import pytest

pytest_plugins = ("resource_selection",)

@pytest.hookimpl(hookwrapper=True, trylast=True)
def pytest_sessionfinish(session):
    worker = getattr(session.config, "workerinput", {{}}).get("workerid")
    if worker == "gw0":
        {failure}
    yield
''', encoding="utf-8",
    )
    for number in range(2):
        (tmp_path / f"test_pass_{number}.py").write_text(
            f"def test_pass_{number}():\n    assert True\n", encoding="utf-8",
        )
    report = tmp_path / "resources.json"
    arguments = ["--dist=loadfile", "--max-worker-restart=0"]
    if fault == "crash":
        arguments.extend(("--local-test-resource-report", str(report)))
    result = _run_workers(tmp_path, *arguments)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "2 passed" in result.stdout
    if fault == "crash":
        evidence = json.loads(report.read_text(encoding="utf-8"))
        assert evidence["exit_code"] == 1
        assert len(evidence["selected"]) == 2
        assert list(evidence["outcomes"].values()) == ["passed", "passed"]
    else:
        assert not report.exists()


@pytest.mark.parametrize("dynamic", [False, True])
def test_database_and_physical_cluster_cannot_be_mixed(dynamic: bool) -> None:
    """动态声明与静态 fixture 闭包同样拒绝在一个用例中使用两种不一致的资源。"""
    with pytest.raises(pytest.UsageError, match="不能混用"):
        postgres_resource_scope(
            ["postgres_exclusive_cluster_binding", *([] if dynamic else ["postgres_test_binding"])],
            database_required=dynamic, cluster_required=False,
        )
