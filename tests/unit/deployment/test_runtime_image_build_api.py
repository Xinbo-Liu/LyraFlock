"""验证部署角色镜像的构建输入、身份、启动模块和验收记录。"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest

import deploy.control_plane.contracts as control_contracts
from agent_contracts.deployment.configuration import DEPLOYMENT_INPUT_SPECS
from agent_contracts.deployment.container import (
    DEPLOYMENT_BUILD_RECIPE_SPEC,
    DEPLOYMENT_IMAGE_SPECS,
    DEPLOYMENT_SOURCE_DEPENDENCY_CONTEXT,
    deployment_image_specs_by_role,
)
from agent_contracts.deployment.layout import DeploymentReleaseLayout
from agent_contracts.deployment.release import (
    DEPLOYMENT_RELEASE_INPUT_SPECS,
    deployment_release_input_specs_by_digest_key,
)
from deploy import temporary_container
from deploy.control_plane import build as control_build
from deploy.control_plane import local_io as control_local_io
from deploy.control_plane import planning as control_planning
from deploy.control_plane.contracts import (
    CommandExecutionPolicy,
    CompletedCommand,
    DeploymentControlError,
)
from deploy.control_plane.diagnostics import control_error
from deploy.runtime_module_authorization import validated_runtime_module_contract
from scripts.assets import dependency_inputs
from scripts.assets import planning as asset_planning
from scripts.assets.groups import AssetFile, AssetGroup
from scripts.assets.locked_inputs import AssetPreparationError
from scripts.common.python_layout import repository_layout_packages
from scripts.common.repository_layout import REPOSITORY_ROOT
from tests.unit.deployment.support import TEST_CONTROL_ENVIRONMENT
from tests.unit.deployment.support import StaticCommandRunner as _StaticRunner
from tests.unit.deployment.support import build_candidate_context as _build_context
from tests.unit.deployment.support import diagnostic_code as _diagnostic_code


class _RecordingRunner:
    """记录无 shell 构建与验收命令并统一返回成功。"""

    def __init__(self) -> None:
        self.commands: list[tuple[str, ...]] = []
        self.execution_policies: list[CommandExecutionPolicy | None] = []

    @property
    def control_environment(self) -> Mapping[str, str]:
        """返回测试固定的最小控制环境。"""

        return TEST_CONTROL_ENVIRONMENT

    def run(
        self,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        check: bool = True,
        execution_policy: CommandExecutionPolicy | None = None,
    ) -> CompletedCommand:
        """记录命令；本测试通过独立边界替身提供镜像 inspect 身份。"""

        del cwd, env, check
        command = tuple(args)
        self.commands.append(command)
        self.execution_policies.append(execution_policy)
        stdout = "e" * 64 + "\n" if command[:2] == ("docker", "create") else ""
        return CompletedCommand(command, 0, stdout, "")


@pytest.mark.parametrize(
    "failure", ("unknown-create", "start-failed", "cleanup-unconfirmed", "create-budget-exhausted"),
)
def test_temporary_container_requires_owned_identity_and_confirmed_cleanup(
    monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    """未取得身份不启动或猜测清理；已取得身份则在失败与预算耗尽后仍确认缺席。"""
    container_id = "e" * 64
    create = ("docker", "create", "--rm", "probe-image")
    start = ("docker", "start", "--attach", container_id)
    remove = ("docker", "container", "rm", "--force", container_id)
    remaining = ("docker", "container", "ls", "--all", "--quiet", "--no-trunc", "--filter", f"id={container_id}")
    clock = [0.0]
    monkeypatch.setattr(temporary_container, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    runner = _RecordingRunner()
    start_failure = control_error("COMMAND_FAILED", "probe", "probe failed", "inspect probe")

    def run(
        args: Sequence[str], *, cwd: Path | None = None, env: Mapping[str, str] | None = None,
        check: bool = True, execution_policy: CommandExecutionPolicy | None = None,
    ) -> CompletedCommand:
        del cwd, env
        command = tuple(args)
        runner.commands.append(command)
        runner.execution_policies.append(execution_policy)
        if command == create:
            assert check
            if failure == "create-budget-exhausted":
                clock[0] = 60.0
            return CompletedCommand(command, 0, ("A" * 64 if failure == "unknown-create" else container_id) + "\n", "")
        if command == start:
            assert check
            if failure == "start-failed":
                raise start_failure
            return CompletedCommand(command, 0, "probe result", "")
        assert not check
        if command == remove:
            return CompletedCommand(command, 1, "", "already absent")
        assert command == remaining
        return CompletedCommand(command, 0, container_id if failure == "cleanup-unconfirmed" else "", "")

    monkeypatch.setattr(runner, "run", run)
    with pytest.raises(DeploymentControlError) as captured:
        temporary_container.run_temporary_container(
            create, runner=runner, execution_policy=CommandExecutionPolicy(hard_timeout_seconds=60),
        )
    if failure == "start-failed":
        assert captured.value is start_failure
    else:
        assert _diagnostic_code(captured) == {
            "unknown-create": "TEMPORARY_CONTAINER_IDENTITY_INVALID",
            "cleanup-unconfirmed": "TEMPORARY_CONTAINER_CLEANUP_FAILED",
            "create-budget-exhausted": "TEMPORARY_CONTAINER_TIMEOUT",
        }[failure]
    if failure == "cleanup-unconfirmed":
        assert isinstance(captured.value, temporary_container.TemporaryContainerCleanupError)
        assert captured.value.container_id == container_id
    expected: list[tuple[str, ...]] = [create]
    if failure != "unknown-create":
        if failure != "create-budget-exhausted":
            expected.append(start)
        expected.extend((remove, remaining))
    assert runner.commands == expected


def test_runtime_application_files_are_derived_from_role_contracts() -> None:
    """backend 启动器与 operations policy 均从中央职责派生，不复制 Dockerfile 路径表。"""

    specs = deployment_image_specs_by_role()
    assert control_build._runtime_application_files(
        specs["backend"],
    ) == ("/app/start.py",)
    policy_relative = PurePosixPath(
        deployment_release_input_specs_by_digest_key()["runtime_policy_digest"].relative_path
    )
    assert control_build._runtime_application_files(
        specs["operations"],
    ) == ((PurePosixPath("/app") / policy_relative).as_posix(),)


def test_runtime_image_build_api_uses_shared_recipe_and_root_first_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """公开叶入口始终真实构建根和成员，并以根 image ID 绑定成员。"""

    git_identity = control_planning.CleanSourceGitIdentity(
        commit="c" * 40,
        commit_time="2026-08-25T00:00:00+00:00",
    )
    monkeypatch.setattr(
        control_build,
        "clean_source_git_identity",
        lambda _root, _runner: git_identity,
    )
    monkeypatch.setattr(
        control_build,
        "_ensure_project_builder_contract",
        lambda **kwargs: {"name": kwargs["name"]},
    )
    observed_build_sources: list[dict[str, str]] = []
    original_recipe_digest = control_planning.build_recipe_digest

    def record_recipe_digest(
        source_root: Path,
        *,
        build_sources: Mapping[str, str],
    ) -> str:
        """记录 env.template 投影后复用生产配方摘要实现。"""

        observed_build_sources.append(dict(build_sources))
        return original_recipe_digest(
            source_root,
            build_sources=build_sources,
        )

    monkeypatch.setattr(control_build, "build_recipe_digest", record_recipe_digest)
    image_ids = {
        "backend": "sha256:" + "a" * 64,
        "operations": "sha256:" + "b" * 64,
    }
    inspected: list[tuple[str, str, Mapping[str, object]]] = []

    def inspect_identity(
        _runner: object,
        *,
        image: str,
        role: str,
        expected_labels: Mapping[str, object],
        allow_absent: bool,
    ) -> str:
        """冻结角色 image ID 并记录成员根标签投影。"""

        assert not allow_absent
        inspected.append((role, image, dict(expected_labels)))
        return image_ids[role]

    monkeypatch.setattr(control_build, "inspect_image_identity", inspect_identity)
    runtime_smokes: list[tuple[str, str]] = []
    smoke_modules = {
        "backend": ("app", "scripts.operations.runtime.backend_maintenance_probe"),
        "operations": ("app", "scripts.operations.runtime.config_preflight"),
    }

    def verify_modules(
        _root: Path, *, image_role: str, image_reference: str, runner: object,
    ) -> tuple[str, ...]:
        """返回本次容器检查的模块样本，回执必须保留同一次结果。"""
        runtime_smokes.append((image_role, image_reference))
        return smoke_modules[image_role]

    monkeypatch.setattr(control_build, "_verify_runtime_module_imports", verify_modules)
    evidence_root = tmp_path / "runtime-images"
    runner = _RecordingRunner()
    monkeypatch.setattr(
        control_build, "_prepare_backend_context", lambda _source, _assets, context: context
    )
    monkeypatch.setattr(
        control_build, "_prepare_base_contexts",
        lambda _source, _assets, spec: {binding.supply_chain_key: "oci-layout:///fixture@sha256:" + "d" * 64
                                      for binding in spec.external_base_images},
    )

    results = control_build.build_and_validate_runtime_images(
        release_root=REPOSITORY_ROOT,
        evidence_root=evidence_root,
        builder_name="lyraflock-ci-runtime-images",
        runner=runner,
    )

    expected_source_names = DEPLOYMENT_BUILD_RECIPE_SPEC.build_source_environment_names(
        DEPLOYMENT_IMAGE_SPECS,
        DEPLOYMENT_INPUT_SPECS,
    )
    contract = control_planning.profile_contract(REPOSITORY_ROOT)
    assert observed_build_sources == [
        {name: contract.template_values[name] for name in expected_source_names}
    ]
    build_commands = [
        command
        for command in runner.commands
        if command[:3] == ("docker", "buildx", "build")
    ]
    assert [
        command[command.index("--target") + 1]
        for command in build_commands
    ] == ["backend-runtime", "operations-runtime"]
    operations_build_args = {
        build_commands[1][index + 1]
        for index, argument in enumerate(build_commands[1][:-1])
        if argument == "--build-arg"
    }
    for command in build_commands:
        assert command[command.index("--network") + 1] == "none"
        assert command[command.index("--build-context") + 1] == (
            f"backend-dependencies={evidence_root / 'backend-dependencies'}"
        )
    operations_spec = deployment_image_specs_by_role()["operations"]
    assert operations_spec.build_family_root_image_id_build_argument is not None
    assert (
        f"{operations_spec.build_family_root_image_id_build_argument}={image_ids['backend']}"
        in operations_build_args
    )
    assert [role for role, _image, _labels in inspected] == ["backend", "operations"]
    root_label = operations_spec.build_family_root_image_id_label
    assert root_label is not None
    assert inspected[1][2][root_label] == image_ids["backend"]
    assert runtime_smokes == list(image_ids.items())
    assert tuple(result.role for result in results) == ("backend", "operations")
    assert tuple(result.image_id for result in results) == tuple(image_ids.values())
    assert tuple(result.verified_modules for result in results) == tuple(smoke_modules.values())
    assert tuple(result.validation_command for result in results) == (
        ("python", "start.py", "--help"),
        ("python", "-m", "scripts.operations.runtime.config_preflight", "--help"),
    )
    help_commands = [
        command
        for command in runner.commands
        if command[:3] == ("docker", "create", "--rm")
    ]
    assert tuple(command[command.index("--entrypoint") + 1] for command in help_commands) == (
        "python",
        "python",
    )
    assert tuple(command[command.index("python") + 1 :] for command in help_commands) == (
        (image_ids["backend"], "start.py", "--help"),
        (
            image_ids["operations"],
            "-m",
            "scripts.operations.runtime.config_preflight",
            "--help",
        ),
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        # 负向类型测试：直接赋值故意证明冻结镜像结果不能在验收后漂移。
        results[0].role = "drift"  # type: ignore[misc]
    assert evidence_root.is_dir()
    assert not tuple(evidence_root.iterdir())


def test_recipe_binds_dependency_selection_source_without_loading_assets(monkeypatch: pytest.MonkeyPatch) -> None:
    """配方回读只摘要原锁与选择实现；算法改变失效，启动侧不需要资产或 packaging。"""
    def unexpected_selection(_source: Path) -> tuple[AssetGroup, ...]:
        raise AssertionError("配方回读不得加载构建资产或运行依赖规划")

    monkeypatch.setattr(dependency_inputs, "backend_dependency_groups", unexpected_selection)
    before = control_planning.build_recipe_digest(REPOSITORY_ROOT, build_sources={})
    original = control_local_io.read_entire_stable_file

    def changed_selector(path: Path) -> bytes:
        payload = original(path)
        return payload + b"\n# changed selector\n" if path.name == "planning.py" else payload

    monkeypatch.setattr(control_planning, "read_entire_stable_file", changed_selector)
    assert control_planning.build_recipe_digest(REPOSITORY_ROOT, build_sources={}) != before


@pytest.mark.parametrize("prepared", [True, False])
@pytest.mark.parametrize("base_prepared", [True, False])
def test_source_tool_build_requires_explicit_offline_context(
    tmp_path: Path, prepared: bool, base_prepared: bool,
) -> None:
    """网关冷构建必须拿到已核源码工具输入，不能把隐含的旧 BuildKit 缓存当作可分发资产。"""
    spec = deployment_image_specs_by_role()["gateway"]
    supply = control_planning.load_supply_chain_build_inputs(REPOSITORY_ROOT)
    context = tmp_path / "prepared-source" if prepared else None

    def command() -> tuple[str, ...]:
        return control_build._buildx_image_arguments(
            release_root=REPOSITORY_ROOT,
            image_spec=spec,
            build_family_root_spec=spec,
            builder_name="lyraflock-test-builder",
            image_reference="example.invalid/gateway:fixed",
            build_commit="a" * 40,
            build_time="2026-09-09T00:00:00Z",
            recipe_digest="b" * 64,
            build_sources={"GO_MODULE_PROXY_URL": ""},
            container_images=supply.container_images,
            source_tools=supply.source_tools,
            build_family_root_image_id="",
            base_contexts={binding.supply_chain_key: "oci-layout:///fixture@sha256:" + "d" * 64
                           for binding in spec.external_base_images} if base_prepared else {},
            dependency_context=context,
        )

    if not prepared or not base_prepared:
        with pytest.raises(DeploymentControlError) as error:
            command()
        assert _diagnostic_code(error) == "IMAGE_BUILD_INPUT_INCOMPLETE"
        return
    arguments = command()
    assert arguments[arguments.index("--network") + 1] == "none"
    assert arguments[arguments.index("--build-context") + 1] == f"source-dependencies={context}"
    for binding in spec.external_base_images:
        reference = supply.container_images[binding.supply_chain_key]
        assert f"{reference}=oci-layout:///fixture@sha256:" + "d" * 64 in arguments


@pytest.mark.parametrize("fault", (None, "missing", "changed", "extra"))
def test_backend_dependency_context_is_exact_offline_and_content_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str | None
) -> None:
    """真实文件复制只接受原锁 wheel，缺件、损坏和夹带包不能进入 BuildKit。"""
    payload = b"locked wheel bytes"
    item = AssetFile("example-1.0-py3-none-any.whl", hashlib.sha256(payload).hexdigest(), maximum_bytes=len(payload))
    group = AssetGroup("linux/amd64", "backend/runtime", "a" * 64, (item,), ())
    monkeypatch.setattr(dependency_inputs, "backend_dependency_groups", lambda _source: (group,))
    monkeypatch.setattr(asset_planning, "enable_planner_dependencies", lambda *_args: nullcontext())
    assets = tmp_path / "assets"
    original = assets / group.relative_root / item.relative_path
    original.parent.mkdir(parents=True)
    if fault != "missing":
        original.write_bytes(b"wrong" if fault == "changed" else payload)
    context = tmp_path / "build-input"
    if fault == "extra":
        context.mkdir()
        (context / "unlocked.whl").write_bytes(b"extra")
    if fault is not None:
        with pytest.raises(AssetPreparationError):
            dependency_inputs.prepare_backend_dependency_context(tmp_path, assets, context)
        return
    assert dependency_inputs.prepare_backend_dependency_context(tmp_path, assets, context) == context
    assert (context / "wheels" / item.relative_path).read_bytes() == payload
    identity = json.loads((context / "input-manifest.json").read_bytes())
    assert identity[0]["files"][0]["digest"] == item.digest
    assert str(assets) not in json.dumps(identity)
    assert dependency_inputs.prepare_backend_dependency_context(tmp_path, assets, context) == context
    (context / "wheels" / item.relative_path).write_bytes(b"corrupted target")
    with pytest.raises(AssetPreparationError):
        dependency_inputs.prepare_backend_dependency_context(tmp_path, assets, context)


def test_backend_dependency_manifest_describes_the_copied_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """锁选择发生变化时，回执仍须描述本次实际复制的同一组 wheel。"""
    assets = tmp_path / "assets"
    groups: list[AssetGroup] = []
    for marker, payload in (("a", b"wheel revision A"), ("b", b"wheel revision B")):
        item = AssetFile(
            "example-1.0-py3-none-any.whl", hashlib.sha256(payload).hexdigest(), maximum_bytes=len(payload),
        )
        group = AssetGroup("linux/amd64", "backend/runtime", marker * 64, (item,), ())
        groups.append(group)
        original = assets / group.relative_root / item.relative_path
        original.parent.mkdir(parents=True)
        original.write_bytes(payload)
    selections = iter(groups)
    monkeypatch.setattr(dependency_inputs, "backend_dependency_groups", lambda _source: (next(selections),))
    monkeypatch.setattr(asset_planning, "enable_planner_dependencies", lambda *_args: nullcontext())

    context = dependency_inputs.prepare_backend_dependency_context(tmp_path, assets, tmp_path / "build-input")

    identity = json.loads((context / "input-manifest.json").read_bytes())
    for item in identity[0]["files"]:
        payload = (context / "wheels" / item["path"]).read_bytes()
        assert item["digest"] == hashlib.sha256(payload).hexdigest()
        assert item["size"] == len(payload)
    assert identity[0]["input_id"] == groups[0].input_id


@pytest.mark.parametrize("invalid_kind", ("relative", "inside", "empty", "nonempty"))
def test_runtime_image_evidence_root_fails_closed(
    tmp_path: Path,
    invalid_kind: str,
) -> None:
    """调用方不能以相对、仓库内或带既有内容的目录污染镜像验收。"""

    if invalid_kind == "relative":
        evidence_root = Path("relative-evidence")
        expected_code = "RUNTIME_IMAGE_EVIDENCE_ROOT_INVALID"
    elif invalid_kind == "inside":
        evidence_root = REPOSITORY_ROOT / ".runtime-image-evidence"
        expected_code = "RUNTIME_IMAGE_EVIDENCE_ROOT_INSIDE_REPOSITORY"
    elif invalid_kind == "empty":
        evidence_root = tmp_path / "existing-empty"
        evidence_root.mkdir()
        expected_code = "RUNTIME_IMAGE_EVIDENCE_ROOT_INVALID"
    else:
        evidence_root = tmp_path / "existing"
        evidence_root.mkdir()
        (evidence_root / "foreign.txt").write_text("preserve\n", encoding="utf-8")
        expected_code = "RUNTIME_IMAGE_EVIDENCE_ROOT_INVALID"

    with pytest.raises(DeploymentControlError) as captured:
        control_build._prepare_runtime_image_evidence_root(
            release_root=REPOSITORY_ROOT,
            evidence_root=evidence_root,
        )

    assert _diagnostic_code(captured) == expected_code
    if invalid_kind == "nonempty":
        assert (evidence_root / "foreign.txt").read_text(encoding="utf-8") == "preserve\n"
    elif invalid_kind == "empty":
        assert evidence_root.is_dir()
        assert not tuple(evidence_root.iterdir())


def test_runtime_image_evidence_root_rejects_directory_link(
    tmp_path: Path,
    symlink_path: Callable[[Path, Path], None],
) -> None:
    """EvidenceRoot 最终项即使指向空目录也不能借链接复用。"""

    target = tmp_path / "target"
    target.mkdir()
    evidence_root = tmp_path / "linked-evidence"
    symlink_path(evidence_root, target)

    with pytest.raises(DeploymentControlError) as captured:
        control_build._prepare_runtime_image_evidence_root(
            release_root=REPOSITORY_ROOT,
            evidence_root=evidence_root,
        )

    assert _diagnostic_code(captured) == "RUNTIME_IMAGE_EVIDENCE_ROOT_INVALID"


def test_runtime_image_evidence_root_rejects_linked_parent(
    tmp_path: Path,
    symlink_path: Callable[[Path, Path], None],
) -> None:
    """最终项尚不存在也不能通过链接父目录绕开真实仓库外身份。"""

    target = tmp_path / "target-parent"
    target.mkdir()
    linked_parent = tmp_path / "linked-parent"
    symlink_path(linked_parent, target)
    evidence_root = linked_parent / "runtime-images"

    with pytest.raises(DeploymentControlError) as captured:
        control_build._prepare_runtime_image_evidence_root(
            release_root=REPOSITORY_ROOT,
            evidence_root=evidence_root,
        )

    assert _diagnostic_code(captured) == "RUNTIME_IMAGE_EVIDENCE_ROOT_INVALID"
    assert not (target / "runtime-images").exists()


def test_image_identity_projection_and_inspection_are_closed() -> None:
    """镜像身份覆盖中央角色、构建族根绑定、缺失与漂移语义。"""

    source = {"commit": "a" * 40}
    build = {
        "build_time": "2026-07-28T00:00:00+00:00",
        "recipe_digest": "b" * 64,
    }
    plan = {"source": source, "build": build}
    by_role = {spec.role: spec for spec in DEPLOYMENT_IMAGE_SPECS}
    root_role = next(spec.role for spec in DEPLOYMENT_IMAGE_SPECS if spec.build_family_root_role is None)
    member_role = next(spec.role for spec in DEPLOYMENT_IMAGE_SPECS if spec.build_family_root_role is not None)

    root_labels = control_build._expected_image_labels(plan, root_role)
    build_family_root_image_id = "sha256:" + "b" * 64
    member_labels = control_build._expected_image_labels(
        plan,
        member_role,
        build_family_root_image_id=build_family_root_image_id,
    )
    member_spec = by_role[member_role]
    assert member_spec.build_family_root_image_id_label is not None
    assert member_labels[member_spec.build_family_root_image_id_label] == build_family_root_image_id

    image = "registry.invalid/image:tag"
    inspected_image_id = "sha256:" + "c" * 64
    command = ("docker", "image", "inspect", image)
    valid_document = json.dumps(
        [
            {
                "Id": inspected_image_id,
                "Config": {"Labels": root_labels},
            }
        ]
    )
    valid_runner = _StaticRunner({command: CompletedCommand(command, 0, valid_document, "")})
    assert (
        control_build.inspect_image_identity(
            valid_runner,
            image=image,
            role=root_role,
            expected_labels=root_labels,
            allow_absent=False,
        )
        == inspected_image_id
    )

    for result, allow_absent, expected in (
        (CompletedCommand(command, 1, "", ""), True, ""),
        (
            CompletedCommand(
                command,
                0,
                json.dumps([{"Id": inspected_image_id, "Config": {"Labels": {}}}]),
                "",
            ),
            True,
            "",
        ),
    ):
        assert (
            control_build.inspect_image_identity(
                _StaticRunner({command: result}),
                image=image,
                role=root_role,
                expected_labels=root_labels,
                allow_absent=allow_absent,
            )
            == expected
        )

    for result, code in (
        (CompletedCommand(command, 1, "", ""), "IMAGE_IDENTITY_MISSING"),
        (CompletedCommand(command, 0, "[]", ""), "IMAGE_IDENTITY_INVALID"),
        (
            CompletedCommand(
                command,
                0,
                json.dumps(
                    [
                        {
                            "Id": inspected_image_id,
                            "Config": {"Labels": root_labels},
                        },
                        {
                            "Id": "sha256:" + "d" * 64,
                            "Config": {"Labels": root_labels},
                        },
                    ]
                ),
                "",
            ),
            "IMAGE_IDENTITY_INVALID",
        ),
        (
            CompletedCommand(
                command,
                0,
                json.dumps([{"Id": inspected_image_id, "Config": {"Labels": {}}}]),
                "",
            ),
            "IMAGE_IDENTITY_DRIFT",
        ),
    ):
        with pytest.raises(DeploymentControlError) as captured:
            control_build.inspect_image_identity(
                _StaticRunner({command: result}),
                image=image,
                role=root_role,
                expected_labels=root_labels,
                allow_absent=False,
            )
        assert _diagnostic_code(captured) == code

    with pytest.raises(DeploymentControlError) as captured:
        control_build._expected_image_labels({}, root_role)
    assert _diagnostic_code(captured) == "PLAN_IMAGE_IDENTITY_INVALID"
    with pytest.raises(DeploymentControlError) as captured:
        control_build._expected_image_labels(plan, "unregistered")
    assert _diagnostic_code(captured) == "IMAGE_ROLE_UNKNOWN"


def test_build_family_root_identity_pairing_fails_closed() -> None:
    """root 只接受空输入，member 只接受规范 Docker ID，不能形成空绑定自洽。"""

    image_specs = deployment_image_specs_by_role()
    member_spec = next(spec for spec in image_specs.values() if spec.build_family_root_role is not None)
    assert member_spec.build_family_root_role is not None
    root_spec = image_specs[member_spec.build_family_root_role]
    canonical_image_id = "sha256:" + "e" * 64

    assert control_build._validated_build_family_root_image_id(root_spec, None) == ""
    assert control_build._validated_build_family_root_image_id(member_spec, canonical_image_id) == canonical_image_id
    for spec, image_id in (
        (root_spec, canonical_image_id),
        (member_spec, None),
        (member_spec, "sha256:short"),
    ):
        with pytest.raises(DeploymentControlError) as captured:
            control_build._validated_build_family_root_image_id(spec, image_id)
        assert _diagnostic_code(captured) == "IMAGE_BUILD_FAMILY_IDENTITY_INVALID"


def test_registered_image_verification_does_not_depend_on_catalog_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """成员标签从完整 run journal 绑定构建族根 ID，不依赖镜像目录遍历顺序。"""

    image_specs = deployment_image_specs_by_role()
    image_tag = "candidate-order-independent"
    expected_images = {role: f"{spec.repository}:{image_tag}" for role, spec in image_specs.items()}
    plan = {
        "source": {"commit": "a" * 40},
        "build": {
            "build_time": "2026-07-28T00:00:00+00:00",
            "recipe_digest": "b" * 64,
            "image_tag": image_tag,
            "images": expected_images,
        },
    }
    image_ids = {role: f"sha256:{index:064x}" for index, role in enumerate(image_specs, start=1)}
    observed_labels: dict[str, Mapping[str, object]] = {}

    def inspect_identity(
        _runner: object,
        *,
        image: str,
        role: str,
        expected_labels: Mapping[str, object],
        allow_absent: bool,
    ) -> str:
        """记录每个反序角色收到的标签并返回 journal 登记 ID。"""

        assert image == expected_images[role]
        assert allow_absent is False
        observed_labels[role] = expected_labels
        return image_ids[role]

    reversed_specs = dict(reversed(tuple(image_specs.items())))
    monkeypatch.setattr(control_build, "deployment_image_specs_by_role", lambda: reversed_specs)
    monkeypatch.setattr(control_build, "inspect_image_identity", inspect_identity)

    verified = control_build._verify_registered_images(
        plan,
        {"image_ids": image_ids},
        _StaticRunner({}),
    )

    assert dict(verified) == image_ids
    member_spec = next(spec for spec in image_specs.values() if spec.build_family_root_role is not None)
    assert member_spec.build_family_root_role is not None
    assert member_spec.build_family_root_image_id_label is not None
    assert (
        observed_labels[member_spec.role][member_spec.build_family_root_image_id_label]
        == image_ids[member_spec.build_family_root_role]
    )


def test_source_tool_build_uses_only_its_compiler_image(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """源码资产须绑定实际编译镜像，不能把同一角色的运行镜像当作编译平台证明。"""
    context = dataclasses.replace(
        _build_context(tmp_path),
        release_layout=DeploymentReleaseLayout(REPOSITORY_ROOT),
    )
    spec = next(spec for spec in DEPLOYMENT_IMAGE_SPECS if spec.source_tools)
    runner = _StaticRunner({}, fallback=CompletedCommand((), 0, "", ""))
    dependency_root = tmp_path / "prepared-source"

    def prepare_source(
        source_root: Path,
        asset_root: Path,
        source_tools: Sequence[str],
        *,
        builder_images: Sequence[str],
    ) -> Path:
        """回读真实构建调用的编译器关系，返回既有只读资产目录。"""
        assert source_root == REPOSITORY_ROOT
        assert asset_root.is_absolute()
        assert tuple(source_tools) == ("caddy",)
        assert tuple(builder_images) == ("gateway_builder",)
        return dependency_root

    monkeypatch.setattr(control_build, "source_dependency_context", prepare_source)
    monkeypatch.setattr(
        control_build,
        "_prepare_base_contexts",
        lambda _source, _assets, spec: {
            binding.supply_chain_key: "oci-layout:///fixture@sha256:" + "d" * 64
            for binding in spec.external_base_images
        },
    )
    monkeypatch.setattr(control_build, "_verified_image_id", lambda *_args, **_kwargs: "")
    control_build._build_image(
        context,
        runner,
        spec.role,
        ensured_project_builder=context.plan["build"]["builder"],
    )
    command = runner.commands[-1]
    assert command[command.index("--build-context") + 1] == f"source-dependencies={dependency_root}"
    assert command[command.index("--network") + 1] == "none"


def test_build_family_member_reuses_root_inputs_and_binds_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同 Dockerfile 成员复用构建族根输入，并单独绑定已验证 root image ID。"""

    context = dataclasses.replace(
        _build_context(tmp_path),
        release_layout=DeploymentReleaseLayout(REPOSITORY_ROOT),
    )
    member = next(spec for spec in DEPLOYMENT_IMAGE_SPECS if spec.build_family_root_role is not None)
    assert member.build_family_root_image_id_build_argument is not None
    root_role = member.build_family_root_role
    assert root_role is not None
    root_spec = deployment_image_specs_by_role()[root_role]
    root_image_id = "sha256:" + "f" * 64
    runner = _StaticRunner({}, fallback=CompletedCommand((), 0, "", ""))
    monkeypatch.setattr(control_build, "_verified_image_id", lambda *_args, **_kwargs: "")
    monkeypatch.setattr(control_build, "_prepare_backend_context", lambda _source, _assets, context: context)
    monkeypatch.setattr(
        control_build,
        "_prepare_base_contexts",
        lambda _source, _assets, spec: {
            binding.supply_chain_key: "oci-layout:///fixture@sha256:" + "d" * 64
            for binding in spec.external_base_images
        },
    )
    monkeypatch.setattr(
        control_build,
        "_ensure_project_builder",
        lambda build_context, _runner: build_context.plan["build"]["builder"],
    )

    control_build._build_image(
        context,
        runner,
        member.role,
        build_family_root_image_id=root_image_id,
    )

    build_command = runner.commands[-1]
    build_arguments = {
        build_command[index + 1] for index, value in enumerate(build_command[:-1]) if value == "--build-arg"
    }
    assert f"{member.build_family_root_image_id_build_argument}={root_image_id}" in build_arguments
    assert all(
        any(argument.startswith(f"{binding.build_argument}=") for argument in build_arguments)
        for binding in root_spec.external_base_images
    )
    assert all(
        f"{name}={context.candidate_environment[name]}" in build_arguments
        for name in root_spec.build_source_environment_names
    )
    assert "APP_BACKEND_IMAGE=" not in build_arguments
    assert build_command[build_command.index("--target") + 1] == member.build_target
    assert Path(build_command[build_command.index("--file") + 1]) == REPOSITORY_ROOT / root_spec.dockerfile
    assert build_command[:5] == (
        "docker",
        "buildx",
        "build",
        "--builder",
        context.plan["build"]["builder"]["name"],
    )
    assert "--load" in build_command
    assert "--progress=plain" in build_command
    assert build_command[build_command.index("--network") + 1] == "none"
    assert build_command[build_command.index("--build-context") + 1] == (
        f"backend-dependencies={context.candidate_root / 'backend-dependencies'}"
    )
    assert not any(argument == "--allow" or argument.startswith("--allow=") for argument in build_command)
    assert runner.execution_policies[-1] == control_contracts.CommandExecutionPolicy(
        hard_timeout_seconds=3600,
        inactivity_timeout_seconds=600,
        heartbeat_interval_seconds=60,
        progress_label=f"build-{member.role}",
    )

    class _FailingBuildRunner:
        """只为镜像构建返回稳定控制面失败的命令替身。"""

        @property
        def control_environment(self) -> Mapping[str, str]:
            """返回镜像构建替身的固定宿主环境。

            返回:
                Mapping[str, str]: 测试共享的最小控制环境。
            """

            return TEST_CONTROL_ENVIRONMENT

        def run(
            self,
            args: Sequence[str],
            *,
            cwd: Path | None = None,
            env: Mapping[str, str] | None = None,
            check: bool = True,
            execution_policy: control_contracts.CommandExecutionPolicy | None = None,
        ) -> CompletedCommand:
            """拒绝唯一构建调用，不泄露命令输出。"""

            _ = args, cwd, env, check, execution_policy
            raise DeploymentControlError(
                control_contracts.Diagnostic(
                    "EXTERNAL_COMMAND_FAILED",
                    "docker",
                    "合成构建失败",
                    "修复合成输入",
                ),
                human_locations=("/usr/local/bin/docker",),
            )

    with pytest.raises(DeploymentControlError) as captured:
        control_build._build_image(
            context,
            _FailingBuildRunner(),
            member.role,
            build_family_root_image_id=root_image_id,
        )
    assert _diagnostic_code(captured) == "IMAGE_BUILD_FAILED"
    assert captured.value.diagnostics[0].key == member.role
    assert captured.value.human_locations == ("/usr/local/bin/docker",)


