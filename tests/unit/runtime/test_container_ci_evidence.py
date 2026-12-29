"""Docker inspect 收窄、operations 离线边界与真实角色镜像 CI 接线测试。"""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

import scripts.operations.container.ci_evidence as ci_evidence
from agent_contracts.deployment.container import deployment_image_specs_by_role
from agent_contracts.deployment.runtime_layout import RUNTIME_GID, RUNTIME_UID
from agent_contracts.runtime_topology import load_frozen_runtime_topology
from app.settings.config import (
    ConfigComposeManagedValueKind,
    runtime_compose_managed_environment_value_kinds,
)
from deploy.control_plane.build import RuntimeImageBuildResult
from deploy.control_plane.contracts import CompletedCommand, DeploymentControlError, Diagnostic
from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.operations.container.ci_evidence import (
    ContainerImageIdentity,
    ContainerImageInspectionError,
    main,
    parse_container_image_inspection,
    validate_operations_image_inspection,
)

_FROZEN_RUNTIME_TOPOLOGY = load_frozen_runtime_topology()

pytestmark = pytest.mark.contract

_IMAGE_ID = f"sha256:{'a' * 64}"
_OTHER_IMAGE_ID = f"sha256:{'b' * 64}"
_BUILD_COMMIT = "c" * 40
_BUILD_TIME = "2026-07-15T12:00:00+08:00"
_RUNTIME_UID_GID = f"{RUNTIME_UID}:{RUNTIME_GID}"


def _inspection(image_id: str, *, build_time: str = _BUILD_TIME) -> list[dict[str, object]]:
    """构造带 OCI 源码身份的单项 Docker image inspect 结果。

    参数:
        image_id（str）表示写入 ``Id`` 的镜像内容标识。
        build_time（str）表示原样写入 OCI created 的构建时间。

    返回:
        list[dict[str, object]]: 含 Config/Labels 的单项 inspect JSON。
    """

    return [
        {
            "Id": image_id,
            "Config": {
                "Labels": {
                    "org.opencontainers.image.revision": _BUILD_COMMIT,
                    "org.opencontainers.image.created": build_time,
                }
            },
        }
    ]


def _operations_inspection(*, build_time: str = _BUILD_TIME) -> list[dict[str, object]]:
    """构造最小 operations 配置，并将同一构建时间写入标签和环境。

    返回:
        list[dict[str, object]]: 带角色标签、固定环境和存储治理入口的单项 inspect JSON。
    """

    inspection = _inspection(_IMAGE_ID, build_time=build_time)
    config = inspection[0]["Config"]
    assert isinstance(config, dict)
    labels = config["Labels"]
    assert isinstance(labels, dict)
    image_spec = next(spec for spec in deployment_image_specs_by_role().values() if not spec.compose_service)
    runtime_contract = image_spec.container_runtime
    assert runtime_contract is not None
    labels["com.lyraflock.image.role"] = image_spec.role
    environments_by_kind = {kind: name for name, kind in runtime_compose_managed_environment_value_kinds().items()}
    config.update(
        {
            "ExposedPorts": None,
            "Healthcheck": None,
            "Volumes": None,
            "StopSignal": "",
            "User": runtime_contract.user,
            "WorkingDir": runtime_contract.working_directory,
            "Entrypoint": list(runtime_contract.entrypoint),
            "Cmd": list(runtime_contract.command),
            "Env": [
                "LANG=C.UTF-8",
                "GPG_KEY=base-image-toolchain-identity",
                "PYTHON_VERSION=3.12.10",
                *runtime_contract.static_environment,
                f"PATH={runtime_contract.path_environment}",
                f"{environments_by_kind[ConfigComposeManagedValueKind.BUILD_COMMIT]}={_BUILD_COMMIT}",
                f"{environments_by_kind[ConfigComposeManagedValueKind.BUILD_TIME]}={build_time}",
            ],
        }
    )
    return inspection


def test_image_inspection_is_narrowed_to_consumed_identity() -> None:
    """解析器只保留发布预检实际消费的内容 ID、提交与构建时间。"""

    inspection = _inspection(_OTHER_IMAGE_ID)
    config = inspection[0]["Config"]
    assert isinstance(config, dict)
    config["Env"] = ["INTERNAL_MARKER=must-not-export"]
    inspection[0]["GraphDriver"] = {"Data": {"UpperDir": "/host/internal"}}

    identity = parse_container_image_inspection(inspection)

    assert identity == ContainerImageIdentity(
        image_id=_OTHER_IMAGE_ID,
        build_commit=_BUILD_COMMIT,
        build_time=_BUILD_TIME,
    )
    assert "must-not-export" not in repr(identity)
    assert "/host/internal" not in repr(identity)


