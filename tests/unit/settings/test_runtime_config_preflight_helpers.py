"""运行配置预检的 Secret 投影、文件读取、错误归一和 CLI 边界测试。"""

from __future__ import annotations

import hashlib
import json
from importlib.resources import files
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path
from typing import Never, cast

import pytest

from agent_contracts.deployment.configuration import (
    DEPLOYMENT_SECRET_BINDINGS,
    deployment_input_specs_by_derived_value_kind,
    deployment_input_specs_by_role,
)
from agent_contracts.deployment.instance import DEPLOYMENT_INSTANCE_BINDING_SCHEMA, DeploymentInstanceIdentity
from agent_contracts.deployment.release import DEPLOYMENT_IDENTITY_POLICY
from agent_contracts.runtime_topology import load_frozen_runtime_topology
from app.infrastructure.model_registration import ModelProviderUseCase
from app.settings.loader import RuntimeConfigurationError, RuntimeConfigurationIssue
from model_gateway.providers.contracts import ModelProviderConfigurationReason
from model_gateway.providers.registry import ModelProviderConfigurationError
from scripts.operations.runtime import config_preflight as preflight
from scripts.operations.runtime.compose_contract import (
    EDGE_RUNTIME_POLICY,
    ComposeBuildMetadata,
    ComposeDeploymentContractError,
)
from scripts.operations.runtime.config_preflight import (
    DeploymentPreflightError,
    _format_model_provider_configuration_error,
    _format_runtime_configuration_error,
    _model_provider_preflight_failure,
    _read_bounded_bytes,
    _read_bounded_text,
    _read_optional_credential,
    _require_value,
    _settings_deployment_source_name,
    parse_deployment_env,
)

_FROZEN_RUNTIME_TOPOLOGY = load_frozen_runtime_topology()

@pytest.mark.parametrize("fault", (None, "digest", "subnet", "instance"))
def test_preflight_uses_digest_bound_instance_topology(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str | None,
) -> None:
    """自定义正式子网从冻结绑定读取；摘要漂移、子网不一致和身份错误均拒绝。"""
    from host_filesystem import trusted_posix_path

    topology = json.loads(files("agent_contracts").joinpath("runtime_topology.json").read_text(encoding="utf-8"))
    original = IPv4Network(topology["network"]["subnet"])
    selected = IPv4Network("172.29.44.0/24")
    topology["network"]["subnet"] = str(selected)
    for service in topology["services"].values():
        offset = int(IPv4Address(service["ipv4_address"])) - int(original.network_address)
        service["ipv4_address"] = str(selected.network_address + offset)
    identity = DeploymentInstanceIdentity(tmp_path / "deployment")
    raw = json.dumps({
        "schema": DEPLOYMENT_INSTANCE_BINDING_SCHEMA,
        "deployment_root": identity.root.as_posix(),
        "instance_id": "0" * 16 if fault == "instance" else identity.instance_id,
        "network_cidr": str(original if fault == "subnet" else selected),
        "runtime_topology": topology,
    }).encode()
    path = tmp_path / "instance-binding.json"
    path.write_bytes(raw)
    # POSIX 元数据由宿主路径测试覆盖；这里在 Windows/Linux 上验证同一摘要和拓扑消费边界。
    monkeypatch.setattr(trusted_posix_path, "read_trusted_root_regular_v1", lambda value, **_kwargs: value.read_bytes())
    digest = "0" * 64 if fault == "digest" else hashlib.sha256(raw).hexdigest()
    if fault is not None:
        with pytest.raises(DeploymentPreflightError):
            preflight._bound_instance_inputs(path, digest)
    else:
        actual, instance_id = preflight._bound_instance_inputs(path, digest)
        assert instance_id == identity.instance_id
        assert actual.network_subnet == selected
        assert actual.backend_ipv4_address == selected.network_address + 20
        assert actual.gateway_ipv4_address == selected.network_address + 10


