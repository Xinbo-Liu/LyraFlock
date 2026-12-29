"""验证 pytest 节点 ID 的敏感形态、脱敏计数与执行类别分配。"""

from pathlib import Path

import pytest

from tests import conftest as test_configuration
from tests.conftest import _unsafe_node_id_category_counts


def test_pytest_node_id_governance_reports_only_fixed_categories_and_counts() -> None:
    """敏感节点只产出固定类别计数，安全节点及原文不得进入结果。"""

    ai_token_shape = "aiat_" + "A" * 43
    authorization_shape = "Authorization: Bearer synthetic-test-credential-node-id-invalid"
    counts = _unsafe_node_id_category_counts(
        iter(
            (
                "tests/unit/test_safe.py::test_semantic_id[ai-token-shaped]",
                f"tests/unit/test_unsafe.py::test_case[{ai_token_shape}]",
                f"tests/unit/test_unsafe.py::test_case[{authorization_shape}]",
            )
        )
    )

    assert counts == {
        "ai_token_shape": 1,
        "authorization_header_shape": 1,
    }
    assert ai_token_shape not in repr(counts)
    assert authorization_shape not in repr(counts)


def test_pytest_node_id_governance_accepts_release_refs_hashes_and_semantic_ids() -> None:
    """发布导航引用、摘要与语义化参数 ID 不属于凭据，不应造成误报。"""

    counts = _unsafe_node_id_category_counts(
        iter(
            (
                "tests/contract/test_release.py::test_contract[release-current]",
                "tests/unit/test_digest.py::test_hash[0123456789abcdef]",
                "tests/security/test_ingress.py::test_bearer[authorization-bearer]",
            )
        )
    )

    assert counts == {}


def _category_item(
    request: pytest.FixtureRequest,
    path: Path,
    marker_names: tuple[str, ...] = (),
) -> pytest.Function:
    """在当前会话构造真实 pytest 节点，只执行分类钩子，不启动嵌套 pytest。"""

    def category_case() -> None:
        """作为收集节点的可调用对象，不执行测试正文。"""

    module = pytest.Module.from_parent(request.session, path=path)
    item = pytest.Function.from_parent(module, name="test_category", callobj=category_case)
    for marker_name in marker_names:
        item.add_marker(getattr(pytest.mark, marker_name))
    return item


def test_category_uses_test_root_and_preserves_per_item_overrides(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """祖先和深层目录不参与分类，同文件的显式 marker 仍逐项生效。"""

    root = tmp_path / "contract" / "security" / "integration" / "repository"
    monkeypatch.setattr(test_configuration, "ROOT", root)
    cases = (
        ("unit/integration/test_case.py", (), "unit"),
        ("contract/unit/test_case.py", (), "contract"),
        ("security/integration/test_case.py", (), "security"),
        ("integration/contract/test_case.py", (), "integration"),
        ("tools/security/test_case.py", (), "unit"),
        ("unit/integration/test_case.py", ("security",), "security"),
        ("unit/integration/test_case.py", ("integration",), "integration"),
        ("contract/unit/test_case.py", ("contract",), "contract"),
    )
    items: list[pytest.Item] = [
        _category_item(request, root / "tests" / path, markers) for path, markers, _ in cases
    ]
    test_configuration.pytest_collection_modifyitems(items)

    categories = {"unit", "integration", "security", "contract"}
    assert [[marker.name for marker in item.iter_markers() if marker.name in categories] for item in items] == [
        [expected] for _, _, expected in cases
    ]


@pytest.mark.parametrize(
    ("category", "markers", "message"),
    (
        ("contract", ("security",), "pytest 执行类别 marker 与测试目录冲突"),
        ("security", ("integration",), "pytest 执行类别 marker 与测试目录冲突"),
        ("integration", ("unit",), "pytest 执行类别 marker 与测试目录冲突"),
        ("unit", ("unit", "security"), "pytest 节点不得声明多个执行类别 marker"),
    ),
)
def test_category_rejects_conflicts_after_another_item_from_same_file(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    category: str, markers: tuple[str, ...], message: str,
) -> None:
    """合法同文件节点不能掩盖后续节点的目录冲突或多个显式类别。"""

    monkeypatch.setattr(test_configuration, "ROOT", tmp_path)
    path = tmp_path / "tests" / category / "test_case.py"
    items: list[pytest.Item] = [_category_item(request, path), _category_item(request, path, markers)]
    with pytest.raises(pytest.UsageError, match=message):
        test_configuration.pytest_collection_modifyitems(items)


def test_category_rechecks_root_for_each_collection(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """下一次收集按当前仓库根重新分类，不复用相同路径的旧裁决。"""

    path = tmp_path / "tests" / "contract" / "test_case.py"
    first = _category_item(request, path)
    second = _category_item(request, path)
    monkeypatch.setattr(test_configuration, "ROOT", tmp_path)
    test_configuration.pytest_collection_modifyitems([first])
    monkeypatch.setattr(test_configuration, "ROOT", tmp_path / "another-repository")
    test_configuration.pytest_collection_modifyitems([second])

    categories = {"unit", "integration", "security", "contract"}
    assert categories.intersection(marker.name for marker in first.iter_markers()) == {"contract"}
    assert categories.intersection(marker.name for marker in second.iter_markers()) == {"unit"}
