"""验证同机保护声明的严格语义、双向目录隔离与冻结摘要，不接触真实部署资源。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TypedDict

import pytest

from agent_contracts.deployment.protected_instances import parse_protected_instances, require_resources_unprotected
from deploy import protected_instances as protection
from deploy.control_plane.contracts import DeploymentControlError
from deploy.control_plane.planning import require_profile_protected_instances
from deploy.knowledge_base.install_linux import KnowledgeInstallationError, LinuxKnowledgeInstaller
from tests.unit.deployment._instance_test_support import WORKBENCH_RESOURCES, knowledge_installation_input
from tests.unit.deployment.support import build_candidate_context, read_test_protection_file


class _ProtectionDocument(TypedDict):
    """保留可注入非法字段的实例对象，外层仍准确表达保护声明结构。"""

    schema: str
    instances: list[dict[str, object]]


class _CandidateResources(TypedDict, total=False):
    """碰撞测试分别传入一种实际安装资源，不把不同集合混成 object。"""

    roots: list[str]
    command_names: list[str]
    ports: list[int]
    networks: list[str]


def _document() -> _ProtectionDocument:
    """固定旧实例的独占资源，名称只是测试身份。"""
    return {"schema": "lyraflockProtectedInstances/v1", "instances": [{
        "instance_ref": "retained", "roots": ["/data/lyraflock/old", "/etc/lyraflock/old"],
        "command_names": ["lyfk-old"], "ports": [19181], "networks": ["172.29.18.0/24"],
    }]}


@pytest.mark.parametrize("candidate", [
    {"roots": ["/data/lyraflock/old"]}, {"roots": ["/data/lyraflock/old/child"]}, {"roots": ["/data/lyraflock"]},
    {"command_names": ["lyfk-old"]}, {"ports": [19181]}, {"networks": ["172.29.18.0/24"]},
])
def test_resources_collide_even_when_old_instance_is_offline(candidate: _CandidateResources) -> None:
    """不依赖旧实例是否运行；等同、包含及反向包含都拒绝。"""
    with pytest.raises(ValueError, match="conflict:retained"):
        require_resources_unprotected(parse_protected_instances(_document()), **candidate)


def test_separate_resources_pass_and_similar_path_prefix_does_not_collide() -> None:
    """相邻独立根可安装，词法相似的名字不等于目录包含关系。"""
    require_resources_unprotected(parse_protected_instances(_document()), roots=["/data/lyraflock/old-beta"],
                                  command_names=["lyfk-beta"], ports=[19081], networks=["172.29.19.0/24"])


@pytest.mark.parametrize(("field", "value"), [
    ("roots", ["/"]), ("roots", ["/data/../old"]), ("roots", ["relative"]),
    ("command_names", ["../lyfk"]), ("ports", [True]), ("ports", [0]),
    ("networks", ["8.8.8.0/24"]), ("networks", ["172.29.18.1/24"]),
    ("ports", [19181, 19181]), ("unknown", []),
])
def test_protection_schema_rejects_ambiguous_or_unknown_resources(field: str, value: object) -> None:
    """保护声明不接受隐式转换、公网、非规范路径或未知扩展字段。"""
    document = _document()
    document["instances"][0][field] = value
    with pytest.raises(ValueError):
        parse_protected_instances(document)


def test_root_reader_and_digest_recheck_are_mandatory(monkeypatch: pytest.MonkeyPatch) -> None:
    """保护清单统一沿受信 root 文件边界读取；测试仅替换该宿主边界，摘要复核保持真实。"""
    original = json.dumps(_document()).encode()
    calls = []

    def read(path: Path, **kwargs: object) -> bytes:
        """只提供明确的合成字节并记录正式读取器参数。"""
        calls.append((path, kwargs))
        return original

    monkeypatch.setattr(protection, "read_trusted_root_regular_v1", read)
    path = Path("/etc/lyraflock/protected-instances.json")
    digest = protection.check_protected_instances(path)
    assert calls == [(path, {"mode": 0o644, "maximum_bytes": 65536})]
    assert protection.check_protected_instances(path, expected_digest=digest) == digest
    original += b"\n"
    with pytest.raises(ValueError, match="digest_changed"):
        protection.check_protected_instances(path, expected_digest=digest)


def test_plan_freezes_protection_and_recheck_rejects_changed_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实计划摘要包含保护内容，执行复核不把更新后的保护视作旧计划许可。"""
    monkeypatch.setattr(protection, "read_trusted_root_regular_v1", read_test_protection_file)
    context = build_candidate_context(tmp_path, materialize_release_contracts=False)
    digest = require_profile_protected_instances(context.profile, knowledge_binding=context.knowledge_query_binding,
                                                plan=context.plan)
    assert context.plan["inputs"]["protected_instances_digest"] == digest
    path = Path(context.profile["DEPLOY_PROTECTED_INSTANCES_FILE"])
    path.write_text(json.dumps(_document()), encoding="utf-8")
    with pytest.raises(DeploymentControlError) as captured:
        require_profile_protected_instances(context.profile, knowledge_binding=context.knowledge_query_binding,
                                            plan=context.plan)
    assert captured.value.diagnostics[0].code == "PROTECTED_INSTANCE_CONFLICT"


def test_knowledge_installation_protects_runtime_root_across_generations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """即使数据根独立，也不能把新执行代写入另一受保护实例的版本目录。"""
    monkeypatch.setattr(protection, "read_trusted_root_regular_v1", read_test_protection_file)
    document = _document()
    document["instances"][0]["roots"] = [str(WORKBENCH_RESOURCES.runtime_root.parent)]
    path = tmp_path / "protected-instances.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    path.chmod(0o644)
    installer = object.__new__(LinuxKnowledgeInstaller)
    installer.inputs = knowledge_installation_input(tmp_path / "new-data", protected_instances_file=path)
    installer.resources = WORKBENCH_RESOURCES
    installer.protected_instances_digest = None
    with pytest.raises(KnowledgeInstallationError, match="installation_protected_instance_conflict"):
        installer.require_protected_instances_unchanged()
