"""部署清单只读登记事实，凭据、运行观察与文件交付各自保持明确边界。"""

from __future__ import annotations

import hashlib
import json
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, cast

import pytest

from agent_contracts.deployment.configuration import DEPLOYMENT_PROFILE_SCHEMA, deployment_input_specs_by_role
from agent_contracts.deployment.container import deployment_image_specs_by_role
from agent_contracts.deployment.layout import DeploymentLayout, DeploymentReleaseLayout
from agent_contracts.deployment.package import DeploymentPackage, PackageFile, PackageManagement
from agent_contracts.deployment.release import (
    DEPLOYMENT_IDENTITY_POLICY,
    DEPLOYMENT_PROJECT_NAME_POLICY,
    deployment_file_tree_digest,
    deployment_release_input_specs_by_digest_key,
)
from deploy import cli_commands, deployment_export
from deploy import deploy as deployment_cli
from deploy.control_plane import local_io
from deploy.control_plane.contracts import (
    DEPLOYMENT_EXPORT_SCHEMA,
    PACKAGE_PLAN_SCHEMA,
    PLAN_SCHEMA,
    RUN_SCHEMA,
    CommandRunner,
    CompletedCommand,
    DeploymentControlError,
)
from deploy.control_plane.diagnostics import control_error
from deploy.control_plane.instance import instance_materials, project_instance
from deploy.control_plane.local_io import render_env
from deploy.control_plane.state_store import INDEX_SCHEMA, RELEASE_SNAPSHOT_SCHEMA
from deploy.deploy import main
from deploy.host_file_security import read_stable_bytes
from deploy.json_contract import canonical_json_bytes
from scripts.common.deployment_package import package_snapshot_digest
from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.operations.edge_security.runtime import parse_edge_runtime_policy_document
from tests.unit.deployment.support import synthetic_knowledge_query_binding

pytestmark = [
    pytest.mark.platform_linux,
    pytest.mark.skipif(sys.platform != "linux", reason="部署清单读取边界使用 Linux 文件归属与可信父链"),
]


def _write(path: Path, value: dict[str, Any] | bytes) -> bytes:
    raw = canonical_json_bytes(value) + b"\n" if isinstance(value, dict) else value
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_bytes(raw)
    path.chmod(0o600)
    return raw


def _register(layout: DeploymentLayout, plan: dict[str, Any]) -> str:
    plan.pop("plan_id", None)
    plan_id = hashlib.sha256(canonical_json_bytes(plan)).hexdigest()[:32]
    plan["plan_id"] = plan_id
    _write(layout.plan_file(plan_id), plan)
    _write(layout.deployment_index_file, {"schema": INDEX_SCHEMA, "deployments": {plan_id: plan["release"]}})
    _write(layout.run_file(plan_id), {"schema": RUN_SCHEMA, "plan_id": plan_id, "status": "promoted",
                                    "updated_at": "2026-09-01T12:05:00+00:00",
                                    "image_ids": {role: "sha256:" + "d" * 64
                                                  for role in deployment_image_specs_by_role()}})
    return plan_id


@pytest.fixture
def deployment(tmp_path: Path) -> tuple[DeploymentLayout, DeploymentReleaseLayout, dict[str, Any]]:
    """使用真实字段与绑定合同；准备文件无需 Docker、业务数据库或模型内容。"""

    layout = DeploymentLayout(tmp_path / "deployment")
    release = layout.release_layout("release-a")
    roles = deployment_input_specs_by_role()
    profile = {roles["profile_schema"].name: DEPLOYMENT_PROFILE_SCHEMA,
               roles["deployment_root"].name: str(layout.root),
               roles["instance_root"].name: str(tmp_path / "runtime"),
               roles["command_name"].name: "lyfk-fixture", roles["network_cidr"].name: "172.28.40.0/24"}
    policy_document = json.loads((REPOSITORY_ROOT / "deploy/runtime-policy.json").read_bytes())
    policy = parse_edge_runtime_policy_document(policy_document)
    binding, policy, _ = project_instance(
        profile, policy, json.loads((REPOSITORY_ROOT / "src/agent_contracts/runtime_topology.json").read_bytes()),
    )
    materials = instance_materials(binding, release)
    for path, content in materials.items():
        _write(path, content)
    raw_binding = materials[release.instance_binding]
    raw_profile = _write(release.profile_snapshot, render_env(profile))
    raw_environment = _write(release.resolved_environment, render_env({
        "LYRAFLOCK_AI_PORT": "8088", "LYRAFLOCK_AI_RELOAD": "false", "LYRAFLOCK_AI_LOG_LEVEL": "info",
        "LYRAFLOCK_AI_MODEL_GATEWAY_PROVIDER_OPTIONS": "credential-canary-do-not-export",
        "LYRAFLOCK_AI_WB_IDENTITY_POSTGRES_SECRET_FILE": str(tmp_path / "credential.json"),
        "LYRAFLOCK_AI_MODEL_GATEWAY_ADDITIONAL_MODELS": '{"credential":"opaque-canary-do-not-export"}',
        "USER_CANARY_PRIVATE_KEY": "unknown-canary-do-not-export",
        policy.policy.compose.project_environment: DEPLOYMENT_PROJECT_NAME_POLICY.production(release.root.name),
    }))
    _write(tmp_path / "credential.json", b"credential-file-must-not-be-read")
    raw_query = _write(release.knowledge_query_binding, synthetic_knowledge_query_binding())
    inputs = {"instance_binding_digest": hashlib.sha256(raw_binding).hexdigest(),
              "profile_digest": hashlib.sha256(raw_profile).hexdigest(),
              "production_resolved_env_digest": hashlib.sha256(raw_environment).hexdigest(),
              "knowledge_query_binding_digest": hashlib.sha256(raw_query).hexdigest(),
              "protected_instances_digest": "e" * 64}
    files = {}
    for key in ("release_identity_digest", "runtime_configuration_deployment_digest"):
        relative = deployment_release_input_specs_by_digest_key()[key].relative_path
        raw = _write(release.root / relative, (REPOSITORY_ROOT / relative).read_bytes())
        inputs[key] = files[relative] = hashlib.sha256(raw).hexdigest()
    source = {"commit": "a" * 40, "tree_digest": deployment_file_tree_digest(sorted(files.items()))}
    _write(release.snapshot_manifest, {"schema": RELEASE_SNAPSHOT_SCHEMA, **source, "files": files})
    image_tag = DEPLOYMENT_IDENTITY_POLICY.image_tag(source["commit"], "f" * 64, instance_id=binding["instance_id"])
    plan = {"schema": PLAN_SCHEMA, "deployment_kind": "install", "mode": "production", "source": source,
            "instance": {key: binding[key] for key in ("instance_id", "command_name", "network_cidr")},
            "inputs": inputs, "release": {"release_id": release.root.name, "candidate_ref": "candidate-a"},
            "build": {"recipe_digest": "f" * 64, "image_tag": image_tag,
                      "images": {role: f"{spec.repository}:{image_tag}"
                                 for role, spec in deployment_image_specs_by_role().items()}}}
    _register(layout, plan)
    _write(layout.active_release_pointer, (str(release.root) + "\n").encode())
    return layout, release, plan


