"""预制包进入既有快照和镜像阶段的行为验证；微型原件不代表可运行服务。"""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import io
import json
import os
import shlex
import shutil
import sys
import tarfile
from collections.abc import Mapping, Sequence
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import pytest

from agent_contracts.deployment.container import DEPLOYMENT_BUILD_RECIPE_SPEC, DEPLOYMENT_IMAGE_SPECS
from agent_contracts.deployment.layout import DeploymentReleaseLayout, InstallationLayout
from agent_contracts.deployment.package import (
    DeploymentPackage,
    PackageFile,
    PackageManagement,
    parse_deployment_package,
)
from agent_contracts.deployment.python_runtime import load_python_runtime_requirement
from agent_contracts.deployment.release import DEPLOYMENT_RELEASE_INPUT_SPECS
from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.release_identity import APPLICATION_VERSION
from deploy import cli_commands, cli_handlers
from deploy.cli_contract import CliExecutionContext, CliInteraction
from deploy.cli_presentation import HumanPresentationError, render_human_document
from deploy.control_plane import build, candidate, management_runtime, planning, preparation, state_store
from deploy.control_plane.contracts import (
    DEPLOYMENT_CONFIRMATION_ENVIRONMENT,
    PACKAGE_PLAN_SCHEMA,
    PREPARATION_SCHEMA,
    SUPPORTED_PLAN_SCHEMAS,
    CommandExecutionPolicy,
    CompletedCommand,
    DeploymentControlError,
    DeploymentPlanContext,
)
from deploy.control_plane.local_io import deployment_lock, load_json_file, render_env
from deploy.control_plane.management_runtime import ManagementRuntime
from host_filesystem.durability import fsync_directory
from scripts.assets.groups import AssetFile, AssetGroup, AssetReference
from scripts.assets.package_inputs import status_package_resources
from scripts.common import deployment_package
from scripts.common.deployment_package import package_file_identity, package_snapshot_digest, package_snapshot_files
from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.common.stable_file_input import StableFileInputError
from tests.unit.deployment.support import (
    TEST_CONTROL_ENVIRONMENT,
    PlanRunner,
    allow_executor_owned_deployment_layout,
    build_candidate_context,
    read_test_protection_file,
    write_env,
)
from tests.unit.deployment.support import isolated_knowledge_query_host as isolated_knowledge_query_host

pytestmark = [
    pytest.mark.platform_linux,
    pytest.mark.skipif(sys.platform != "linux", reason="预制包部署沿 Linux 文件归属和候选控制面执行"),
]


@pytest.fixture
def package_context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[DeploymentPlanContext, DeploymentPackage]:
    """用候选计划的源身份、真实发布配置与样本镜像构造离线包和部署登记。"""

    allow_executor_owned_deployment_layout(monkeypatch)
    original = build_candidate_context(tmp_path, materialize_release_contracts=False, materialize_layout=True)
    root = tmp_path / "离线 介质"
    plan = copy.deepcopy(dict(original.plan))
    images: dict[str, dict[str, str]] = {}
    payloads = {"deploy/deploy.py": b"entry", "management/python": b"python", "management/uv": b"uv"}
    for spec in DEPLOYMENT_IMAGE_SPECS:
        family_id = images[spec.build_family_root_role]["image_id"] if spec.build_family_root_role else None
        labels = build._expected_image_labels(plan, spec.role, build_family_root_image_id=family_id)
        config = json.dumps({"architecture": "amd64", "os": "linux", "config": {"Labels": labels},
                             "rootfs": {"type": "layers", "diff_ids": []}}).encode()
        config_digest = hashlib.sha256(config).hexdigest()
        archive_name = f"images/{spec.role}.tar"
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode="w") as archive:
            for name, content in {
                f"{config_digest}.json": config,
                "manifest.json": json.dumps([
                    {"Config": f"{config_digest}.json", "RepoTags": None, "Layers": []},
                ]).encode(),
            }.items():
                info = tarfile.TarInfo(name)
                info.size = len(content)
                archive.addfile(info, io.BytesIO(content))
        payloads[archive_name] = raw.getvalue()
        images[spec.role] = {"reference": "registry.example/project@sha256:" + config_digest,
                             "image_id": "sha256:" + config_digest, "archive": archive_name}
    files = []
    for name, content in sorted(payloads.items()):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        executable = name.startswith("management/")
        path.chmod(0o755 if executable else 0o644)
        files.append(PackageFile(name, hashlib.sha256(content).hexdigest(), len(content), executable))
    package = DeploymentPackage(
        APPLICATION_VERSION, {**plan["source"], "commit_time": plan["build"]["build_time"]},
        {"os": "linux", "architecture": "amd64", "runtime_mode": "container"},
        ("toolchain/python", "toolchain/uv"), tuple(files),
        PackageManagement("management/python", "management/uv", "deploy/deploy.py", "3.12.10", "0.13.7",
                          tuple(sorted(SUPPORTED_PLAN_SCHEMAS)), ("lyraflockDeploymentRun/v4",),
                          ("lyraflockDeploymentInstanceBinding/v1",)),
        plan["build"]["recipe_digest"], images, (),
    )
    package = parse_deployment_package(package.document())
    (root / "deploy/package.json").write_bytes(package.canonical_bytes())
    plan["schema"] = PACKAGE_PLAN_SCHEMA
    plan["package"] = {"description_sha256": package.description_digest, "payload_digest": package.payload_digest,
                       "snapshot_digest": package_snapshot_digest(package)}
    plan["inputs"]["package_description_digest"] = package.description_digest
    del plan["build"]["builder"]
    plan["build"]["prebuilt"] = images
    return dataclasses.replace(original, source_root=root, plan=plan, tracked_files=package_snapshot_files(package),
                               instance_binding=None, knowledge_query_binding=None), package