@pytest.mark.parametrize(
    ("inspection", "error"),
    (
        (None, "必须恰有一项"),
        ([], "必须恰有一项"),
        ([{}, {}], "必须恰有一项"),
        (["invalid"], "inspect 项必须是 object"),
        (_inspection("latest"), "SHA-256 image ID"),
        ([{"Id": _IMAGE_ID}], "Config object"),
        ([{"Id": _IMAGE_ID, "Config": {}}], "Labels object"),
    ),
)
def test_image_inspection_rejects_invalid_boundary_values(
    inspection: object,
    error: str,
) -> None:
    """inspect 根结构、内容 ID 和 OCI 标签容器任一非法时均失败关闭。

    参数:
        inspection（object）表示注入的原始 inspect 根值。
        error（str）表示预期错误消息的稳定片段。
    """

    with pytest.raises(ContainerImageInspectionError, match=error):
        parse_container_image_inspection(inspection)


@pytest.mark.parametrize("drift", ("commit", "time", "offset"))
def test_image_inspection_rejects_invalid_oci_identity(drift: str) -> None:
    """缺失完整 revision、时区或携带非法偏移的镜像不得进入发布预检。

    参数:
        drift（str）表示待破坏的 OCI 身份字段。
    """

    inspection = _inspection(_IMAGE_ID)
    config = inspection[0]["Config"]
    assert isinstance(config, dict)
    labels = config["Labels"]
    assert isinstance(labels, dict)
    if drift == "commit":
        labels["org.opencontainers.image.revision"] = "short"
        error = "完整 OCI revision"
    else:
        labels["org.opencontainers.image.created"] = "2026-07-15T12:00:00" + ("+08:60" if drift == "offset" else "")
        error = "OCI created"

    with pytest.raises(ContainerImageInspectionError, match=error):
        parse_container_image_inspection(inspection)


@pytest.mark.parametrize("build_time", (
    _BUILD_TIME, "2026-07-15T12:00:00.123456Z", "2026-07-15T12:00:00.123456-23:59",
))
def test_operations_image_inspection_requires_offline_metadata_closure(build_time: str) -> None:
    """operations 镜像保留合法偏移和微秒原文，身份与离线配置精确闭合时通过。"""

    validate_operations_image_inspection(
        _operations_inspection(build_time=build_time),
        expected_commit=_BUILD_COMMIT,
        expected_build_time=build_time,
    )


@pytest.mark.parametrize(
    "drift",
    (
        "commit",
        "time",
        "invalid_time",
        "exposed_ports",
        "healthcheck",
        "volumes",
        "stop_signal",
        "user",
        "working_dir",
        "entrypoint",
        "command",
        "environment",
        "duplicate_environment_name",
        "role",
    ),
)
def test_operations_image_inspection_rejects_identity_or_service_metadata_drift(drift: str) -> None:
    """OCI 身份、角色或常驻服务配置任一漂移都必须失败关闭。

    参数:
        drift（str）表示注入 inspect JSON 的单一偏差。
    """

    expected_build_time = "2026-07-15T12:00:00+08:60" if drift == "invalid_time" else _BUILD_TIME
    inspection = deepcopy(_operations_inspection(build_time=expected_build_time))
    config = inspection[0]["Config"]
    assert isinstance(config, dict)
    labels = config["Labels"]
    assert isinstance(labels, dict)
    if drift == "commit":
        labels["org.opencontainers.image.revision"] = "d" * 40
    elif drift == "time":
        labels["org.opencontainers.image.created"] = "2026-07-16T12:00:00+08:00"
    elif drift == "exposed_ports":
        config["ExposedPorts"] = {_FROZEN_RUNTIME_TOPOLOGY.backend.docker_port_key: {}}
    elif drift == "healthcheck":
        config["Healthcheck"] = {"Test": ["CMD", "true"]}
    elif drift == "volumes":
        config["Volumes"] = {"/unexpected": {}}
    elif drift == "stop_signal":
        config["StopSignal"] = "SIGTERM"
    elif drift == "user":
        config["User"] = _RUNTIME_UID_GID
    elif drift == "working_dir":
        config["WorkingDir"] = "/"
    elif drift == "entrypoint":
        config["Entrypoint"] = ["sh"]
    elif drift == "command":
        config["Cmd"] = ["start.py"]
    elif drift == "environment":
        environment = config["Env"]
        assert isinstance(environment, list)
        environment.append(f"LYRAFLOCK_AI_PORT={_FROZEN_RUNTIME_TOPOLOGY.backend.internal_http_port}")
    elif drift == "duplicate_environment_name":
        environment = config["Env"]
        assert isinstance(environment, list)
        environment.append("PATH=/unexpected")
    elif drift == "role":
        labels["com.lyraflock.image.role"] = "backend"

    with pytest.raises(ContainerImageInspectionError,
                       match="预期 operations 镜像构建时间" if drift == "invalid_time" else None):
        validate_operations_image_inspection(
            inspection,
            expected_commit=_BUILD_COMMIT,
            expected_build_time=expected_build_time,
        )