def test_reusable_local_image_ensures_builder_before_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """本地精确 tag 复用前必须先闭合 builder transport，且不执行 build。"""

    context = _build_context(tmp_path)
    runner = _StaticRunner({}, fallback=CompletedCommand((), 0, "", ""))
    events: list[str] = []
    image_id = "sha256:" + "a" * 64

    def ensure_builder(
        build_context: control_contracts.DeploymentPlanContext,
        _runner: object,
    ) -> Mapping[str, object]:
        """记录直接镜像入口对 builder transport 的闭合。"""

        assert build_context is context
        events.append("ensure-builder")
        builder = build_context.plan["build"]["builder"]
        assert isinstance(builder, Mapping)
        return builder

    def verify_local_tag(
        _context: control_contracts.DeploymentPlanContext,
        _runner: object,
        role: str,
        **kwargs: object,
    ) -> str:
        """证明本地 tag 裁决发生在共享 builder 闭合之后。"""

        assert events == ["ensure-builder"]
        assert role == "backend"
        assert kwargs["allow_absent"] is True
        events.append("local-tag")
        return image_id

    monkeypatch.setattr(control_build, "_ensure_project_builder", ensure_builder)
    monkeypatch.setattr(control_build, "_verified_image_id", verify_local_tag)
    monkeypatch.setattr(
        control_build,
        "_verify_runtime_module_imports",
        lambda *_args, **_kwargs: events.append("smoke"),
    )

    control_build._build_image(context, runner, "backend")

    assert events == ["ensure-builder", "local-tag"]
    assert runner.commands == []