class ImageRunner:
    """只模拟 Docker 的已知内容和 tag，不替代归档格式、载荷摘要或控制面登记。"""

    control_environment = TEST_CONTROL_ENVIRONMENT

    def __init__(self, context: DeploymentPlanContext) -> None:
        self.context = context
        self.calls: list[tuple[str, ...]] = []
        self.present: dict[str, str] = {}
        self.labels = {}
        for spec in DEPLOYMENT_IMAGE_SPECS:
            images = context.plan["build"]["prebuilt"]
            family_id = images[spec.build_family_root_role]["image_id"] if spec.build_family_root_role else None
            self.labels[images[spec.role]["image_id"]] = build._expected_image_labels(
                context.plan, spec.role, build_family_root_image_id=family_id,
            )

    def run(self, args: Sequence[str], *, cwd: Path | None = None, env: Mapping[str, str] | None = None,
            check: bool = True, execution_policy: CommandExecutionPolicy | None = None) -> CompletedCommand:
        command = tuple(args)
        self.calls.append(command)
        if command[:3] == ("docker", "image", "inspect"):
            image_id = self.present.get(command[3])
            return CompletedCommand(command, 0 if image_id else 1, json.dumps([
                {"Id": image_id, "Config": {"Labels": self.labels.get(image_id, {})}},
            ]), "")
        if command[:3] == ("docker", "image", "ls"):
            return CompletedCommand(command, 0, self.present.get(command[-1].removeprefix("reference="), ""), "")
        if command[:3] == ("docker", "image", "load"):
            image = next(item for item in self.context.plan["build"]["prebuilt"].values()
                         if self.context.release_root / item["archive"] == Path(command[4]))
            self.present[image["image_id"]] = image["image_id"]
        elif command[:3] == ("docker", "image", "tag"):
            self.present[command[4]] = command[3]
        else:
            raise AssertionError(f"包路径不应执行其它命令: {command[:3]}")
        return CompletedCommand(command, 0, "", "")


def test_package_snapshot_preserves_original_identity_and_survives_medium_removal(
    package_context: tuple[DeploymentPlanContext, DeploymentPackage],
) -> None:
    context, package = package_context
    runner = ImageRunner(context)
    observed = planning.deployment_input_snapshot(context.source_root, runner, package_input=True)
    assert observed[:3] == (package.source["commit"], package.source["commit_time"], package.source["tree_digest"])
    assert runner.calls == []
    state_store.copy_release_snapshot(context)
    shutil.rmtree(context.source_root)
    state_store.verify_release_snapshot(context)
    snapshot = load_json_file(context.release_layout.snapshot_manifest, label="snapshot")
    assert snapshot["tree_digest"] == package_snapshot_digest(package)
    assert snapshot["tree_digest"] != context.plan["source"]["tree_digest"]
    assert set(snapshot["files"]) == set(package_snapshot_files(package))


@pytest.mark.requires_root
@pytest.mark.parametrize("executable", [True, False])
def test_package_candidate_preflight_resolves_registered_final_interpreter(
    package_context: tuple[DeploymentPlanContext, DeploymentPackage],
    monkeypatch: pytest.MonkeyPatch,
    executable: bool,
) -> None:
    """真实阶段链先登记包快照；介质移除后仍核最终解释器，失去执行权限则拒绝。"""

    context, package = package_context
    plan = dict(context.plan)
    plan.pop("plan_id")
    plan["plan_id"] = hashlib.sha256(dumps_canonical_json(plan).encode()).hexdigest()[:32]
    context = dataclasses.replace(context, plan=plan)
    python = context.release_root / package.management.python
    probes: list[tuple[str, ...]] = []
    monkeypatch.setattr("deploy.protected_instances.read_trusted_root_regular_v1", read_test_protection_file)
    monkeypatch.setattr("deploy.host_file_security.validate_root_exclusive_directory_chain",
                        allow_executor_owned_deployment_layout(monkeypatch))

    class PreflightRunner(ImageRunner):
        def run(self, args: Sequence[str], **kwargs: Any) -> CompletedCommand:
            command = tuple(args)
            if command[0] == str(python):
                assert not context.source_root.exists()
                assert python.read_bytes() == b"python"
                assert command[1:3] == ("-IBS", "-c") and command[-1] == str(context.release_root)
                probes.append(command)
                return CompletedCommand(command, 0, str(python) + "\n", "")
            if command[:2] in {("docker", "version"), ("docker", "compose")}:
                return CompletedCommand(command, 0, "1.0\n", "")
            return super().run(args, **kwargs)

    monkeypatch.setattr(planning, "require_plan_edge_public_identity", lambda **_kwargs: SimpleNamespace(
        public_ipv4s=context.edge_public_identity_ipv4s, digest="a" * 64,
    ))
    monkeypatch.setattr(planning, "require_plugin_configuration_files", lambda _path: 0)
    monkeypatch.setattr(planning, "host_file_contract_preflight", lambda *_args, **_kwargs: {})
    executor = candidate.CandidateExecutor(context, PreflightRunner(context))
    assert not context.release_root.exists()
    for phase in candidate.CANDIDATE_PHASES:
        executor.run["inflight_phase"] = phase.name
        executor._persist()
        if phase.action is candidate.CandidateExecutor._phase_host_preflight and not executable:
            with pytest.raises(DeploymentControlError) as rejected:
                phase.action(executor)
            assert rejected.value.diagnostics[0].code == "REGISTERED_PYTHON_UNAVAILABLE"
            assert probes == []
            return
        phase.action(executor)
        executor.run["completed_phases"].append(phase.name)
        executor.run["inflight_phase"] = None
        executor._persist()
        if phase.action is candidate.CandidateExecutor._phase_snapshot:
            shutil.rmtree(context.source_root)
            if not executable:
                python.chmod(0o644)
        if phase.action is candidate.CandidateExecutor._phase_host_preflight:
            assert len(probes) == 1
            assert executor.run["phase_evidence"][phase.name]["python_executable_digest"] == hashlib.sha256(
                str(python).encode(),
            ).hexdigest()
            return
    pytest.fail("候选阶段链没有执行包解释器预检")


def _materialize_profile_inputs(root: Path, package: DeploymentPackage) -> DeploymentPackage:
    """包计划和准备场景共用当前真源中的实际配置输入，不复制业务默认表。"""

    inputs = set(DEPLOYMENT_BUILD_RECIPE_SPEC.input_paths(DEPLOYMENT_IMAGE_SPECS, DEPLOYMENT_RELEASE_INPUT_SPECS))
    inputs.update(spec.relative_path for spec in DEPLOYMENT_RELEASE_INPUT_SPECS)
    inputs.add(DeploymentReleaseLayout(root).environment_template.relative_to(root).as_posix())
    for relative in inputs:
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((REPOSITORY_ROOT / relative).read_bytes())
        target.chmod(0o644)
    members = sorted(inputs | {item.path for item in package.files})
    package = dataclasses.replace(package, files=tuple(package_file_identity(root / name, name) for name in members))
    (root / "deploy/package.json").write_bytes(package.canonical_bytes())
    return package