_TEST_BUILD_COMMIT = "a" * 40
_TEST_BUILD_RECIPE_DIGEST = "b" * 64
_BUILD_METADATA = ComposeBuildMetadata(
    build_commit=_TEST_BUILD_COMMIT,
    build_time="2026-01-01T00:00:00Z",
    build_recipe_digest=_TEST_BUILD_RECIPE_DIGEST,
    image_tag=DEPLOYMENT_IDENTITY_POLICY.image_tag(
        _TEST_BUILD_COMMIT,
        _TEST_BUILD_RECIPE_DIGEST,
    ),
)


def _accept_preflight(
    env_file: Path,
    compose_config_file: Path,
    *,
    application_root: Path,
    instance_root: Path,
    build_metadata: object,
    storage_generation_ref: str,
    runtime_topology: object,
    backend_healthcheck_interval_seconds: int | None,
    gateway_exposure_mode: object,
    knowledge_query_binding_file: Path | None,
    knowledge_query_binding_digest: str | None,
) -> object:
    """模拟完整预检成功，供 CLI 输出测试使用。

    参数:
        env_file（Path）表示合成部署 env。
        compose_config_file（Path）表示合成 Compose JSON。
        application_root（Path）表示合成发布源码根。
        instance_root（Path）表示合成稳定实例根。
        build_metadata（object）表示 CLI 构造的构建元数据。
        storage_generation_ref（str）表示冻结代次引用。
        runtime_topology（object）表示 CLI 注入的合成运行拓扑。
        backend_healthcheck_interval_seconds（int | None）表示候选快速探针间隔。
        gateway_exposure_mode（object）表示正式或候选网关暴露合同。
        knowledge_query_binding_file（Path | None）表示显式传入的冻结查询绑定路径。
        knowledge_query_binding_digest（str | None）表示该绑定所属计划的摘要。

    返回:
        object: CLI 不消费的合成成功值。
    """

    _ = (
        env_file,
        compose_config_file,
        application_root,
        instance_root,
        build_metadata,
        storage_generation_ref,
        runtime_topology,
        backend_healthcheck_interval_seconds,
        gateway_exposure_mode,
        knowledge_query_binding_file,
        knowledge_query_binding_digest,
    )
    return object()


def _reject_preflight(
    env_file: Path,
    compose_config_file: Path,
    *,
    application_root: Path,
    instance_root: Path,
    build_metadata: object,
    storage_generation_ref: str,
    runtime_topology: object,
    backend_healthcheck_interval_seconds: int | None,
    gateway_exposure_mode: object,
    knowledge_query_binding_file: Path | None,
    knowledge_query_binding_digest: str | None,
) -> Never:
    """模拟带固定脱敏原因的完整预检失败。

    参数:
        env_file（Path）表示合成部署 env。
        compose_config_file（Path）表示合成 Compose JSON。
        application_root（Path）表示合成发布源码根。
        instance_root（Path）表示合成稳定实例根。
        build_metadata（object）表示 CLI 构造的构建元数据。
        storage_generation_ref（str）表示冻结代次引用。
        runtime_topology（object）表示 CLI 注入的合成运行拓扑。
        backend_healthcheck_interval_seconds（int | None）表示候选快速探针间隔。
        gateway_exposure_mode（object）表示正式或候选网关暴露合同。
        knowledge_query_binding_file（Path | None）表示显式传入的冻结查询绑定路径。
        knowledge_query_binding_digest（str | None）表示该绑定所属计划的摘要。

    异常:
        DeploymentPreflightError: 固定抛出以验证 CLI 失败状态与 stderr。
    """

    _ = (
        env_file,
        compose_config_file,
        application_root,
        instance_root,
        build_metadata,
        storage_generation_ref,
        runtime_topology,
        backend_healthcheck_interval_seconds,
        gateway_exposure_mode,
        knowledge_query_binding_file,
        knowledge_query_binding_digest,
    )
    raise DeploymentPreflightError("合成脱敏配置错误")