def _no_runner() -> CommandRunner:
    raise AssertionError("静态导出不执行命令")


def _collect(layout: DeploymentLayout, **options: Any) -> dict[str, Any]:
    selected, report = deployment_export.collect_deployment_export(
        deployment_root=layout.root, runner_factory=_no_runner, **options,
    )
    assert selected == layout
    return report


def test_export_explains_frozen_host_dependencies_without_resource_reads(
    deployment: tuple[DeploymentLayout, DeploymentReleaseLayout, dict[str, Any]],
) -> None:
    """宿主数据根不需存在即可导出引用用途；导出不把缺少观测伪装成健康或可删。"""
    layout, _release, _plan = deployment
    report = _collect(layout)
    dependencies = report["configuration"]["path_dependencies"]["frozen"]
    paths = {row["name"]: row for row in dependencies["paths"]}
    assert paths["DEPLOYMENT_ROOT"]["path"] == str(layout.root)
    assert paths["AI_INSTANCE_ROOT"]["purpose"] == "实例运行数据与状态"
    assert dependencies["verification"] == "references_only"
    assert "credential-canary" not in json.dumps(dependencies)


@pytest.mark.parametrize("selection", (
    "unique", "explicit", "ambiguous", "changed_profile", "unknown_schema",
    "noncanonical_description", "description_digest_mismatch", "snapshot_digest_mismatch",
    "timestamp_invalid", "timestamp_naive", "timestamp_long", "timestamp_control",
    "timestamp_offset", "timestamp_current",
))
def test_prepared_export_uses_small_frozen_records_without_runtime_or_payload_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, selection: str,
) -> None:
    """只读准备投影使用合成记录；声明的运行时未放入目录，也不代表真实安装验收。"""

    from deploy.control_plane.attempts import utc_now
    from deploy.control_plane.contracts import PREPARATION_SCHEMA

    layout = DeploymentLayout(tmp_path / "deployment")
    roles = deployment_input_specs_by_role()
    profile = render_env({roles["profile_schema"].name: DEPLOYMENT_PROFILE_SCHEMA,
                          roles["deployment_root"].name: str(layout.root),
                          "LYRAFLOCK_AI_PORT": "8088",
                          "LYRAFLOCK_AI_MODEL_GATEWAY_PROVIDER_OPTIONS": "preparation-credential-canary"})
    relative = deployment_release_input_specs_by_digest_key()["runtime_configuration_deployment_digest"].relative_path
    projection = (REPOSITORY_ROOT / relative).read_bytes()
    files = [PackageFile(relative, hashlib.sha256(projection).hexdigest(), len(projection), False)]
    files.extend(PackageFile(path, "1" * 64, 1, executable) for path, executable in (
        ("deploy/deploy.py", False), ("management/python", True), ("management/uv", True),
    ))
    if selection == "unique":
        # 模拟原生运行时的多成员描述，超过通用 JSON 的节点/字节预算；不创建或读取对应大载荷。
        files.extend(PackageFile(f"management/lib/{'module_' * 27}{index:05}.py", "1" * 64, 1, False)
                     for index in range(10_000))
    package = DeploymentPackage(
        "1.0.0",
        {"commit": "a" * 40, "tree_digest": "b" * 64, "commit_time": "2026-11-08T00:00:00Z"},
        {"os": "linux", "architecture": "amd64", "runtime_mode": "management"},
        ("toolchain/python", "toolchain/uv"),
        tuple(sorted(files, key=lambda item: item.path)),
        PackageManagement(
            "management/python",
            "management/uv",
            "deploy/deploy.py",
            "3.12.10",
            "0.13.7",
            (PLAN_SCHEMA, PACKAGE_PLAN_SCHEMA),
            (RUN_SCHEMA,),
            ("lyraflockDeploymentInstanceBinding/v1",),
        ),
        "c" * 64,
        {},
        (),
    )
    descriptor_bytes = package.canonical_bytes()
    if selection == "unique":
        assert len(descriptor_bytes) > deployment_export._MAX_INPUT_BYTES
    inputs = {"deployment_root": str(layout.root), "description_sha256": hashlib.sha256(descriptor_bytes).hexdigest(),
              "snapshot_digest": package_snapshot_digest(package),
              "profile_sha256": hashlib.sha256(profile).hexdigest(), "protected_instances_sha256": "d" * 64}
    if selection == "noncanonical_description":
        descriptor_bytes += b"\n"
        inputs["description_sha256"] = hashlib.sha256(descriptor_bytes).hexdigest()
    elif selection == "description_digest_mismatch":
        inputs["description_sha256"] = "e" * 64
    elif selection == "snapshot_digest_mismatch":
        inputs["snapshot_digest"] = "e" * 64
    identifier = hashlib.sha256(canonical_json_bytes(inputs)).hexdigest()
    updated_at = {
        "timestamp_invalid": "not-a-timestamp",
        "timestamp_naive": "2026-11-08T00:00:00",
        "timestamp_long": "2026-11-08T00:00:00." + "1" * 65 + "Z",
        "timestamp_control": "2026-11-08\n00:00:00Z",
        "timestamp_offset": "2026-11-08T08:00:00+08:00",
        "timestamp_current": utc_now(),
    }.get(selection, "2026-11-08T00:00:00Z")
    _write(layout.preparation_file(identifier), {
        "schema": "unknown" if selection == "unknown_schema" else PREPARATION_SCHEMA,
        "preparation_id": identifier, "inputs": inputs,
        "completed_phases": ["package_stored", "runtime_verified"], "resources": [],
        "updated_at": updated_at,
    })
    _write(layout.preparation_profile(identifier), profile)
    _write(layout.preparation_description(identifier), descriptor_bytes)
    release_id = DEPLOYMENT_IDENTITY_POLICY.release_id(
        package.source["commit"], package.source["tree_digest"], identifier,
    )
    _write(layout.release_layout(release_id).root / relative, projection)
    if selection == "ambiguous":
        _write(layout.preparation_file("e" * 64), {})
    elif selection == "changed_profile":
        _write(layout.preparation_profile(identifier), profile + b"LYRAFLOCK_AI_RELOAD=true\n")
    reads: dict[Path, int] = {}

    def bounded(path: Path, **options: Any) -> bytes:
        assert "management" not in path.parts and "images" not in path.parts
        reads[path] = reads.get(path, 0) + 1
        return read_stable_bytes(path, **options)

    monkeypatch.setattr(deployment_export, "read_stable_bytes", bounded)
    report = _collect(layout, preparation_id=identifier if selection == "explicit" else None, observe=True)
    assert "preparation-credential-canary" not in json.dumps(report)
    assert report["observations"]["status"] == "not_applicable"
    assert all(count == 1 for count in reads.values())
    if selection in {"unique", "explicit", "timestamp_offset", "timestamp_current"}:
        assert report["collection_status"] == "complete"
        assert report["management"]["status"] == "prepared"
        assert report["management"]["deployment_status"] == "not_applicable"
        assert report["resources"]["frozen"]["observation"] == "recorded"
        assert report["resources"]["frozen"]["recorded_at"] == updated_at
        assert report["configuration"]["resolved_environment"] == "not_created"
        assert report["package"]["description_sha256"] == inputs["description_sha256"]
        assert report["source"]["snapshot_digest"] == inputs["snapshot_digest"]
    else:
        assert report["collection_status"] == "partial"
        assert report["management"]["status"] == "unconfirmed"
        if selection == "unknown_schema":
            assert any(item["section"] == "preparation" and item["status"] == "unsupported" for item in report["gaps"])
        elif selection.startswith("timestamp_") or selection in {
            "noncanonical_description", "description_digest_mismatch", "snapshot_digest_mismatch",
        }:
            assert any(item["section"] == "preparation" and item["status"] == "invalid" for item in report["gaps"])