@pytest.mark.usefixtures("isolated_knowledge_query_host")
def test_package_build_plan_reads_frozen_inputs_without_git(
    package_context: tuple[DeploymentPlanContext, DeploymentPackage], monkeypatch: pytest.MonkeyPatch,
) -> None:
    context, package = package_context
    root = context.source_root
    package = _materialize_profile_inputs(root, package)
    monkeypatch.setattr(planning, "validate_control_python_runtime", load_python_runtime_requirement)
    monkeypatch.setattr(planning, "active_release_path", lambda *_args: None)
    monkeypatch.setattr(planning, "active_storage_binding", lambda *_args: None)
    monkeypatch.setattr(planning, "require_install_baseline_absent", lambda **_kwargs: None)
    monkeypatch.setattr(planning, "assert_public_endpoint_bindable", lambda *_args: None)

    class PackagePlanRunner(PlanRunner):
        def run(self, args: Sequence[str], **kwargs: object) -> CompletedCommand:
            assert args[0] != "git"
            return super().run(args, **kwargs)  # type: ignore[arg-type]

    planned = planning.build_plan(profile_path=context.profile_path, source_root=root, mode="candidate",
                                  runner=PackagePlanRunner(), package_input=True)
    assert planned.plan["schema"] == PACKAGE_PLAN_SCHEMA
    assert planned.plan["source"] == {name: package.source[name] for name in ("commit", "tree_digest")}
    assert planned.plan["package"]["description_sha256"] == package.description_digest
    assert planned.plan["package"]["snapshot_digest"] == package_snapshot_digest(package)
    assert planned.plan["build"]["prebuilt"] == package.images
    assert "builder" not in planned.plan["build"]
    assert planned.tracked_files == package_snapshot_files(package)
    assert not planned.release_root.exists()


def test_prebuilt_candidate_uses_existing_phase_journal_without_buildx(
    package_context: tuple[DeploymentPlanContext, DeploymentPackage], monkeypatch: pytest.MonkeyPatch,
) -> None:
    context, _ = package_context
    state_store.copy_release_snapshot(context)
    runner = ImageRunner(context)
    executor = candidate.CandidateExecutor(context, runner)
    validated = []
    monkeypatch.setattr(candidate, "_verify_runtime_module_imports",
                        lambda _root, **values: validated.append(values["image_role"]))
    phases = [phase for phase in candidate.CANDIDATE_PHASES if phase.resource_role is not None]
    for phase in phases:
        executor.run["inflight_phase"] = phase.name
        executor._phase_build_image()
        assert executor.run["phase_evidence"][phase.name]["image_id"] == executor.run["image_ids"][phase.resource_role]
    assert validated == [phase.resource_role for phase in phases]
    assert len([call for call in runner.calls if call[:3] == ("docker", "image", "load")]) == len(phases)
    executor.run["inflight_phase"] = phases[0].name
    executor._phase_build_image()
    assert len([call for call in runner.calls if call[:3] == ("docker", "image", "load")]) == len(phases)
    assert executor.run["phase_evidence"][phases[0].name]["reused"] is True
    image = context.plan["build"]["images"][phases[0].resource_role]
    runner.labels["sha256:" + "f" * 64] = runner.labels[runner.present[image]]
    runner.present[image] = "sha256:" + "f" * 64
    with pytest.raises(DeploymentControlError) as failure:
        executor._phase_build_image()
    assert failure.value.diagnostics[0].code == "PREBUILT_IMAGE_IDENTITY_DRIFT"