def test_cli_validates_operations_inspection_without_writing_secondary_evidence(tmp_path: Path) -> None:
    """CLI 只读取 inspect JSON 并返回校验结果，不产生清单或摘要文件。

    参数:
        tmp_path（Path）表示 pytest 提供的隔离临时目录。
    """

    inspect_path = tmp_path / "operations-inspect.json"
    inspect_path.write_text(json.dumps(_operations_inspection()), encoding="utf-8")

    assert (
        main(
            (
                "verify-operations-image",
                "--inspect-json",
                str(inspect_path),
                "--expected-commit",
                _BUILD_COMMIT,
                "--expected-build-time",
                _BUILD_TIME,
            )
        )
        == 0
    )
    assert tuple(tmp_path.iterdir()) == (inspect_path,)


@pytest.mark.parametrize(
    "payload",
    (
        '{"Id":"first","Id":"second"}',
        '{"value":NaN}',
        '{"value":Infinity}',
        '{"value":1e999}',
        '{"nested":[{"value":-1e999}]}',
    ),
)
def test_cli_rejects_non_strict_json(payload: str, tmp_path: Path) -> None:
    """重复键与非有限数字不得进入镜像身份校验。

    参数:
        payload（str）表示待写入的非法 JSON 文本。
        tmp_path（Path）表示 pytest 提供的隔离临时目录。
    """

    inspect_path = tmp_path / "operations-inspect.json"
    inspect_path.write_text(payload, encoding="utf-8")

    with pytest.raises(ContainerImageInspectionError):
        ci_evidence._load_json(inspect_path)

    with pytest.raises(SystemExit) as error:
        main(
            (
                "verify-operations-image",
                "--inspect-json",
                str(inspect_path),
                "--expected-commit",
                _BUILD_COMMIT,
                "--expected-build-time",
                _BUILD_TIME,
            )
        )

    assert error.value.code == 2


def _runtime_image_build_results() -> tuple[RuntimeImageBuildResult, ...]:
    """从中央角色目录构造真实构建 API 的完整合成结果。

    返回:
        tuple[RuntimeImageBuildResult, ...]: 角色唯一且共享提交、时间和配方身份的结果序列。
    """

    offline_role = next(
        role
        for role, spec in deployment_image_specs_by_role().items()
        if not spec.compose_service
    )
    results: list[RuntimeImageBuildResult] = []
    for index, (role, spec) in enumerate(
        (
            item
            for item in deployment_image_specs_by_role().items()
            if item[1].runtime_module_contract is not None
        ),
        start=1,
    ):
        image_id = _IMAGE_ID if role == offline_role else f"sha256:{index:064x}"
        results.append(
            RuntimeImageBuildResult(
                role=role,
                image_reference=f"{spec.repository}:candidate",
                image_id=image_id,
                build_commit=_BUILD_COMMIT,
                build_time=_BUILD_TIME,
                recipe_digest="d" * 64,
                runtime_user=spec.runtime_user,
                working_directory=spec.runtime_working_directory,
                validation_command=spec.runtime_validation_command or (),
                verified_modules=(f"{role}.verified",),
            )
        )
    return tuple(results)