def test_source_tool_build_arguments_follow_image_and_supply_chain_bindings(tmp_path: Path) -> None:
    """原锁与真实 argv 生成器证明版本及断网参数，无需创建候选全源码快照。"""

    image_spec = next(spec for spec in DEPLOYMENT_IMAGE_SPECS if spec.source_tools)
    inputs = control_planning.load_supply_chain_build_inputs(REPOSITORY_ROOT)
    # 这些标签仅为参数结构夹具；工具版本、基础镜像和 argv 都消费原正式实现。
    build_command = control_build._buildx_image_arguments(
        release_root=REPOSITORY_ROOT,
        image_spec=image_spec,
        build_family_root_spec=image_spec,
        builder_name="test-source-arguments",
        image_reference="test-gateway:fixture",
        build_commit="a" * 40,
        build_time="2026-09-08T00:00:00+00:00",
        recipe_digest="b" * 64,
        build_sources={name: "" for name in image_spec.build_source_environment_names},
        container_images=inputs.container_images,
        source_tools=inputs.source_tools,
        build_family_root_image_id="",
        base_contexts={
            binding.supply_chain_key: "oci-layout:///fixture@sha256:" + "d" * 64
            for binding in image_spec.external_base_images
        },
        dependency_context=tmp_path,
    )
    assert image_spec.role == "gateway"
    assert build_command.count("--network") == 1
    assert build_command[build_command.index("--network") + 1] == "none"
    assert build_command.count("--build-context") == 1 + len(image_spec.external_base_images)
    assert build_command[build_command.index("--build-context") + 1] == (
        f"{DEPLOYMENT_SOURCE_DEPENDENCY_CONTEXT}={tmp_path}"
    )
    build_arguments = {
        build_command[index + 1] for index, value in enumerate(build_command[:-1]) if value == "--build-arg"
    }
    supply_chain_path = REPOSITORY_ROOT / next(
        spec.relative_path for spec in DEPLOYMENT_RELEASE_INPUT_SPECS if spec.digest_key == "supply_chain_digest"
    )
    source_tools = json.loads(supply_chain_path.read_text(encoding="utf-8"))["source_tools"]
    assert isinstance(source_tools, dict)
    assert {
        f"{binding.build_argument}={source_tools[binding.supply_chain_key]}" for binding in image_spec.source_tools
    } <= build_arguments