@pytest.mark.parametrize("query_failure", [False, True])
def test_prebuilt_image_preserves_occupied_instance_tag(
    package_context: tuple[DeploymentPlanContext, DeploymentPackage], monkeypatch: pytest.MonkeyPatch,
    query_failure: bool,
) -> None:
    context, _ = package_context
    state_store.copy_release_snapshot(context)
    runner = ImageRunner(context)
    role = DEPLOYMENT_IMAGE_SPECS[0].role
    target = context.plan["build"]["images"][role]
    occupied_id = "sha256:" + "f" * 64
    runner.present[target] = occupied_id
    if query_failure:
        run = runner.run

        def failed_inspect(args: Sequence[str], **kwargs: object) -> CompletedCommand:
            if tuple(args) == ("docker", "image", "inspect", target):
                return CompletedCommand(tuple(args), 1, "", "temporary query failure")
            return run(args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(runner, "run", failed_inspect)
    with pytest.raises(DeploymentControlError) as failure:
        build._load_prebuilt_image(context, runner, role)
    assert failure.value.diagnostics[0].code == (
        "PREBUILT_TAG_QUERY_FAILED" if query_failure else "PREBUILT_TAG_OCCUPIED"
    )
    assert runner.present[target] == occupied_id
    assert not any(call[:3] == ("docker", "image", "tag") for call in runner.calls)


@pytest.mark.parametrize("verify_existing", [False, True])
def test_package_read_instability_keeps_snapshot_diagnostic(
    package_context: tuple[DeploymentPlanContext, DeploymentPackage], monkeypatch: pytest.MonkeyPatch,
    verify_existing: bool,
) -> None:
    context, _ = package_context
    if verify_existing:
        state_store.copy_release_snapshot(context)

    def changed_member(*_args: object, **_kwargs: object) -> None:
        raise StableFileInputError("file changed during read")

    monkeypatch.setattr(state_store, "package_file_identity", changed_member)
    with pytest.raises(DeploymentControlError) as failure:
        state_store.copy_release_snapshot(context)
    assert failure.value.diagnostics[0].code == ("RELEASE_SNAPSHOT_DRIFT" if verify_existing else "SOURCE_TREE_DRIFT")


def test_package_copy_rejects_changed_executable_identity(
    package_context: tuple[DeploymentPlanContext, DeploymentPackage],
) -> None:
    context, package = package_context
    (context.source_root / package.management.python).chmod(0o644)
    with pytest.raises(DeploymentControlError) as failure:
        state_store.copy_release_snapshot(context)
    assert failure.value.diagnostics[0].code == "SOURCE_TREE_DRIFT"
    assert not context.release_root.exists()


@pytest.mark.usefixtures("isolated_knowledge_query_host")
@pytest.mark.parametrize("runtime_mode,root_input,knowledge_supplied", (
    ("container", "explicit", True), ("management", "explicit", True),
    ("container", "blank", True), ("management", "omitted", True), ("container", "explicit", False),
))
def test_package_prepare_imports_full_environment_into_selected_layout(
    package_context: tuple[DeploymentPlanContext, DeploymentPackage], tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, runtime_mode: str, root_input: str, knowledge_supplied: bool,
) -> None:
    """真实导入器与准备入口共用同次布局；微型包只隔离管理解释器进程，不代表正式运行包。"""

    context, package = package_context
    package = _materialize_profile_inputs(context.source_root, package)
    if runtime_mode == "management":
        image_paths = {item["archive"] for item in package.images.values()}
        shutil.rmtree(context.source_root / "images")
        package = dataclasses.replace(
            package, platform={**package.platform, "runtime_mode": runtime_mode}, images={},
            files=tuple(item for item in package.files if item.path not in image_paths),
        )
        (context.source_root / "deploy/package.json").write_bytes(package.canonical_bytes())
    target = InstallationLayout(tmp_path / "安装  lyfk status 根", "实例 一")
    contract = planning.profile_contract(context.source_root)
    full = {name: context.candidate_environment.get(name, value) for name, value in contract.template_values.items()}
    full["AI_INSTANCE_ROOT"] = str(target.runtime)
    if root_input == "blank":
        full["AI_INSTANCE_ROOT"] = ""
    elif root_input == "omitted":
        full.pop("AI_INSTANCE_ROOT")
    environment = tmp_path / "complete.env"
    write_env(environment, full)
    original_environment = environment.read_bytes()
    monkeypatch.setattr(
        management_runtime, "probe_management_runtime",
        lambda python, _root, **_kwargs: ManagementRuntime(
            python, package.management.python_version, frozenset(package.management.plan_schemas),
            frozenset(package.management.run_schemas), frozenset(package.management.instance_binding_schemas),
        ),
    )
    arguments: tuple[str, ...] = (
        "--operator", "package", "prepare", "--package-root", str(context.source_root),
        "--root", str(target.root), "--directory-name", target.directory_name, "--env", str(environment),
        "--protected-instances-file", context.profile["DEPLOY_PROTECTED_INSTANCES_FILE"],
        "--knowledge-installation", context.profile["DEPLOY_KNOWLEDGE_INSTALLATION"],
        "--command-name", "lyfk-import-test", "--network-cidr", context.profile["DEPLOY_NETWORK_CIDR"],
    )
    execution = CliExecutionContext(
        lambda: pytest.fail("准备和静态导出不应取得宿主执行器"), Mock(spec=CliInteraction),
    )
    if not knowledge_supplied:
        knowledge_index = arguments.index("--knowledge-installation")
        arguments = arguments[:knowledge_index] + arguments[knowledge_index + 2:]
    parsed = cli_commands.parse_cli_arguments(arguments)
    if not knowledge_supplied:
        with pytest.raises(DeploymentControlError) as failure:
            cli_handlers._handle_package_prepare(parsed, execution)
        assert failure.value.diagnostics[0].code == "PREPARATION_INPUT_INVALID"
        assert not target.root.exists()
        assert environment.read_bytes() == original_environment
        return
    result = cli_handlers._handle_package_prepare(parsed, execution)
    document = result.document
    locations = cast(Mapping[str, str], document["locations"])
    frozen = planning.load_profile(Path(locations["profile"]), contract)
    assert frozen["AI_INSTANCE_ROOT"] == str(target.runtime)
    assert frozen["DEPLOYMENT_ROOT"] == str(target.deployment.root)
    assert frozen["DEPLOY_COMMAND_NAME"] == "lyfk-import-test"
    assert frozen["OFFLINE_ASSET_ROOT"] == str(target.resources)
    assert environment.read_bytes() == original_environment
    continuation_argv = cast(Sequence[str], document["continue_argv"])
    continuation = cli_commands.parse_cli_arguments(continuation_argv[3:])
    assert continuation.preparation_id == document["preparation_id"]
    assert continuation.deployment_root == target.deployment.root
    assert not target.deployment.deployment_index_file.exists()
    assert not target.deployment.active_release_pointer.exists()
    if runtime_mode == "management":
        assert document["deployment_status"] == "not_applicable"
        assert continuation.command_spec.name == "deployment-export"
        exported = cli_handlers._handle_deployment_export(continuation, execution)
        assert exported.document["saved"] is True
        report = load_json_file(Path(cast(str, exported.document["output"])), label="export")
        assert (report["management"]["deployment_status"]
                == report["preparation"]["deployment_status"] == "not_applicable")
        shown = render_human_document(result, command_name="lyfk-import-test")
        assert "业务部署需要容器包" in shown and "清单导出命令" in shown
        lines = shown.splitlines()
        assert shlex.split(lines[lines.index("清单导出命令：") + 1]) == list(continuation_argv)
        for invalid in ("unsafe\targument", "unsafe\u202evalue", "x" * 32769):
            invalid_result = dataclasses.replace(result, document={
                **document, "continue_argv": [*continuation_argv, invalid],
            })
            with pytest.raises(HumanPresentationError, match="命令参数无法安全显示"):
                render_human_document(invalid_result)
    else:
        assert document["deployment_status"] == "not_evaluated"
        assert continuation.command_spec.name == "deploy"
        full["AI_INSTANCE_ROOT"] = str(tmp_path / "另一实例")
        write_env(environment, full)
        with pytest.raises(DeploymentControlError) as mismatch:
            cli_handlers._handle_package_prepare(parsed, execution)
        assert mismatch.value.diagnostics[0].code == "INSTANCE_TARGET_MISMATCH"


@pytest.mark.usefixtures("isolated_knowledge_query_host")
@pytest.mark.parametrize("profile_input", ("default-active", "explicit-profile", "missing-active"))
def test_package_prepare_selects_current_instance_profile(
    package_context: tuple[DeploymentPlanContext, DeploymentPackage], tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, profile_input: str,
) -> None:
    """既有实例准备默认读取活动快照；显式配置独立生效，无活动记录不能补猜。"""

    context, package = package_context
    package = _materialize_profile_inputs(context.source_root, package)
    layout = context.deployment_layout
    original_profiles = {context.profile_path: context.profile_path.read_bytes()}
    selected = {**context.profile, "DEPLOY_COMMAND_NAME": "lyfk-prepare-active"}
    if profile_input != "missing-active":
        frozen_path = DeploymentReleaseLayout(context.release_root).profile_snapshot
        frozen_path.parent.mkdir(parents=True)
        write_env(frozen_path, selected)
        original_profiles[frozen_path] = frozen_path.read_bytes()
        layout.active_release_pointer.write_text(str(context.release_root) + "\n")
    profile_arguments: tuple[str, ...] = ()
    if profile_input == "explicit-profile":
        selected = {**selected, "DEPLOY_COMMAND_NAME": "lyfk-prepare-explicit"}
        supplied = tmp_path / "new-profile.env"
        write_env(supplied, selected)
        original_profiles[supplied] = supplied.read_bytes()
        profile_arguments = ("--profile", str(supplied))
    monkeypatch.setattr(
        management_runtime, "probe_management_runtime",
        lambda python, _root, **_kwargs: ManagementRuntime(
            python, package.management.python_version, frozenset(package.management.plan_schemas),
            frozenset(package.management.run_schemas), frozenset(package.management.instance_binding_schemas),
        ),
    )
    parsed = cli_commands.parse_cli_arguments((
        "--operator", "package", "prepare", "--package-root", str(context.source_root),
        "--deployment-root", str(layout.root), *profile_arguments,
    ))
    execution = CliExecutionContext(
        lambda: pytest.fail("准备不应取得宿主执行器"), Mock(spec=CliInteraction),
    )
    if profile_input == "missing-active":
        with pytest.raises(DeploymentControlError) as failure:
            cli_handlers._handle_package_prepare(parsed, execution)
        assert failure.value.diagnostics[0].code == "ACTIVE_PROFILE_UNAVAILABLE"
        assert not tuple(layout.preparations.glob("*.json"))
        assert not layout.active_release_pointer.exists()
    else:
        result = cli_handlers._handle_package_prepare(parsed, execution)
        locations = cast(Mapping[str, str], result.document["locations"])
        prepared_profile = planning.load_profile(
            Path(locations["profile"]), planning.profile_contract(context.source_root),
        )
        assert prepared_profile["DEPLOY_COMMAND_NAME"] == selected["DEPLOY_COMMAND_NAME"]
        assert prepared_profile["DEPLOYMENT_ROOT"] == str(layout.root)
        assert layout.active_release_pointer.read_text() == str(context.release_root) + "\n"
    assert all(path.read_bytes() == content for path, content in original_profiles.items())


@pytest.mark.usefixtures("isolated_knowledge_query_host")
@pytest.mark.parametrize("field", (
    "OFFLINE_ASSET_ROOT", "DEPLOY_SECRET_ROOT", "DEPLOY_PROTECTED_INSTANCES_FILE",
    "DEPLOY_KNOWLEDGE_INSTALLATION", "PLUGIN_CONFIGURATION_HOST_FILE",
))
@pytest.mark.parametrize("alias", [False, True], ids=["direct", "linked"])
def test_package_prepare_rejects_medium_dependencies_before_writing(
    package_context: tuple[DeploymentPlanContext, DeploymentPackage], tmp_path: Path,
    field: str, alias: bool,
) -> None:
    """准备不能把介质内的长期输入冻结进新实例，链接别名也不能绕过该边界。"""
    context, package = package_context
    _materialize_profile_inputs(context.source_root, package)
    target = InstallationLayout(tmp_path / "stable", "application")
    medium = context.source_root
    if alias:
        medium = tmp_path / "medium-alias"
        medium.symlink_to(context.source_root, target_is_directory=True)
    values = {name: value for name, value in context.profile.items() if name not in target.profile_paths()}
    values[field] = str(medium / "inputs" / "plugins.json")
    profile = tmp_path / "site.env"
    write_env(profile, values)
    with pytest.raises(DeploymentControlError) as failure:
        preparation.prepare_package_installation(
            package_root=context.source_root, target=target, profile_source=profile,
        )
    assert failure.value.diagnostics[0].code == "PREPARATION_DEPENDENCY_IN_PACKAGE"
    assert not target.root.exists()
    assert context.source_root.exists()


@pytest.mark.usefixtures("isolated_knowledge_query_host")
def test_prepared_package_survives_medium_removal_and_resumes_same_resource_intent(
    package_context: tuple[DeploymentPlanContext, DeploymentPackage], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """微型包验证耐久记录和资源续作；解释器进程是外部边界，不将夹具字节称为可运行 Python。"""

    context, package = package_context
    package = _materialize_profile_inputs(context.source_root, package)
    content = b"fixed resource fixture"
    group = AssetGroup.from_inputs(
        "linux/amd64", "model/fixture", (AssetFile("model.bin", hashlib.sha256(content).hexdigest()),),
        (AssetReference("release/supply-chain.lock.json", "fixture", "d" * 64),),
    )
    requirements = f"deploy/requirements/{group.input_id}.json"
    path = context.source_root / requirements
    path.parent.mkdir(parents=True)
    path.write_bytes((dumps_canonical_json(dataclasses.asdict(group)) + "\n").encode())
    path.chmod(0o644)
    package = dataclasses.replace(
        package, modules=tuple(sorted((*package.modules, group.module))),
        files=tuple(sorted((*package.files, package_file_identity(path, requirements)), key=lambda item: item.path)),
        resources=({"platform": group.platform, "module": group.module, "input_id": group.input_id,
                    "requirements": requirements},),
    )
    (context.source_root / "deploy/package.json").write_bytes(package.canonical_bytes())
    target = InstallationLayout(tmp_path / "安装 根", "实例 一")
    profile_source = tmp_path / "site.env"
    values = {name: value for name, value in context.profile.items() if name not in target.profile_paths()}
    write_env(profile_source, values)
    probes: list[Path] = []

    def probe(python: Path, root: Path, *, entry: Path | None = None) -> ManagementRuntime:
        probes.append(root)
        assert root != context.source_root
        assert python == root / package.management.python
        assert entry == root / package.management.entry
        return ManagementRuntime(
            python, package.management.python_version,
            frozenset(package.management.plan_schemas), frozenset(package.management.run_schemas),
            frozenset(package.management.instance_binding_schemas),
        )

    monkeypatch.setattr(management_runtime, "probe_management_runtime", probe)
    initial_reads: list[str] = []
    original_package_identity = deployment_package.package_file_identity

    def copy_identity(path: Path, relative: str, **kwargs: object) -> PackageFile:
        initial_reads.append(relative)
        return original_package_identity(path, relative, **kwargs)  # type: ignore[arg-type]

    with monkeypatch.context() as captured:
        captured.setattr(deployment_package, "package_file_identity", copy_identity)
        captured.setattr(state_store, "package_file_identity", copy_identity)
        prepared = preparation.prepare_package_installation(
            package_root=context.source_root, target=target, profile_source=profile_source,
        )
    assert all(initial_reads.count(item["archive"]) == 1 for item in package.images.values())
    assert prepared.document["status"] == "prepared"
    assert not prepared.resources_ready
    assert prepared.document["resource_observation"] == "recorded"
    assert prepared.document["deployment_status"] == "not_evaluated"
    assert not target.deployment.deployment_index_file.exists()
    assert not target.deployment.active_release_pointer.exists()
    assert probes == [prepared.package_root]
    frozen_profile = planning.load_profile(prepared.profile_path, planning.profile_contract(prepared.package_root))
    assert frozen_profile["AI_INSTANCE_ROOT"] == str(target.runtime)
    image_paths = {item["archive"] for item in package.images.values()}
    image_path = prepared.package_root / min(image_paths)
    image_bytes = image_path.read_bytes()
    image_path.write_bytes(bytes([image_bytes[0] ^ 1]) + image_bytes[1:])
    read_members: list[str] = []
    original_identity = deployment_package.package_file_identity

    def identity(path: Path, relative: str, **kwargs: object) -> PackageFile:
        read_members.append(relative)
        return original_identity(path, relative, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(deployment_package, "package_file_identity", identity)
    repeated = preparation.prepare_package_installation(
        package_root=context.source_root, target=target, profile_source=profile_source,
    )
    assert repeated.preparation_id == prepared.preparation_id and repeated.record["inputs"] == prepared.record["inputs"]
    assert image_paths.isdisjoint(read_members)
    shutil.rmtree(context.source_root)
    profile_source.unlink()
    read_paths: list[Path] = []

    def read(path: Path) -> bytes:
        read_paths.append(path)
        return path.read_bytes()

    recorded = preparation.load_package_preparation(target.deployment, prepared.preparation_id, read_bytes=read)
    assert recorded.document["continue_argv"] == prepared.document["continue_argv"]
    assert len(read_paths) == len(set(read_paths))
    asset = target.resources / group.relative_root / "model.bin"
    asset.parent.mkdir(parents=True)
    asset.write_bytes(content)
    resumed = preparation.resume_package_preparation(target.deployment, prepared.preparation_id)
    assert resumed.preparation_id == prepared.preparation_id
    assert resumed.record["inputs"] == prepared.record["inputs"]
    assert resumed.resources_ready
    assert probes == [prepared.package_root] * 3
    assert image_paths.isdisjoint(read_members)
    with pytest.raises(DeploymentControlError) as invalid_image:
        planning.deployment_input_snapshot(resumed.package_root, ImageRunner(context), package_input=True)
    assert invalid_image.value.diagnostics[0].code == "PACKAGE_INPUT_INVALID"
    image_path.write_bytes(image_bytes)
    read_members.clear()
    planning.deployment_input_snapshot(resumed.package_root, ImageRunner(context), package_input=True)
    assert all(read_members.count(path) == 1 for path in image_paths)
    transfers: list[tuple[str, tuple[str, ...], Mapping[str, str]]] = []

    def transfer(executable: str, argv: Sequence[str], environment: Mapping[str, str]) -> None:
        # 原记录的续作锁在进程交接前已释放；新入口可以按同一规范重新取得它。
        with deployment_lock(target.deployment):
            transfers.append((executable, tuple(argv), dict(environment)))
        raise SystemExit(0)

    monkeypatch.setattr(os, "execve", transfer)
    monkeypatch.setenv(DEPLOYMENT_CONFIRMATION_ENVIRONMENT, "explicit-confirmation")
    monkeypatch.setenv("UNRELATED_PREPARATION_VARIABLE", "not-forwarded")
    arguments = ("--operator", "deploy", "--deployment-root", str(target.deployment.root),
                 "--preparation", prepared.preparation_id)
    with pytest.raises(SystemExit) as handed_off:
        management_runtime.handoff_package_manager(resumed, argv=arguments)
    assert handed_off.value.code == 0
    expected_python = resumed.package_root / resumed.package.management.python
    assert transfers[0][:2] == (
        str(expected_python),
        (str(expected_python), "-IBS", str(resumed.package_root / resumed.package.management.entry), *arguments),
    )
    assert transfers[0][2][DEPLOYMENT_CONFIRMATION_ENVIRONMENT] == "explicit-confirmation"
    assert "UNRELATED_PREPARATION_VARIABLE" not in transfers[0][2]
    resumed.package_root.chmod(0o777)
    try:
        with pytest.raises(DeploymentControlError) as untrusted:
            management_runtime.handoff_package_manager(resumed, argv=arguments)
        assert untrusted.value.diagnostics[0].code == "PACKAGE_INPUT_INVALID"
    finally:
        resumed.package_root.chmod(0o700)
    plan_id = context.plan["plan_id"]
    target.deployment.deployment_index_file.write_text(dumps_canonical_json({
        "schema": state_store.INDEX_SCHEMA,
        "deployments": {plan_id: {"release_id": "release-before", "candidate_ref": "candidate-before"}},
    }))
    target.deployment.plan_file(plan_id).write_text('{"schema":"lyraflockDeploymentPlan/unknown"}')
    with pytest.raises(DeploymentControlError) as unsupported:
        management_runtime.handoff_package_manager(resumed, argv=arguments)
    assert unsupported.value.diagnostics[0].code == "MANAGEMENT_FORMAT_UNSUPPORTED"
    assert len(transfers) == 1
    with monkeypatch.context() as current:
        current.setattr("scripts.common.repository_layout.REPOSITORY_ROOT", resumed.package_root)
        current.setattr(sys, "executable", str(resumed.package_root / resumed.package.management.python))
        expected = load_python_runtime_requirement(resumed.package_root)
        current.setattr("agent_contracts.deployment.python_runtime.sys", SimpleNamespace(
            version_info=(expected.major, expected.minor, expected.patch),
        ))
        with pytest.raises(DeploymentControlError) as unsupported:
            management_runtime.handoff_package_manager(resumed, argv=arguments)
        assert unsupported.value.diagnostics[0].code == "MANAGEMENT_FORMAT_UNSUPPORTED"
        assert len(transfers) == 1
    invalid = dict(resumed.record)
    invalid["resources"] = []
    target.deployment.preparation_file(prepared.preparation_id).write_text(dumps_canonical_json(invalid))
    with pytest.raises(DeploymentControlError) as failure:
        preparation.load_package_preparation(target.deployment, prepared.preparation_id)
    assert failure.value.diagnostics[0].code == "PREPARATION_RECORD_INVALID"


@pytest.mark.usefixtures("isolated_knowledge_query_host")
@pytest.mark.parametrize("recovery", ("prepare", "resume"))
def test_incomplete_package_storage_is_synced_before_recovery(
    package_context: tuple[DeploymentPlanContext, DeploymentPackage], tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, recovery: str,
) -> None:
    """目录改名后同步失败仍保留原意图；重试须提交同一目录项后才能推进准备阶段。"""

    context, package = package_context
    package = _materialize_profile_inputs(context.source_root, package)
    target = InstallationLayout(tmp_path / "install", "sample")
    profile = tmp_path / "site.env"
    write_env(profile, {name: value for name, value in context.profile.items() if name not in target.profile_paths()})
    probes: list[Path] = []

    def probe(python: Path, root: Path, **_kwargs: object) -> ManagementRuntime:
        probes.append(root)
        return ManagementRuntime(
            python, package.management.python_version, frozenset(package.management.plan_schemas),
            frozenset(package.management.run_schemas), frozenset(package.management.instance_binding_schemas),
        )

    monkeypatch.setattr(management_runtime, "probe_management_runtime", probe)
    synced: list[Path] = []
    fail_sync = True

    def sync(directory: Path) -> None:
        assert directory == target.deployment.releases
        synced.append(directory)
        if fail_sync:
            raise OSError("synthetic release sync failure")
        fsync_directory(directory)

    monkeypatch.setattr(preparation, "fsync_directory", sync)
    prepare = partial(preparation.prepare_package_installation, package_root=context.source_root,
                      target=target, profile_source=profile)
    with pytest.raises(OSError, match="synthetic release sync failure"):
        prepare()
    records = [path for path in target.deployment.preparations.glob("*.json") if len(path.stem) == 64]
    assert len(records) == 1
    before = records[0].read_bytes()
    pending = preparation.load_package_preparation(target.deployment, records[0].stem)
    assert pending.record["completed_phases"] == []
    assert not pending.resources_ready
    stored_inode = pending.package_root.stat().st_ino
    if recovery == "resume":
        shutil.rmtree(context.source_root)
        profile.unlink()
        recover = partial(preparation.resume_package_preparation, target.deployment, pending.preparation_id)
    else:
        recover = prepare
    with pytest.raises(OSError, match="synthetic release sync failure"):
        recover()
    assert records[0].read_bytes() == before
    assert probes == []
    fail_sync = False
    result = recover()
    assert result.preparation_id == pending.preparation_id
    assert result.record["inputs"] == pending.record["inputs"]
    assert result.package_root.stat().st_ino == stored_inode
    assert result.resources_ready
    assert len(synced) == 3
    assert recover().resources_ready
    assert len(synced) == 3
    assert not target.deployment.active_release_pointer.exists()
    assert not target.deployment.deployment_index_file.exists()


def test_management_handoff_verification_defers_only_declared_image_payload(
    package_context: tuple[DeploymentPlanContext, DeploymentPackage], monkeypatch: pytest.MonkeyPatch,
) -> None:
    context, package = package_context
    read_members: list[str] = []
    original = deployment_package.package_file_identity

    def identity(path: Path, relative: str, **kwargs: object) -> PackageFile:
        read_members.append(relative)
        return original(path, relative, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(deployment_package, "package_file_identity", identity)
    assert deployment_package.verify_package_management(context.source_root) == package
    image_paths = {item["archive"] for item in package.images.values()}
    assert set(read_members) == {item.path for item in package.files} - image_paths
    image_path = context.source_root / next(iter(image_paths))
    raw = image_path.read_bytes()
    image_path.write_bytes(b"X" + raw[1:])
    deployment_package.verify_package_management(context.source_root)
    with pytest.raises(ValueError, match="package_member_content_mismatch"):
        deployment_package.verify_package(context.source_root)
    python = context.source_root / package.management.python
    python.write_bytes(b"X" + python.read_bytes()[1:])
    with pytest.raises(ValueError, match="package_member_content_mismatch"):
        deployment_package.verify_package_management(context.source_root)


def test_package_manager_checks_trust_before_probe_and_current_runtime_return(
    package_context: tuple[DeploymentPlanContext, DeploymentPackage], monkeypatch: pytest.MonkeyPatch,
) -> None:
    context, package = package_context

    def never_probe(*_args: object, **_kwargs: object) -> ManagementRuntime:
        pytest.fail("不可信目录不能启动目标管理解释器")

    monkeypatch.setattr(management_runtime, "probe_management_runtime", never_probe)
    for path in (context.source_root, context.source_root / "deploy", context.source_root.parent):
        before = path.stat().st_mode & 0o7777
        path.chmod(0o777)
        try:
            with pytest.raises(DeploymentControlError) as failure:
                management_runtime.handoff_package_manager(context.source_root, argv=("plan",))
            assert failure.value.diagnostics[0].code == "PACKAGE_INPUT_INVALID"
        finally:
            path.chmod(before)
    with monkeypatch.context() as current:
        current.setattr("scripts.common.repository_layout.REPOSITORY_ROOT", context.source_root)
        current.setattr(sys, "executable", str(context.source_root / package.management.python))
        context.source_root.chmod(0o777)
        with pytest.raises(DeploymentControlError) as failure:
            management_runtime.handoff_package_manager(context.source_root, argv=("plan",))
        assert failure.value.diagnostics[0].code == "PACKAGE_INPUT_INVALID"
        context.source_root.chmod(0o755)


def test_package_image_region_cannot_exclude_management_code(
    package_context: tuple[DeploymentPlanContext, DeploymentPackage],
) -> None:
    _context, package = package_context
    role, image = next(iter(package.images.items()))
    redirected = {**package.images, role: {**image, "archive": package.management.entry}}
    with pytest.raises(ValueError, match="package_image_archive_invalid"):
        parse_deployment_package(dataclasses.replace(package, images=redirected).document())
    with pytest.raises(ValueError, match="package_image_management_overlap"):
        parse_deployment_package(dataclasses.replace(
            package, management=dataclasses.replace(package.management, entry=image["archive"]),
        ).document())
    extra = PackageFile("images/helper.py", "a" * 64, 1, False)
    with pytest.raises(ValueError, match="package_image_management_overlap"):
        parse_deployment_package(dataclasses.replace(
            package, files=tuple(sorted((*package.files, extra), key=lambda item: item.path)),
        ).document())


def test_prepared_identity_survives_unavailable_recorded_resource_metadata(
    package_context: tuple[DeploymentPlanContext, DeploymentPackage], tmp_path: Path,
) -> None:
    """真实固定 OCI 小清单失效只影响资源证明；记录身份和冻结配置仍可读取。"""

    context, package = package_context
    assets = tmp_path / "resources"
    config = b'{"architecture":"amd64","os":"linux"}'
    config_digest = hashlib.sha256(config).hexdigest()
    layer = b"fixed layer"
    layer_digest = hashlib.sha256(layer).hexdigest()
    manifest = json.dumps({"schemaVersion": 2, "layers": [{
        "mediaType": "application/vnd.oci.image.layer.v1.tar", "digest": "sha256:" + layer_digest,
        "size": len(layer),
    }], "config": {
        "mediaType": "application/vnd.oci.image.config.v1+json", "digest": "sha256:" + config_digest,
        "size": len(config),
    }}).encode()
    manifest_digest = hashlib.sha256(manifest).hexdigest()
    index = json.dumps({"schemaVersion": 2, "manifests": [{
        "mediaType": "application/vnd.oci.image.manifest.v1+json", "digest": "sha256:" + manifest_digest,
        "size": len(manifest), "platform": {"os": "linux", "architecture": "amd64"},
    }]}).encode()
    locked = "registry.example/tiny:1@sha256:" + hashlib.sha256(index).hexdigest()
    group = AssetGroup.from_inputs("linux/amd64", "supply-chain/components", (), (
        AssetReference.from_value("release/supply-chain.lock.json", "container_images/tiny", locked),
    ))
    requirements = f"deploy/requirements/{group.input_id}.json"
    members = {
        "release/supply-chain.lock.json": json.dumps({"container_images": {"tiny": locked}}).encode(),
        "scripts/assets/catalog.toml": b'[modules."supply-chain/components"]\nkind="supply-components"\n',
        requirements: (dumps_canonical_json(dataclasses.asdict(group)) + "\n").encode(),
    }
    files = list(package.files)
    for relative, raw in members.items():
        path = context.source_root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        files.append(package_file_identity(path, relative))
    package = dataclasses.replace(
        package, modules=(*package.modules, group.module), files=tuple(sorted(files, key=lambda item: item.path)),
        resources=({"platform": group.platform, "module": group.module, "input_id": group.input_id,
                    "requirements": requirements},),
    )
    (context.source_root / "deploy/package.json").write_bytes(package.canonical_bytes())
    for relative, raw in {
        "tiny/index.json": index, "tiny/oci-layout": b'{"imageLayoutVersion":"1.0.0"}',
        "tiny/blobs/sha256/" + config_digest: config, "tiny/blobs/sha256/" + manifest_digest: manifest,
        "tiny/blobs/sha256/" + layer_digest: layer,
    }.items():
        path = assets / group.relative_root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
    observed = status_package_resources(
        context.source_root, assets, expected_description_sha256=package.description_digest,
    )
    assert {item.status for _, items in observed for item in items} == {"ready"}
    layout = context.deployment_layout
    profile_bytes = render_env({"OFFLINE_ASSET_ROOT": str(assets)})
    inputs = {"deployment_root": str(layout.root), "description_sha256": package.description_digest,
              "snapshot_digest": package_snapshot_digest(package),
              "profile_sha256": hashlib.sha256(profile_bytes).hexdigest(),
              "protected_instances_sha256": "f" * 64}
    preparation_id = hashlib.sha256(dumps_canonical_json(inputs).encode()).hexdigest()
    destination = preparation._preparation_release(layout, package, preparation_id)
    shutil.copytree(context.source_root, destination)
    layout.preparations.mkdir()
    layout.preparation_profile(preparation_id).write_bytes(profile_bytes)
    layout.preparation_description(preparation_id).write_bytes(package.canonical_bytes())
    record: dict[str, Any] = {
        "schema": PREPARATION_SCHEMA, "preparation_id": preparation_id, "inputs": inputs,
        "completed_phases": ["package_stored", "runtime_verified"], "updated_at": "2026-11-08T00:00:00Z",
        "resources": [{"platform": group.platform, "module": group.module, "input_id": group.input_id,
                       "files": [dataclasses.asdict(item) for item in observed[0][1]]}],
    }
    saved = preparation._save_record(layout, record)
    assert saved.resources_ready
    index_path = assets / group.relative_root / "tiny/index.json"
    index_path.unlink()
    for missing in (True, False):
        if not missing:
            index_path.write_bytes(b"{}")
        loaded = preparation.load_package_preparation(layout, preparation_id)
        assert loaded.package == package and loaded.record["inputs"] == inputs
        assert loaded.record["resources"] == record["resources"]
        assert loaded.document["resource_verification"]["status"] == "unavailable"
        assert not loaded.resources_ready
    invalid = copy.deepcopy(record)
    invalid["resources"][0]["files"][0]["relative_path"] = "../outside"
    layout.preparation_file(preparation_id).write_text(dumps_canonical_json(invalid))
    with pytest.raises(DeploymentControlError) as failure:
        preparation.load_package_preparation(layout, preparation_id)
    assert failure.value.diagnostics[0].code == "PREPARATION_RECORD_INVALID"