def test_runtime_images_cli_delegates_once_through_build_api_and_minimal_runner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """显式 CI 入口从当前策略构造隔离 runner，并只委托公共构建 API 一次。

    参数:
        tmp_path（Path）表示尚不存在的 EvidenceRoot 父目录。
        monkeypatch（pytest.MonkeyPatch）表示隔离真实 Docker 和 runtime policy I/O 的替换边界。
    """

    policy = object()
    expected_control_environment = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "DOCKER_CONTEXT": "default",
    }
    evidence_root = tmp_path / "runtime-images"
    builder_name = "runtime-candidate-1"
    build_calls: list[dict[str, object]] = []

    class InspectRunner:
        """只响应 CLI 在公共构建 API 返回后执行的离线镜像 inspect。"""

        def __init__(self) -> None:
            """初始化精确命令记录。"""

            self.calls: list[tuple[str, ...]] = []

        def run(self, args: tuple[str, ...]) -> CompletedCommand:
            """记录内容 ID 查询并返回严格 JSON inspect 文本。"""

            self.calls.append(args)
            return CompletedCommand(args, 0, json.dumps(_operations_inspection()), "")

    runner = InspectRunner()

    def fake_load_release_runtime_policy(root: Path) -> object:
        """证明策略只从 canonical 仓库根加载。"""

        assert root == REPOSITORY_ROOT
        return policy

    def fake_control_environment(candidate: object) -> dict[str, str]:
        """把同一策略投影为不继承测试进程变量的最小环境。"""

        assert candidate is policy
        return expected_control_environment

    def fake_runner_factory(*, control_environment: object) -> InspectRunner:
        """证明 CLI 把策略投影原样交给受控 runner。"""

        assert control_environment == expected_control_environment
        return runner

    def fake_build(**arguments: object) -> tuple[RuntimeImageBuildResult, ...]:
        """记录唯一构建 API 调用并返回全部中央运行角色。"""

        build_calls.append(arguments)
        return _runtime_image_build_results()

    monkeypatch.setattr(ci_evidence, "load_release_runtime_policy", fake_load_release_runtime_policy)
    monkeypatch.setattr(
        ci_evidence,
        "deployment_host_control_environment",
        fake_control_environment,
    )
    monkeypatch.setattr(ci_evidence, "SubprocessCommandRunner", fake_runner_factory)
    monkeypatch.setattr(ci_evidence, "build_and_validate_runtime_images", fake_build)

    assert main(
        (
            "verify-runtime-images",
            "--evidence-root",
            str(evidence_root),
            "--builder-name",
            builder_name,
        )
    ) == 0

    assert build_calls == [
        {
            "release_root": REPOSITORY_ROOT,
            "evidence_root": evidence_root,
            "builder_name": builder_name,
            "runner": runner,
            "asset_root": None,
        }
    ]
    assert runner.calls == [("docker", "image", "inspect", _IMAGE_ID)]
    assert not evidence_root.exists()


def test_runtime_images_cli_result_roles_follow_the_central_catalog() -> None:
    """公共构建 API 缺少任一中央运行角色时，CLI 必须在 inspect 前失败关闭。"""

    results = _runtime_image_build_results()
    with pytest.raises(ContainerImageInspectionError, match="中央角色目录"):
        ci_evidence._runtime_image_results_by_role(results[:-1])


def test_runtime_images_cli_reports_bounded_external_failure_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """真实构建失败时输出已脱敏的有界摘要，不泄漏命令参数或环境。"""

    class FailingRunner:
        """持有执行边界已经脱敏并限长的最近失败摘要。"""

        last_failure_evidence = SimpleNamespace(
            exit_code=17,
            summary=("backend build failed", "registry unavailable"),
            truncated=True,
            timeout_kind=None,
        )

    runner = FailingRunner()
    monkeypatch.setattr(ci_evidence, "load_release_runtime_policy", lambda _root: object())
    monkeypatch.setattr(ci_evidence, "deployment_host_control_environment", lambda _policy: {})
    monkeypatch.setattr(ci_evidence, "SubprocessCommandRunner", lambda **_kwargs: runner)
    monkeypatch.setattr(
        ci_evidence,
        "build_and_validate_runtime_images",
        lambda **_kwargs: (_ for _ in ()).throw(
            DeploymentControlError(
                Diagnostic("IMAGE_BUILD_FAILED", "backend", "角色镜像构建失败", "修复构建输入")
            )
        ),
    )

    with pytest.raises(SystemExit) as captured:
        main(
            (
                "verify-runtime-images",
                "--evidence-root",
                str(tmp_path / "runtime-images"),
                "--builder-name",
                "runtime-candidate-1",
            )
        )

    assert captured.value.code == 2
    error = capsys.readouterr().err
    assert "外部命令状态码 17，输出证据不完整" in error
    assert "backend build failed" in error
    assert "registry unavailable" in error