def test_required_value_and_secret_projection_enforce_exact_source_topology() -> None:
    """必填值和方向专用 Secret 必须完整，且只能从容器文件入口替换为内存直接值。"""

    assert _require_value({"KEY": "value"}, "KEY") == "value"
    with pytest.raises(DeploymentPreflightError, match="KEY 不能为空"):
        _require_value({}, "KEY")

    bindings = preflight._secret_bindings_by_content_kind("postgres_profile")
    assert len(bindings) == 4
    assert len({binding.host_environment_name for binding in bindings}) == 4
    assert len({binding.target_name for binding in bindings}) == 4
    for binding in bindings:
        assert binding.settings_input_kind == "secret_file_reference"
        assert binding.max_bytes > 0


def test_bounded_secret_readers_cover_empty_encoding_structure_size_and_missing_file(tmp_path: Path) -> None:
    """Secret 读取必须有界、UTF-8、按需非空，并把凭证结构错误归一化。

    参数:
        tmp_path（Path）表示 pytest 独占 Secret 文件目录。
    """

    secret = tmp_path / "secret.txt"
    maximum_bytes = 64
    secret.write_bytes(b"credential-value\r\n")
    assert (
        _read_bounded_text(
            secret,
            "SECRET",
            allow_empty=False,
            maximum_bytes=maximum_bytes,
        )
        == "credential-value"
    )
    credential = _read_optional_credential(
        secret,
        "SECRET",
        maximum_bytes=maximum_bytes,
    )
    assert credential is not None and credential.reveal() == "credential-value"

    secret.write_bytes(b"")
    assert (
        _read_optional_credential(
            secret,
            "SECRET",
            maximum_bytes=maximum_bytes,
        )
        is None
    )
    with pytest.raises(DeploymentPreflightError, match="内容不能为空"):
        _read_bounded_bytes(
            secret,
            "SECRET",
            allow_empty=False,
            maximum_bytes=maximum_bytes,
        )
    with pytest.raises(DeploymentPreflightError, match="内容不能为空"):
        _read_bounded_text(
            secret,
            "SECRET",
            allow_empty=False,
            maximum_bytes=maximum_bytes,
        )

    secret.write_bytes(b"\xff")
    with pytest.raises(DeploymentPreflightError, match="UTF-8"):
        _read_bounded_text(
            secret,
            "SECRET",
            allow_empty=False,
            maximum_bytes=maximum_bytes,
        )
    secret.write_text(" padded", encoding="utf-8")
    with pytest.raises(DeploymentPreflightError, match="内容结构非法"):
        _read_optional_credential(
            secret,
            "SECRET",
            maximum_bytes=maximum_bytes,
        )

    secret.write_bytes(b"12345")
    assert _read_bounded_bytes(secret, "SECRET", allow_empty=False, maximum_bytes=5) == b"12345"
    with pytest.raises(DeploymentPreflightError, match="超过大小上限"):
        _read_bounded_bytes(secret, "SECRET", allow_empty=False, maximum_bytes=4)
    with pytest.raises(DeploymentPreflightError, match="不可读取"):
        _read_bounded_bytes(tmp_path / "missing.txt", "SECRET", allow_empty=False, maximum_bytes=4)

    linked_secret = tmp_path / "linked-secret"
    try:
        linked_secret.hardlink_to(secret)
    except OSError:
        pass
    else:
        with pytest.raises(DeploymentPreflightError, match="单链接普通文件"):
            _read_bounded_bytes(secret, "SECRET", allow_empty=False, maximum_bytes=16)