def _runtime_image_probe_runner(
    role: str,
    image_id: str,
    probe_output: str,
) -> _StaticRunner:
    """提供中央镜像身份及临时容器创建、执行、清理的独立结果。"""

    image_spec = deployment_image_specs_by_role()[role]
    config: dict[str, object] = {
        "User": image_spec.runtime_user,
        "WorkingDir": image_spec.runtime_working_directory,
    }
    if image_spec.container_runtime is not None:
        config.update(
            {
                "Entrypoint": list(image_spec.container_runtime.entrypoint),
                "Cmd": list(image_spec.container_runtime.command),
            }
        )
    inspect = ("docker", "image", "inspect", image_id)
    container_id = "f" * 64
    start = ("docker", "start", "--attach", container_id)
    remove = ("docker", "container", "rm", "--force", container_id)
    remaining = ("docker", "container", "ls", "--all", "--quiet", "--no-trunc", "--filter", f"id={container_id}")
    return _StaticRunner(
        {
            inspect: CompletedCommand(inspect, 0, json.dumps([{"Id": image_id, "Config": config}]), ""),
            start: CompletedCommand(start, 0, probe_output, ""),
            remove: CompletedCommand(remove, 0, "", ""),
            remaining: CompletedCommand(remaining, 0, "", ""),
        },
        fallback=CompletedCommand((), 0, container_id + "\n", ""),
    )


