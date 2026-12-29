"""安装路径必须只有一种文件系统解释，三个不同权限域的根不得互相包含。"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from itertools import combinations
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from agent_contracts.deployment.runtime_layout import workbench_frontend_artifact_path_v1
from app.composition.workbench.application_resources import WorkbenchInstanceResources, WorkbenchPostgresSecrets
from app.composition.workbench.installation import (
    WorkbenchInstallation,
    load_installation,
    require_installation_paths_without_redirects,
)
from app.schemas.common import StrictSchema
from tests.unit.lyraflock_server.installation_support import installation_configuration

pytestmark = pytest.mark.security

_PATH_FIELDS = (
    "repository_root", "data_root", "formal_environment_file", "knowledge_root", "protected_instances_file",
    "tls_certificate", "tls_private_key", "caddy_executable",
)
_ROOT_PAIRS = tuple(combinations(("repository_root", "data_root", "knowledge_root"), 2))


def _configuration(root: Path) -> dict[str, Any]:
    """按不同根构造完整安装输入，不创建目录、不执行安装器或使用系统固定位置。"""
    return installation_configuration(root, tls_certificate=root / "certificate.pem",
                                      tls_private_key=root / "private-key.pem", caddy_executable=root / "caddy")


@pytest.mark.parametrize("pair", _ROOT_PAIRS, ids=lambda pair: "-".join(pair))
@pytest.mark.parametrize("relation", ["same", "left-parent", "right-parent"])
def test_permission_domains_reject_overlap_in_both_directions(
    tmp_path: Path, pair: tuple[str, str], relation: str,
) -> None:
    """不能把源码、账户数据或知识数据放在另一个权限域中，父子关系与相等均拒绝。"""
    data = _configuration(tmp_path)
    left, right = pair
    shared = tmp_path / "shared" / data["application_instance_resources"]["instance_id"]
    data[left] = shared / "child" if relation == "right-parent" else shared
    data[right] = shared / "child" if relation == "left-parent" else shared
    data["application_instance_resources"]["data_root"] = str(data["data_root"])
    with pytest.raises(ValueError):
        WorkbenchInstallation.model_validate(data)
    assert not shared.exists()


@pytest.mark.parametrize("field", _PATH_FIELDS)
def test_parent_traversal_is_rejected_before_any_path_is_consumed(tmp_path: Path, field: str) -> None:
    """含上级片段的路径在对应字段校验时拒绝，不创建所指目录。"""
    data = _configuration(tmp_path)
    data[field] = tmp_path / "unused" / ".." / field
    with pytest.raises(ValidationError) as caught:
        WorkbenchInstallation.model_validate(data)
    assert [error["loc"] for error in caught.value.errors()] == [(field,)]
    assert not (tmp_path / "unused").exists()


@pytest.mark.skipif(os.name != "posix", reason="双斜线 POSIX 锚点的独立命名解释")
@pytest.mark.parametrize("model,field", (
    *((WorkbenchInstallation, field) for field in _PATH_FIELDS),
    (WorkbenchInstanceResources, "runtime_root"),
    (WorkbenchPostgresSecrets, "core_maintenance"),
))
def test_double_posix_root_is_not_an_alias_for_a_separate_permission_domain(
    tmp_path: Path, model: type[StrictSchema], field: str,
) -> None:
    """Linux 对两种根拼写打开相同位置，但 Path 的包含判断不同；配置不得用它建立假隔离。"""
    data = _configuration(tmp_path)
    if model is WorkbenchInstanceResources:
        data = data["application_instance_resources"]
    elif model is WorkbenchPostgresSecrets:
        data = data["application_postgres_secrets"]
    model.model_validate(data)
    path = data["config_root"] if field == "runtime_root" else data[field]
    data[field] = Path("/" + str(path))
    with pytest.raises(ValidationError) as caught:
        model.model_validate(data)
    assert [error["loc"] for error in caught.value.errors()] == [(field,)]


@pytest.mark.parametrize("field", (
    *_PATH_FIELDS,
    "application_instance_resources.governance_root",
    "application_postgres_secrets.core_maintenance",
))
def test_existing_redirects_remain_rejected(
    tmp_path: Path, field: str, symlink_path: Callable[[Path, Path], None],
) -> None:
    """安装预检拒绝声明路径的实际重定向，配置解释本身不访问其他权限域。"""
    destination = tmp_path / "destination"
    destination.mkdir()
    data = _configuration(tmp_path)
    installation = WorkbenchInstallation.model_validate(data)
    require_installation_paths_without_redirects(installation)
    selected: Any = data
    for name in field.split("."):
        selected = selected[name]
    path = Path(selected)
    path.parent.mkdir(parents=True, exist_ok=True)
    symlink_path(path, destination)
    with pytest.raises(ValueError, match="workbench_installation_path_redirected_or_unreadable"):
        require_installation_paths_without_redirects(installation)


def test_canonical_siblings_and_derived_paths_remain_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """配置构造、序列化往返和路径派生只处理声明，不要求读取 root 专用引用。"""
    def metadata_unavailable(_path: Path) -> os.stat_result:
        raise PermissionError("声明解析不具有宿主资源访问权限")

    with monkeypatch.context() as filesystem:
        filesystem.setattr(Path, "lstat", metadata_unavailable)
        data = _configuration(tmp_path)
        data.update(data_root=tmp_path / "source-data/test-workbench", knowledge_root=tmp_path / "source-knowledge")
        data["protected_instances_file"] = tmp_path / "private-root" / "protected-instances.json"
        data["application_instance_resources"]["data_root"] = str(data["data_root"])
        installation = WorkbenchInstallation.model_validate(data)
        assert installation.data_root == data["data_root"]
        assert installation.repository_root == data["repository_root"]
        assert installation.static_root == installation.application_instance_resources.host_path(
            workbench_frontend_artifact_path_v1("a" * 40, "sha256:" + "b" * 64)) / "site"
        assert not installation.static_root.is_relative_to(installation.repository_root)
        assert WorkbenchInstallation.model_validate_json(installation.model_dump_json()) == installation
        assert installation.knowledge_inbox_root == (
            tmp_path / "source-knowledge/runs" / str(data["knowledge_run_ref"]) / "data/lyraflock-kb/inbox"
        )
    assert not installation.data_root.exists()


@pytest.mark.parametrize("form", ["parent-root", "traversal", "double-root"])
def test_file_loading_rejects_unsafe_layout_without_mutating_existing_state(tmp_path: Path, form: str) -> None:
    """经真实严格 JSON 文件入口核对拒绝，原目录、资料和权限都保持原样。"""
    data = _configuration(tmp_path)
    source = tmp_path / "source"
    if form == "parent-root":
        source = Path(data["data_root"]) / "source"
        data["repository_root"] = source
    elif form == "traversal":
        data["data_root"] = tmp_path / "unused/../source/state"
    else:
        data["data_root"] = Path("/" + str(source / "state"))
    source.mkdir(parents=True)
    original = source / "protected.txt"
    original.write_bytes(b"source identity must remain unchanged")
    path = tmp_path / "installation.json"
    path.write_text(json.dumps({name: str(value) if isinstance(value, Path) else value
                                for name, value in data.items()}), encoding="utf-8")
    before = source.stat()
    with pytest.raises(ValidationError) as caught:
        load_installation(path)
    assert [error["loc"] for error in caught.value.errors()] == [() if form == "parent-root" else ("data_root",)]
    after = source.stat()
    assert (before.st_dev, before.st_ino, before.st_uid, before.st_gid, before.st_mode) == (
        after.st_dev, after.st_ino, after.st_uid, after.st_gid, after.st_mode,
    )
    assert original.read_bytes() == b"source identity must remain unchanged"
    assert set(source.iterdir()) == {original}