@pytest.mark.parametrize(("image_binding", "run_status", "binding_status"), (
    ("valid", "promoted", None),
    ("missing", "promoted", "invalid"),
    ("null", "promoted", "invalid"),
    ("list", "promoted", "invalid"),
    ("empty", "running", "incomplete"),
    ("partial", "failed_candidate_cleaned", "incomplete"),
    ("partial", "candidate_passed", "invalid"),
    ("partial", "promoted", "invalid"),
))
def test_static_export_uses_registered_fields_without_profile_or_resource_probes(
    deployment: tuple[DeploymentLayout, DeploymentReleaseLayout, dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
    image_binding: str, run_status: str, binding_status: str | None,
) -> None:
    layout, release, plan = deployment
    run_path = layout.run_file(plan["plan_id"])
    run = json.loads(run_path.read_bytes())
    expected_images = run["image_ids"]
    run["status"] = run_status
    if run_status != "promoted":
        layout.active_release_pointer.unlink()
    if image_binding == "valid":
        run["updated_at"] = "2026-09-01\n12:05:00+00:00"
    elif image_binding in {"partial", "empty"}:
        expected_images = dict(list(expected_images.items())[:1]) if image_binding == "partial" else {}
        run["image_ids"] = expected_images
    elif image_binding == "missing":
        run.pop("image_ids")
    else:
        run["image_ids"] = None if image_binding == "null" else []
    _write(run_path, run)
    reads: list[Path] = []

    def observe_read(path: Path, *, maximum_bytes: int) -> bytes:
        reads.append(path)
        return read_stable_bytes(path, maximum_bytes=maximum_bytes)

    monkeypatch.setattr(deployment_export, "read_stable_bytes", observe_read)
    report = _collect(layout)
    assert report["collection_status"] == ("complete" if image_binding == "valid" else "partial")
    frozen_resources = report["resources"]["frozen"]
    if image_binding in {"valid", "partial", "empty"}:
        assert frozen_resources["images"]["image_ids"] == expected_images
        assert (frozen_resources["images"]["recorded_at"] == report["management"]["updated_at"]
                == "2026-09-01T12:05:00+00:00")
        assert report["management"]["status"] == run_status
        if image_binding != "valid":
            assert frozen_resources["images"]["unrecorded_roles"] == sorted(
                set(deployment_image_specs_by_role()) - expected_images.keys(),
            )
    else:
        assert "images" not in frozen_resources
    if binding_status is not None:
        assert {"section": "deployment_run", "status": binding_status,
                "code": f"EXPORT_IMAGE_BINDING_{binding_status.upper()}"} in report["gaps"]
    assert report["instance"]["identity_status"] == "frozen_binding"
    assert report["source"]["snapshot_digest"] == report["source"]["git_tree_digest"] == plan["source"]["tree_digest"]
    values = {row["name"]: row for row in report["configuration"]["frozen"]}
    assert values["LYRAFLOCK_AI_PORT"]["value"] == 8088
    assert values["LYRAFLOCK_AI_RELOAD"]["value"] is False
    assert values["LYRAFLOCK_AI_WB_IDENTITY_POSTGRES_SECRET_FILE"]["value_status"] == "reference_only"
    assert values["LYRAFLOCK_AI_MODEL_GATEWAY_PROVIDER_OPTIONS"]["value_status"] == "policy_omitted"
    assert report["configuration"]["actual"]["status"] == "not_confirmed"
    encoded = json.dumps(report)
    for private in ("credential-canary-do-not-export", "opaque-canary-do-not-export", "USER_CANARY_PRIVATE_KEY",
                    "unknown-canary-do-not-export", "credential-file-must-not-be-read"):
        assert private not in encoded
    query = json.loads(release.knowledge_query_binding.read_bytes())
    assert all(fact["sha256"] not in encoded for fact in query["query_secrets"].values())
    assert report["resources"]["frozen"]["knowledge"]["instance_id"] == query["instance_id"]
    assert report["resources"]["actual"]["status"] == "not_confirmed"
    assert all(path.is_relative_to(layout.root) for path in reads)
    assert report["observations"]["status"] == "not_requested"


@pytest.mark.parametrize("damage,section,status", [
    ("product_schema", "product_identity", "unsupported"),
    ("plan_digest", "deployment_plan", "invalid"),
    ("plan_instance", "deployment_plan", "invalid"),
    ("plan_inputs", "deployment_plan", "invalid"),
    ("invalid_kind", "deployment_plan", "invalid"),
    ("frozen_environment", "frozen_configuration", "changed"),
    ("old_projection", "configuration_definition", "unsupported"),
    ("knowledge_binding", "knowledge_binding", "changed"),
    ("instance_shape", "instance_binding", "invalid"),
])
def test_invalid_or_changed_material_is_partial_without_claiming_frozen_values(
    deployment: tuple[DeploymentLayout, DeploymentReleaseLayout, dict[str, Any]],
    damage: str, section: str, status: str,
) -> None:
    layout, release, plan = deployment
    if damage == "product_schema":
        relative = deployment_release_input_specs_by_digest_key()["release_identity_digest"].relative_path
        _write(release.root / relative, {"schema": "unknown", "release_version": "not-a-product-version"})
    elif damage == "plan_digest":
        plan["source"]["commit"] = "b" * 40
        _write(layout.plan_file(plan["plan_id"]), plan)
    elif damage == "plan_instance":
        plan["instance"]["instance_id"] = "0" * 16
        _register(layout, plan)
    elif damage == "invalid_kind":
        plan["deployment_kind"] = "upgrade"
        _register(layout, plan)
    elif damage == "plan_inputs":
        plan["inputs"] = []
        _register(layout, plan)
    elif damage == "frozen_environment":
        _write(release.resolved_environment, b"LYRAFLOCK_AI_PORT=9099\n")
    elif damage == "old_projection":
        spec = deployment_release_input_specs_by_digest_key()["runtime_configuration_deployment_digest"]
        relative = spec.relative_path
        projection = json.loads((release.root / relative).read_bytes())
        projection.pop("deployment_export_fields")
        projection["schema"] = "lyraflockRuntimeConfigurationDeployment/v2"
        _write(release.root / relative, projection)
    elif damage == "instance_shape":
        _write(release.instance_binding, {"schema": "lyraflockDeploymentInstanceBinding/v1"})
    else:
        query = json.loads(release.knowledge_query_binding.read_bytes())
        query["source_commit"] = "b" * 40
        _write(release.knowledge_query_binding, query)
    report = _collect(layout)
    assert report["collection_status"] == "partial"
    assert any(item["section"] == section and item["status"] == status for item in report["gaps"])
    if damage in {"plan_digest", "plan_instance", "plan_inputs", "invalid_kind",
                  "frozen_environment", "old_projection"}:
        assert not report["configuration"]["frozen"]
    if damage in {"plan_digest", "plan_instance", "plan_inputs", "invalid_kind"}:
        assert report["instance"]["identity_status"] == "recorded_binding"
        assert "source" not in report["management"]
    assert "not-a-product-version" not in json.dumps(report)


def test_unique_prepared_release_and_changed_profile_are_distinct_from_active_configuration(
    deployment: tuple[DeploymentLayout, DeploymentReleaseLayout, dict[str, Any]], tmp_path: Path,
) -> None:
    layout, release, plan = deployment
    declared = release.profile_snapshot.read_bytes() + b"LYRAFLOCK_AI_PORT=9099\n"
    profile = tmp_path / "profile.env"
    _write(profile, declared)
    layout.active_release_pointer.unlink()
    run = json.loads(layout.run_file(plan["plan_id"]).read_bytes())
    run["status"] = "candidate_passed"
    _write(layout.run_file(plan["plan_id"]), run)
    report = _collect(layout, profile_path=profile)
    assert report["collection_status"] == "complete"
    assert report["consistency"] == "stable"
    assert report["release"]["selected_release_id"] is None
    assert report["release"]["registered_release_id"] == release.root.name
    values = report["configuration"]
    assert next(row["value"] for row in values["declared"] if row["name"] == "LYRAFLOCK_AI_PORT") == 9099
    assert next(row["value"] for row in values["frozen"] if row["name"] == "LYRAFLOCK_AI_PORT") == 8088


def test_static_export_cli_runs_with_only_the_standard_library(
    deployment: tuple[DeploymentLayout, DeploymentReleaseLayout, dict[str, Any]],
) -> None:
    """隔离进程验证真实 CLI 与导出依赖；解释器版本匹配由专门运行时用例负责。"""

    layout, _release, _plan = deployment
    code = """import json, pathlib, sys
from types import SimpleNamespace
from unittest.mock import patch
root = pathlib.Path(sys.argv[1])
sys.path[:0] = [str(root / 'src'), str(root)]
from agent_contracts.deployment import python_runtime
from deploy.deploy import main
expected = python_runtime.load_python_runtime_requirement(root)
interpreter = SimpleNamespace(version_info=(expected.major, expected.minor, expected.patch))
with patch.object(python_runtime, 'sys', interpreter):
    result = main(['--operator', 'deployment-export', '--deployment-root', sys.argv[2], '--stdout'])
assert not any(name == 'app' or name.startswith(('app.', 'pydantic', 'psycopg')) for name in sys.modules)
raise SystemExit(result)
"""
    completed = subprocess.run([sys.executable, "-IBS", "-c", code, str(REPOSITORY_ROOT), str(layout.root)],
                               capture_output=True, text=True, check=True, timeout=10)
    report = json.loads(completed.stdout)
    assert report["schema"] == DEPLOYMENT_EXPORT_SCHEMA
    assert report["collection_status"] == "complete"
    assert report["observations"] == {"status": "not_requested"}
    assert not layout.exports.exists()


@pytest.mark.parametrize("damage", ("profile", "runtime_policy"))
def test_installed_export_reports_local_material_damage_without_blocking_identity(
    deployment: tuple[DeploymentLayout, DeploymentReleaseLayout, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], damage: str,
) -> None:
    """真实 CLI 在已核安装身份内保留局部缺口；普通命令仍要求完整冻结材料。"""

    layout, release, _plan = deployment
    monkeypatch.setattr(cli_commands, "REPOSITORY_ROOT", release.root)
    monkeypatch.setattr(deployment_cli, "REPOSITORY_ROOT", release.root)
    # 此处断言入口与材料边界，解释器版本匹配由运行时专门用例负责。
    monkeypatch.setattr(local_io, "validate_control_python_runtime", lambda _root: None)
    path = release.profile_snapshot if damage == "profile" else release.instance_runtime_policy
    _write(path, b"invalid-frozen-material\n")
    prefix = ("--operator", "--bound-deployment-root", str(layout.root))
    assert main((*prefix, "deployment-export", "--stdout")) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["schema"] == DEPLOYMENT_EXPORT_SCHEMA and report["collection_status"] == "partial"
    assert report["instance"]["command_name"] == "lyfk-fixture"
    section = ("frozen_profile" if damage == "profile"
               else "instance_material:" + path.relative_to(release.root).as_posix())
    assert any(item["section"] == section for item in report["gaps"])
    assert not layout.exports.exists()
    with pytest.raises(SystemExit) as help_exit:
        main((*prefix, "status", "--help"))
    assert help_exit.value.code == 0
    assert "lyfk-fixture status" in capsys.readouterr().out
    assert main((*prefix, "status", "--quick")) == 2
    assert "INSTANCE_BINDING_DRIFT" in capsys.readouterr().err


@pytest.mark.parametrize("conflict", (
    "binding_missing", "binding_invalid", "binding_foreign", "bound_root", "explicit_root",
))
def test_installed_export_rejects_unconfirmed_identity_before_help_or_output(
    deployment: tuple[DeploymentLayout, DeploymentReleaseLayout, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path, conflict: str,
) -> None:
    """局部采集不跳过安装身份核验，实际导出沿统一目标守卫拒绝跨实例。"""

    layout, release, _plan = deployment
    monkeypatch.setattr(cli_commands, "REPOSITORY_ROOT", release.root)
    other = str(tmp_path / "other")
    arguments = ["--operator", "--bound-deployment-root", str(layout.root), "deployment-export", "--help"]
    if conflict == "binding_missing":
        release.instance_binding.unlink()
    elif conflict in {"binding_invalid", "binding_foreign"}:
        binding = json.loads(release.instance_binding.read_bytes())
        binding["command_name" if conflict == "binding_invalid" else "deployment_root"] = (
            "invalid command" if conflict == "binding_invalid" else other
        )
        _write(release.instance_binding, binding)
    elif conflict == "bound_root":
        arguments[2] = other
    else:
        arguments[4:] = ["--deployment-root", other, "--stdout"]
    assert main(arguments) == 2
    captured = capsys.readouterr()
    assert not captured.out
    assert ("INSTANCE_BINDING_DRIFT" if conflict.startswith("binding_") else "INSTANCE_TARGET_MISMATCH") in captured.err
    assert not layout.exports.exists()


@pytest.mark.parametrize("failure", ["missing", "symlink", "oversized", "permission", "depth"])
def test_unavailable_input_retains_static_results_and_a_specific_gap(
    deployment: tuple[DeploymentLayout, DeploymentReleaseLayout, dict[str, Any]],
    failure: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    layout, release, _plan = deployment
    path = release.knowledge_query_binding
    if failure == "missing":
        path.unlink()
        expected = "missing"
    elif failure == "symlink":
        target = tmp_path / "outside.json"
        path.rename(target)
        path.symlink_to(target)
        expected = "refused"
    elif failure == "oversized":
        with path.open("wb") as stream:
            stream.truncate(3 * 1024 * 1024 + 1)
        expected = "not_collected"
    elif failure == "depth":
        _write(path, b'{"x":' + b"[" * 24 + b"0" + b"]" * 24 + b"}")
        expected = "invalid"
    else:
        def deny(selected: Path, *, maximum_bytes: int) -> bytes:
            if selected == path:
                raise PermissionError("private-error-text")
            return read_stable_bytes(selected, maximum_bytes=maximum_bytes)

        monkeypatch.setattr(deployment_export, "read_stable_bytes", deny)
        expected = "permission_denied"
    report = _collect(layout)
    assert report["collection_status"] == "partial"
    if failure == "permission":
        assert report["consistency"] == "stable"
        assert report["observations"] == {"status": "not_requested"}
    assert report["product"]["release_version"]
    assert any(item["section"] == "knowledge_binding" and item["status"] == expected for item in report["gaps"])
    assert "private-error-text" not in json.dumps(report)


def test_target_and_foreign_binding_are_rejected_before_reading_another_instance(
    deployment: tuple[DeploymentLayout, DeploymentReleaseLayout, dict[str, Any]], tmp_path: Path,
) -> None:
    layout, release, _plan = deployment
    alias = tmp_path / "alias"
    alias.symlink_to(layout.root, target_is_directory=True)
    with pytest.raises(DeploymentControlError) as rejected:
        _collect(DeploymentLayout(alias))
    assert rejected.value.diagnostics[0].code == "EXPORT_TARGET_UNTRUSTED"
    binding = json.loads(release.instance_binding.read_bytes())
    binding["deployment_root"] = str(tmp_path / "other-instance")
    _write(release.instance_binding, binding)
    with pytest.raises(DeploymentControlError) as rejected:
        _collect(layout)
    assert rejected.value.diagnostics[0].code == "INSTANCE_TARGET_MISMATCH"


def test_collection_budget_counts_failed_reads_and_reuses_captured_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """多个合法小文件共享总读取预算；缓存和失败不会重新取得额度。"""

    known, failed, excess = (tmp_path / name for name in ("known.json", "failed.json", "excess.json"))
    content = _write(known, {"known": True})
    failed_content = _write(failed, b"abcd")
    _write(excess, b"1")
    monkeypatch.setattr(deployment_export, "_MAX_COLLECTION_BYTES", len(content) + len(failed_content) + 2)
    reads: list[Path] = []

    def capture(path: Path, *, maximum_bytes: int) -> bytes:
        reads.append(path)
        raw = read_stable_bytes(path, maximum_bytes=maximum_bytes)
        if path == failed:
            raise OSError("synthetic failure after reading")
        return raw

    monkeypatch.setattr(deployment_export, "read_stable_bytes", capture)
    observed_times = iter(f"2026-11-10T08:00:{second:02d}+00:00" for second in range(5))
    monkeypatch.setattr(deployment_export, "_now", lambda: next(observed_times))
    collection = deployment_export._Collection()
    assert collection.document("known", known) == {"known": True}
    assert collection.read("same_source", known) == content
    assert collection.read("failed", failed) is None
    assert collection.read("excess", excess) is None
    assert collection.read("retry", failed) is None
    assert reads == [known, failed]
    assert collection.sources["known"]["observed_at"] == collection.sources["same_source"]["observed_at"]
    assert collection.sources["failed"]["observed_at"] != collection.sources["retry"]["observed_at"]
    assert collection.digests["known"] == collection.digests["same_source"]
    assert {item["section"] for item in collection.gaps if item["code"] == "EXPORT_COLLECTION_LIMIT"} == {
        "excess", "retry",
    }
    assert all(item["status"] == "not_collected" for item in collection.gaps if item["section"] != "failed")


@pytest.mark.parametrize("case", ["valid", "changed", "large", "partial_images", "mismatched_images"])
def test_package_plan_keeps_git_payload_and_release_snapshot_identities_distinct(
    deployment: tuple[DeploymentLayout, DeploymentReleaseLayout, dict[str, Any]], case: str,
) -> None:
    layout, release, plan = deployment
    manifest = json.loads(release.snapshot_manifest.read_bytes())
    files = [PackageFile(path, digest, (release.root / path).stat().st_size, False)
             for path, digest in manifest["files"].items()]
    files.extend(PackageFile(path, "1" * 64, 1, executable) for path, executable in (
        ("deploy/deploy.py", False), ("management/python", True), ("management/uv", True),
    ))
    images = {role: {"reference": f"{spec.repository}@sha256:" + "2" * 64,
                     "image_id": "sha256:" + "d" * 64, "archive": f"images/{role}.tar"}
              for role, spec in deployment_image_specs_by_role().items()}
    files.extend(PackageFile(value["archive"], "3" * 64, 1, False) for value in images.values())
    if case == "large":
        # 原生运行时的合法成员清单同时超过通用 JSON 的节点与字节预算；不读取对应载荷。
        files.extend(PackageFile(f"management/lib/{'module_' * 27}{index:05}.py", "1" * 64, 1, False)
                     for index in range(17_000))
    package = DeploymentPackage(
        json.loads((release.root / "release/current.json").read_bytes())["release_version"],
        {**plan["source"], "commit_time": "2026-11-08T00:00:00Z"},
        {"os": "linux", "architecture": "amd64", "runtime_mode": "container"},
        ("application",),
        tuple(sorted(files, key=lambda item: item.path)),
        PackageManagement(
            "management/python",
            "management/uv",
            "deploy/deploy.py",
            "3.12.10",
            "0.13.7",
            (PLAN_SCHEMA, PACKAGE_PLAN_SCHEMA),
            (RUN_SCHEMA,),
            ("lyraflockDeploymentInstanceBinding/v1",),
        ),
        plan["build"]["recipe_digest"],
        images,
        (),
    )
    description_bytes = _write(release.root / "deploy/package.json", package.canonical_bytes())
    description_digest = hashlib.sha256(description_bytes).hexdigest()
    payload_digest = package.payload_digest
    snapshot_digest = package_snapshot_digest(package)
    plan["schema"] = PACKAGE_PLAN_SCHEMA
    plan["package"] = {"description_sha256": description_digest, "payload_digest": payload_digest,
                       "snapshot_digest": snapshot_digest}
    plan["inputs"]["package_description_digest"] = description_digest
    plan["build"].update({"prebuilt": images, "build_time": package.source["commit_time"]})
    _register(layout, plan)
    if case in {"partial_images", "mismatched_images"}:
        run_path = layout.run_file(plan["plan_id"])
        run = json.loads(run_path.read_bytes())
        run["status"] = "running"
        role = next(iter(images))
        run["image_ids"] = {role: images[role]["image_id"] if case == "partial_images" else "sha256:" + "a" * 64}
        _write(run_path, run)
        layout.active_release_pointer.unlink()
    snapshot = _write(release.snapshot_manifest, {
        "schema": RELEASE_SNAPSHOT_SCHEMA, "commit": package.source["commit"],
        "tree_digest": snapshot_digest,
        "files": {**{item.path: item.sha256 for item in package.files},
                  "deploy/package.json": description_digest},
    })
    if case == "large":
        assert len(snapshot) > deployment_export._MAX_INPUT_BYTES
        assert len(description_bytes) > deployment_export._MAX_INPUT_BYTES
    if case == "changed":
        document = package.document()
        document["release_version"] = "99.0.0"
        _write(release.root / "deploy/package.json", document)
    report = _collect(layout)
    assert report["source"]["git_tree_digest"] == package.source["tree_digest"]
    assert report["source"]["snapshot_digest"] == snapshot_digest
    assert report["source"]["git_tree_digest"] != report["source"]["snapshot_digest"]
    if case == "changed":
        assert report["collection_status"] == "partial"
        assert report["package"]["status"] == "unconfirmed"
        assert "99.0.0" not in json.dumps(report)
    else:
        assert report["collection_status"] == ("partial" if case.endswith("images") else "complete")
        assert report["package"]["payload_digest"] == payload_digest
        assert report["package"]["description_sha256"] == description_digest
        if case == "partial_images":
            frozen = report["resources"]["frozen"]["images"]
            assert frozen["image_ids"] == run["image_ids"]
            assert frozen["unrecorded_roles"] == sorted(images.keys() - run["image_ids"].keys())
            assert {"section": "deployment_run", "status": "incomplete",
                    "code": "EXPORT_IMAGE_BINDING_INCOMPLETE"} in report["gaps"]
        elif case == "mismatched_images":
            assert "images" not in report["resources"]["frozen"]
            assert {"section": "deployment_run", "status": "invalid",
                    "code": "EXPORT_IMAGE_BINDING_INVALID"} in report["gaps"]


@pytest.mark.parametrize("case", ["complete", "exhausted", "malformed", "invalid_health"])
def test_observations_reuse_one_budget_and_never_turn_unhealthy_into_incomplete(
    deployment: tuple[DeploymentLayout, DeploymentReleaseLayout, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    from deploy import operator_control

    layout, _release, _plan = deployment
    calls: list[str] = []
    now = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])

    def services(*_args: object) -> dict[str, dict[str, object]]:
        calls.append("services")
        if case == "exhausted":
            now[0] = 6.0
        result = {role: {"present": True, "running": False, "health": "unhealthy", "restart_count": 2,
                         "private": "probe-canary"} for role in ("backend", "gateway")}
        if case == "malformed":
            del result["backend"]["running"]
        elif case == "invalid_health":
            result["backend"]["health"] = "health-private-canary"
        return result

    def systemd(*_args: object) -> dict[str, object]:
        calls.append("systemd")
        return {"compliant": False, "private": "probe-canary"}

    def forbidden(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("导出不调用读取凭据的完整快速状态或存储检查")

    monkeypatch.setattr(operator_control, "_quick_services", services)
    monkeypatch.setattr(operator_control, "_systemd_status", systemd)
    monkeypatch.setattr(operator_control, "status_document", forbidden)
    monkeypatch.setattr(operator_control, "_storage_status", forbidden)
    _, report = deployment_export.collect_deployment_export(
        deployment_root=layout.root, observe=True,
        runner_factory=lambda: cast(CommandRunner, object()),
    )
    assert "probe-canary" not in json.dumps(report)
    assert "health-private-canary" not in json.dumps(report)
    observations = cast(dict[str, Any], report["observations"])
    if case == "exhausted":
        assert calls == ["services"]
        assert report["collection_status"] == observations["status"] == "partial"
        assert observations["checks"]["services"]["code"] == "STATUS_BUDGET_EXHAUSTED"
    elif case == "malformed":
        assert calls == ["services", "systemd"]
        assert report["collection_status"] == observations["status"] == "partial"
        assert observations["checks"]["services"]["backend"]["code"] == "EXPORT_OBSERVATION_INVALID"
        assert observations["checks"]["services"]["gateway"]["running"] is False
    elif case == "invalid_health":
        assert calls == ["services", "systemd"]
        assert report["collection_status"] == observations["status"] == "partial"
        assert observations["checks"]["services"]["backend"]["running"] is False
        assert "health" not in observations["checks"]["services"]["backend"]
        assert {"section": "observations.services.backend", "status": "invalid",
                "code": "EXPORT_OBSERVATION_INVALID"} in cast(list[dict[str, str]], report["gaps"])
    else:
        assert calls == ["services", "systemd"]
        assert report["collection_status"] == observations["status"] == "complete"
        assert observations["checks"]["services"]["backend"]["running"] is False
        assert observations["checks"]["systemd"]["compliant"] is False


@pytest.mark.parametrize("lookup", ["absent", "ambiguous", "query_failed"])
def test_observation_distinguishes_absent_container_from_failed_lookup(
    deployment: tuple[DeploymentLayout, DeploymentReleaseLayout, dict[str, Any]], lookup: str,
) -> None:
    """成功空查询保留未运行事实；身份歧义和命令失败仍是采集缺口。"""

    layout, _release, _plan = deployment

    class QueryRunner:
        control_environment: dict[str, str] = {}

        def run(self, args: tuple[str, ...], **_kwargs: object) -> CompletedCommand:
            if args[:3] == ("docker", "container", "ls"):
                if lookup == "query_failed":
                    raise control_error("COMMAND_FAILED", "query", "查询失败", "核对查询能力")
                output = "" if lookup == "absent" else "a" * 64 + "\n" + "b" * 64 + "\n"
                return CompletedCommand(args, 0, output, "")
            assert args[:2] == ("systemctl", "is-active")
            return CompletedCommand(args, 3, "inactive\n", "")

    _, report = deployment_export.collect_deployment_export(
        deployment_root=layout.root, observe=True, runner_factory=lambda: cast(CommandRunner, QueryRunner()),
    )
    observations = cast(dict[str, Any], report["observations"])
    assert observations["checks"]["systemd"] == {"compliant": False}
    if lookup == "absent":
        assert report["collection_status"] == observations["status"] == "complete"
        assert observations["checks"]["services"] == {
            role: {"present": False, "running": False} for role in ("backend", "gateway")
        }
    else:
        assert report["collection_status"] == observations["status"] == "partial"
        expected = "COMMAND_FAILED" if lookup == "query_failed" else "REGISTERED_SERVICE_CONTAINER_INVALID"
        assert all(value == {"collection_status": "not_collected", "code": expected}
                   for value in observations["checks"]["services"].values())


@pytest.mark.parametrize("change", [
    "switch", "pointer_during_read", "pointer_after_read", "binding_during_read", "binding_after_read",
    "binding_permission", "pointer_parent_permission",
])
def test_input_change_preserves_static_sources_and_discards_running_observations(
    deployment: tuple[DeploymentLayout, DeploymentReleaseLayout, dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    layout, release, plan = deployment
    changed_path = layout.active_release_pointer if change.startswith("pointer_") else release.knowledge_query_binding

    def switch(path: Path, *, maximum_bytes: int) -> bytes:
        if path == changed_path and change == "binding_permission":
            path.chmod(0)
            raise PermissionError("private-error-text")
        if path == changed_path and change.endswith("_during_read"):
            path.unlink()
        raw = read_stable_bytes(path, maximum_bytes=maximum_bytes)
        if change == "switch" and path == release.knowledge_query_binding:
            _write(layout.active_release_pointer, (str(layout.release_layout("release-b").root) + "\n").encode())
        elif path == changed_path and change.endswith("_after_read"):
            path.unlink()
        elif path == changed_path and change == "pointer_parent_permission":
            path.parent.chmod(stat.S_IMODE(path.parent.stat().st_mode) | 0o022)
        return raw

    monkeypatch.setattr(deployment_export, "read_stable_bytes", switch)
    report = _collect(layout, observe=True)
    assert report["consistency"] == "changed_during_collection"
    assert report["collection_status"] == "partial"
    assert report["observations"] == {"status": "changed_during_collection"}
    if change == "pointer_parent_permission":
        assert "source" not in report
    else:
        assert report["source"]["git_tree_digest"] == plan["source"]["tree_digest"]
    assert report["release"]["selected_release_id"] == (None if change.startswith("pointer_") else release.root.name)
    section = "active_selection" if change.startswith("pointer_") else "knowledge_binding"
    if change.endswith("_permission"):
        assert {"section": section, "status": "permission_denied",
                "code": "EXPORT_INPUT_PERMISSION_DENIED"} in report["gaps"]
        assert "private-error-text" not in json.dumps(report)
    elif change != "switch":
        assert {"section": section, "status": "changed_during_collection",
                "code": "EXPORT_INPUT_CHANGED"} in report["gaps"]


def test_private_delivery_preserves_partial_status_and_refuses_overwrite_or_fallback(
    deployment: tuple[DeploymentLayout, DeploymentReleaseLayout, dict[str, Any]], tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    layout, release, _plan = deployment
    release.knowledge_query_binding.unlink()
    report = _collect(layout)
    receipt = deployment_export.write_deployment_export(layout, report, None)
    saved = Path(cast(str, receipt["output"]))
    assert saved.parent == layout.exports
    assert stat.S_IMODE(saved.stat().st_mode) == 0o600
    assert receipt["saved"] is True
    assert receipt["collection_status"] == report["collection_status"] == "partial"
    original = saved.read_bytes()
    assert json.loads(original) == report
    assert receipt["sha256"] == hashlib.sha256(original).hexdigest()
    with pytest.raises(DeploymentControlError):
        deployment_export.write_deployment_export(layout, report, saved)
    assert saved.read_bytes() == original
    assert not list(layout.exports.glob("*.partial"))
    monkeypatch.chdir(tmp_path)
    with pytest.raises(DeploymentControlError):
        deployment_export.write_deployment_export(layout, report, Path("fallback.json"))
    assert not (tmp_path / "fallback.json").exists()