def test_deployment_env_parser_and_contract_errors_are_normalized(tmp_path: Path) -> None:
    """部署 env 的文件与键闭集错误必须统一转换为 DeploymentPreflightError。

    参数:
        tmp_path（Path）表示 pytest 独占部署文件目录。
    """

    env_file = tmp_path / ".env"
    env_file.write_text("VALID_KEY=value\n", encoding="utf-8")
    assert parse_deployment_env(env_file) == {"VALID_KEY": "value"}
    env_file.write_text("DUPLICATE=one\nDUPLICATE=two\n", encoding="utf-8")
    with pytest.raises(DeploymentPreflightError):
        parse_deployment_env(env_file)
    with pytest.raises(DeploymentPreflightError):
        parse_deployment_env(tmp_path / "missing.env")
    with pytest.raises(DeploymentPreflightError):
        preflight._validate_deployment_environment_contract({})


def test_structured_configuration_errors_map_only_registered_fields() -> None:
    """Settings 和模型错误只能使用登记字段生成脱敏定位。"""

    runtime_error = RuntimeConfigurationError(
        (
            RuntimeConfigurationIssue(field_ref="bind_host", message="字段非法"),
            RuntimeConfigurationIssue(field_ref=None, message="组合非法"),
        )
    )
    formatted_runtime = _format_runtime_configuration_error(runtime_error)
    assert "LYRAFLOCK_AI_BIND_HOST" in formatted_runtime
    assert "运行配置组合关系" in formatted_runtime
    assert _settings_deployment_source_name("bind_host") == "LYRAFLOCK_AI_BIND_HOST"
    with pytest.raises(RuntimeError, match="未知 Settings 字段"):
        _settings_deployment_source_name("unknown_settings_field")

    provider_error = ModelProviderConfigurationError(
        "provider_options",
        ModelProviderConfigurationReason.OPTION_INVALID,
    )
    formatted_provider = _format_model_provider_configuration_error(
        provider_error,
        use_case=ModelProviderUseCase.DAILY_CHAT,
    )
    assert "LYRAFLOCK_AI_MODEL_GATEWAY_PROVIDER_OPTIONS" in formatted_provider
    temperature_error = ModelProviderConfigurationError(
        "temperature",
        ModelProviderConfigurationReason.COMPILER_CONTRACT_INVALID,
    )
    assert "LYRAFLOCK_AI_MODEL_GATEWAY_TEMPERATURE" in _format_model_provider_configuration_error(
        temperature_error,
        use_case=ModelProviderUseCase.DAILY_CHAT,
    )
    # 负向类型测试：构造枚举闭集以外的对象，验证格式化器拒绝未登记路由职责。
    unknown_use_case = cast(ModelProviderUseCase, object())
    assert _format_model_provider_configuration_error(
        provider_error,
        use_case=unknown_use_case,
    ) == ("模型 provider 配置错误结构非法。")
    assert "模型 provider 配置错误结构非法" in str(
        _model_provider_preflight_failure(
            provider_error,
            use_case=unknown_use_case,
            fallback_message="fallback",
        )
    )
    assert (
        str(
            _model_provider_preflight_failure(
                ValueError("private implementation detail"),
                use_case=ModelProviderUseCase.DAILY_CHAT,
                fallback_message="固定 fallback",
            )
        )
        == "固定 fallback"
    )