@pytest.mark.parametrize("role", ("backend", "operations"))
def test_runtime_module_smoke_uses_package_declarations_without_development_sources(tmp_path: Path, role: str) -> None:
    """离线包只需冻结声明与角色合同；真正源码闭包仍交由禁网镜像探针校验。"""

    release = tmp_path / "package"
    paths = {"pyproject.toml"} | {
        spec.runtime_module_contract for spec in deployment_image_specs_by_role().values()
        if spec.runtime_module_contract is not None
    }
    for relative in paths:
        target = release / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((REPOSITORY_ROOT / relative).read_bytes())
    assert not (release / "src").exists() and not (release / "devtools").exists()
    roots = tuple(sorted(p.import_name for p in repository_layout_packages() if p.distribution == "wheel"))
    modules = validated_runtime_module_contract(release, role).entry_modules
    image_id = "sha256:" + "d" * 64
    runner = _runtime_image_probe_runner(role, image_id, json.dumps({
        "module_count": len(roots) + len(modules), "package_root_count": len(roots), "status": "imported",
    }))
    assert control_build._verify_runtime_module_imports(
        release, image_role=role, image_reference=image_id, runner=runner,
    ) == (*roots, *modules)
    command = next(command for command in runner.commands if command[:2] == ("docker", "create"))
    assert "verify_runtime_container_filesystem" in command[-1]
    assert "verify_read_only_runtime_root" in command[-1]