@pytest.fixture
def preflight_cli_arguments(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> list[str]:
    """提供同次绑定、摘要和镜像身份；宿主文件权限由路径边界用例覆盖。"""
    from host_filesystem import trusted_posix_path

    identity = DeploymentInstanceIdentity(tmp_path / "deployment")
    raw = json.dumps({
        "schema": DEPLOYMENT_INSTANCE_BINDING_SCHEMA,
        "deployment_root": identity.root.as_posix(),
        "instance_id": identity.instance_id,
        "network_cidr": str(_FROZEN_RUNTIME_TOPOLOGY.network_subnet),
        "runtime_topology": json.loads(files("agent_contracts").joinpath("runtime_topology.json").read_text("utf-8")),
    }).encode()
    binding_file = tmp_path / "instance-binding.json"
    binding_file.write_bytes(raw)
    monkeypatch.setattr(trusted_posix_path, "read_trusted_root_regular_v1", lambda value, **_kwargs: value.read_bytes())
    return [
        "--env-file",
        str(tmp_path / ".env"),
        "--application-root",
        str(tmp_path / "application"),
        "--compose-config-json",
        str(tmp_path / "compose.json"),
        "--instance-root",
        str(tmp_path / "instance"),
        "--compose-build-commit",
        _BUILD_METADATA.build_commit,
        "--compose-build-time",
        _BUILD_METADATA.build_time,
        "--compose-build-recipe-digest",
        _BUILD_METADATA.build_recipe_digest,
        "--compose-image-tag",
        DEPLOYMENT_IDENTITY_POLICY.image_tag(
            _TEST_BUILD_COMMIT, _TEST_BUILD_RECIPE_DIGEST, instance_id=identity.instance_id,
        ),
        "--storage-generation-ref",
        "generation-v1",
        "--instance-binding",
        str(binding_file),
        "--instance-binding-sha256",
        hashlib.sha256(raw).hexdigest(),
    ]


@pytest.mark.parametrize("validator", [_accept_preflight, _reject_preflight])
def test_preflight_cli_reports_success_or_sanitized_failure(
    preflight_cli_arguments: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    validator: object,
) -> None:
    """CLI 必须把同一实例完整预检结果转换为稳定退出码和单一输出通道。"""

    monkeypatch.setattr(preflight, "validate_deployment_environment", validator)
    result = preflight.main(preflight_cli_arguments)
    captured = capsys.readouterr()
    if validator is _accept_preflight:
        assert result == 0
        assert captured.out == "运行配置预检通过\n"
        assert captured.err == ""
    else:
        assert result == 2
        assert captured.out == ""
        assert captured.err == "运行配置预检失败: 合成脱敏配置错误\n"


def test_preflight_cli_rejects_unbound_build_identity_before_validation(
    preflight_cli_arguments: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI 必须把未绑定当前实例的镜像 tag 作为脱敏错误处理，不进入完整配置预检。"""

    def unexpected_validation(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("非法构建身份不得进入完整配置预检")

    monkeypatch.setattr(
        preflight,
        "validate_deployment_environment",
        unexpected_validation,
    )
    preflight_cli_arguments[preflight_cli_arguments.index("--compose-image-tag") + 1] = "independent-tag"
    result = preflight.main(preflight_cli_arguments)

    captured = capsys.readouterr()
    assert result == 2
    assert captured.out == ""
    assert captured.err == "运行配置预检失败: 镜像 tag 与冻结提交、配方及实例身份不一致\n"


@pytest.mark.parametrize("subnet_case", ("valid", "outside-pool", "prefix", "ipv6", "invalid"))
def test_preflight_cli_projects_candidate_health_interval_from_topology_policy(
    preflight_cli_arguments: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    subnet_case: str,
) -> None:
    """合法候选子网与探针间隔一起进入预检；非法输入在 CLI 边界返回脱敏失败。"""

    captured: dict[str, object] = {}

    def capture_validation(*_args: object, **kwargs: object) -> object:
        captured.update(kwargs)
        return object()

    candidate_policy = _FROZEN_RUNTIME_TOPOLOGY.candidate_network
    candidate_subnet = next(
        candidate_policy.pool.subnets(
            new_prefix=candidate_policy.subnet_prefix,
        )
    )
    selected_subnet = {
        "valid": str(candidate_subnet),
        "outside-pool": str(_FROZEN_RUNTIME_TOPOLOGY.network_subnet),
        "prefix": str(candidate_subnet.supernet()),
        "ipv6": "2001:db8::/64",
        "invalid": "invalid-subnet",
    }[subnet_case]
    monkeypatch.setattr(
        preflight,
        "validate_deployment_environment",
        capture_validation,
    )
    result = preflight.main([*preflight_cli_arguments, "--candidate-subnet", selected_subnet])

    output = capsys.readouterr()
    if subnet_case == "valid":
        assert result == 0
        assert captured["backend_healthcheck_interval_seconds"] == candidate_policy.healthcheck_interval_seconds
        assert captured["runtime_topology"] == _FROZEN_RUNTIME_TOPOLOGY.for_candidate(candidate_subnet)
        assert output.out == "运行配置预检通过\n"
        assert output.err == ""
    else:
        assert result == 2
        assert captured == {}
        assert output.out == ""
        assert output.err == "运行配置预检失败: candidate 子网必须是登记地址池内的规范 IPv4 网络\n"


def test_secret_bindings_partition_by_purpose() -> None:
    """数据库连接、备份密钥和模型凭证分别读取，禁止重复消费。"""
    groups = (
        preflight._secret_bindings_by_content_kind("postgres_profile"),
        preflight._secret_bindings_by_content_kind("backup_key"),
        preflight._secret_bindings_by_content_kind("provider_credential"),
    )
    bindings = tuple(binding for group in groups for binding in group)
    assert all(groups)
    assert len(set(binding.target_name for binding in bindings)) == len(DEPLOYMENT_SECRET_BINDINGS)
    assert len(bindings) == len(DEPLOYMENT_SECRET_BINDINGS)


def test_full_preflight_normalizes_relative_root_compose_and_secret_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """完整预检必须在早期边界归一化相对根、Compose 路径和 Secret 私密文件错误。

    参数:
        tmp_path（Path）表示绝对应用根、实例根和合成宿主文件路径的隔离目录。
        monkeypatch（pytest.MonkeyPatch）表示注入解析完成后的部署边界失败。
    """

    with pytest.raises(DeploymentPreflightError, match="应用根必须是绝对路径"):
        preflight.validate_deployment_environment(
            Path("relative.env"),
            Path("compose.json"),
            application_root=Path("relative-application"),
            instance_root=tmp_path.resolve(),
            build_metadata=_BUILD_METADATA,
        )

    role_specs = deployment_input_specs_by_role()
    derived_specs = deployment_input_specs_by_derived_value_kind()
    values = {
        EDGE_RUNTIME_POLICY.acl.source_cidr_environment: "127.0.0.1/32",
        role_specs["instance_root"].name: str(tmp_path.resolve()),
        derived_specs["application_state"].name: str((tmp_path / "storage").resolve()),
    }
    monkeypatch.setattr(preflight, "parse_deployment_env", lambda _path: values)
    monkeypatch.setattr(preflight, "_validate_deployment_environment_contract", lambda _values: None)
    monkeypatch.setattr(
        preflight,
        "resolve_compose_host_files",
        lambda _env, _values: (_ for _ in ()).throw(ComposeDeploymentContractError("合成 Compose 路径错误")),
    )
    with pytest.raises(DeploymentPreflightError, match="合成 Compose 路径错误"):
        preflight.validate_deployment_environment(
            (tmp_path / ".env").resolve(),
            (tmp_path / "compose.json").resolve(),
            application_root=tmp_path.resolve(),
            instance_root=tmp_path.resolve(),
            build_metadata=_BUILD_METADATA,
        )

    host_files = {
        binding.host_environment_name: (tmp_path / f"{binding.host_environment_name}.secret").resolve()
        for binding in DEPLOYMENT_SECRET_BINDINGS
    }
    monkeypatch.setattr(preflight, "resolve_compose_host_files", lambda _env, _values: host_files)
    monkeypatch.setattr(
        preflight,
        "_read_bounded_bytes",
        lambda _path, _key, *, allow_empty, maximum_bytes: (_ for _ in ()).throw(
            DeploymentPreflightError("私密文件内部路径不得回显")
        ),
    )
    with pytest.raises(DeploymentPreflightError, match="私密文件"):
        preflight.validate_deployment_environment(
            (tmp_path / ".env").resolve(),
            (tmp_path / "compose.json").resolve(),
            application_root=tmp_path.resolve(),
            instance_root=tmp_path.resolve(),
            build_metadata=_BUILD_METADATA,
        )