def test_runtime_module_smoke_imports_manifest_projection_in_read_only_container() -> None:
    """v2 正式 wheel 根与 staging 根只在禁网、只读 rootfs 中共同执行。"""

    role = "backend"
    contract = validated_runtime_module_contract(REPOSITORY_ROOT, role)
    staging_modules = contract.entry_modules
    package_roots = tuple(
        sorted(package.import_name for package in repository_layout_packages() if package.distribution == "wheel")
    )
    image_id = "sha256:" + "d" * 64
    expected_output = json.dumps(
        {
            "module_count": len(package_roots) + len(staging_modules),
            "package_root_count": len(package_roots),
            "status": "imported",
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    runner = _runtime_image_probe_runner(role, image_id, expected_output)

    verified = control_build._verify_runtime_module_imports(
        REPOSITORY_ROOT,
        image_role=role,
        image_reference=image_id,
        runner=runner,
    )
    assert verified == (*package_roots, *staging_modules)

    command = next(command for command in runner.commands if command[:2] == ("docker", "create"))
    assert [item for item in runner.commands if item not in runner.results] == [command]
    assert command[:8] == (
        "docker",
        "create",
        "--rm",
        "--network",
        "none",
        "--read-only",
        "--cap-drop",
        "ALL",
    )
    assert "no-new-privileges:true" in command
    assert "--user" not in command
    assert "--workdir" not in command
    assert command[command.index("--entrypoint") + 1] == "/app/.venv/bin/python"
    assert command[command.index(image_id) + 1 : command.index(image_id) + 4] == (
        "-I",
        "-B",
        "-c",
    )
    probe = command[-1]
    compile(probe, "<runtime-import-smoke>", "exec")
    assert json.dumps(list(staging_modules), ensure_ascii=True, separators=(",", ":")) in probe
    assert json.dumps(list(package_roots), ensure_ascii=True, separators=(",", ":")) in probe
    assert "verify_runtime_container_filesystem" in probe
    assert "verify_read_only_runtime_root" in probe
    assert "load_default_material_readiness_registry" in probe
    assert 'pathlib.Path("/tmp").glob("*-runtime-source-manifest.json")' in probe
    assert 'status != {"CapEff": "0000000000000000", "NoNewPrivs": "1"}' in probe
    assert 'socket.if_nameindex())) != ("lo",)' in probe
    assert '"required_application_files":["/app/start.py"]' in probe
    assert '"excluded_application_files":["/app/deploy/runtime-policy.json"]' in probe
    assert (
        probe.index("modules = verify_runtime_container_filesystem(")
        < probe.index("sys.path.insert(0, '/app')")
        < probe.index("for module in modules[package_root_count:]:")
    )
    assert runner.execution_policies[runner.commands.index(command)] == control_contracts.CommandExecutionPolicy(
        hard_timeout_seconds=60,
        inactivity_timeout_seconds=60,
        heartbeat_interval_seconds=10,
        progress_label=f"runtime-import-{role}",
    )


def test_operations_runtime_smoke_uses_image_root_identity_and_excludes_backend_entries() -> None:
    """operations 以镜像声明的 root 身份运行，并拒绝 backend 专属 staging 入口。"""

    role = "operations"
    image_id = "sha256:" + "6" * 64
    contract = validated_runtime_module_contract(REPOSITORY_ROOT, role)
    package_roots = tuple(
        sorted(package.import_name for package in repository_layout_packages() if package.distribution == "wheel")
    )
    package_root_count = len(package_roots)
    expected_output = json.dumps(
        {
            "module_count": package_root_count + len(contract.entry_modules),
            "package_root_count": package_root_count,
            "status": "imported",
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    runner = _runtime_image_probe_runner(role, image_id, expected_output)

    verified = control_build._verify_runtime_module_imports(
        REPOSITORY_ROOT,
        image_role=role,
        image_reference=image_id,
        runner=runner,
    )
    assert verified == (*package_roots, *contract.entry_modules)

    command = next(command for command in runner.commands if command[:2] == ("docker", "create"))
    assert [item for item in runner.commands if item not in runner.results] == [command]
    assert "--user" not in command
    assert "--workdir" not in command
    probe = command[-1]
    compile(probe, "<operations-runtime-smoke>", "exec")
    assert '"expected_uid":0' in probe
    backend_entries = validated_runtime_module_contract(
        REPOSITORY_ROOT,
        "backend",
    ).entry_modules
    assert all(module in probe for module in backend_entries)
    assert '"required_application_files":["/app/deploy/runtime-policy.json"]' in probe
    assert '"excluded_application_files":["/app/start.py"]' in probe


@pytest.mark.parametrize("drift_field", ("Id", "User", "WorkingDir", "Entrypoint"))
def test_runtime_module_smoke_rejects_image_config_drift_before_run(
    drift_field: str,
) -> None:
    """runtime smoke 不得用容器覆盖参数掩盖精确 ID/User/WorkingDir 漂移。"""

    role = "backend"
    image_id = "sha256:" + "7" * 64
    image_spec = deployment_image_specs_by_role()[role]
    config = {
        "User": image_spec.runtime_user,
        "WorkingDir": image_spec.runtime_working_directory,
    }
    inspected_id = image_id
    if drift_field == "Id":
        inspected_id = "sha256:" + "8" * 64
    else:
        config[drift_field] = "drift"
    inspect_command = ("docker", "image", "inspect", image_id)
    inspect_result = CompletedCommand(
        inspect_command,
        0,
        json.dumps([{"Id": inspected_id, "Config": config}]),
        "",
    )
    runner = _StaticRunner({inspect_command: inspect_result})

    with pytest.raises(DeploymentControlError) as captured:
        control_build._verify_runtime_module_imports(
            REPOSITORY_ROOT,
            image_role=role,
            image_reference=image_id,
            runner=runner,
        )

    assert _diagnostic_code(captured) == "RUNTIME_MODULE_IMPORT_SMOKE_FAILED"
    assert runner.commands == [inspect_command]


@pytest.mark.parametrize("package_root_delta", (-1, 1), ids=("missing", "extra"))
def test_runtime_module_smoke_rejects_wheel_root_count_drift(
    package_root_delta: int,
) -> None:
    """容器报告的正式根缺失或增加都不能被当成 v2 import 成功。"""

    role = "backend"
    contract = validated_runtime_module_contract(REPOSITORY_ROOT, role)
    package_root_count = sum(package.distribution == "wheel" for package in repository_layout_packages())
    drifted_output = json.dumps(
        {
            "module_count": len(contract.entry_modules) + package_root_count + package_root_delta,
            "package_root_count": package_root_count + package_root_delta,
            "status": "imported",
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    image_id = "sha256:" + "e" * 64
    runner = _runtime_image_probe_runner(role, image_id, drifted_output)

    with pytest.raises(DeploymentControlError) as captured:
        control_build._verify_runtime_module_imports(
            REPOSITORY_ROOT,
            image_role=role,
            image_reference=image_id,
            runner=runner,
        )

    assert _diagnostic_code(captured) == "RUNTIME_MODULE_IMPORT_SMOKE_FAILED"

    command = next(command for command in runner.commands if command[:2] == ("docker", "create"))
    assert [item for item in runner.commands if item not in runner.results] == [command]
