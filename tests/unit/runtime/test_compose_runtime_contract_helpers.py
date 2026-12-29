"""Compose 部署合同的路径、JSON、URL、标量和宿主文件边界测试。"""

from __future__ import annotations

import json
from dataclasses import replace
from ipaddress import IPv4Address
from pathlib import Path

import pytest

from agent_contracts.deployment.configuration import (
    DEPLOYMENT_TLS_BINDINGS,
    deployment_input_specs_by_derived_value_kind,
    deployment_input_specs_by_role,
)
from agent_contracts.deployment.container import deployment_image_specs_by_role
from agent_contracts.deployment.release import DEPLOYMENT_IDENTITY_POLICY
from agent_contracts.deployment.runtime_layout import CONTROL_UID, LOCAL_STATE_PATH, RUNTIME_GID, RUNTIME_UID
from agent_contracts.runtime_topology import load_frozen_runtime_topology
from scripts.operations.runtime import compose_contract
from scripts.operations.runtime.compose_contract import (
    ComposeBuildMetadata,
    ComposeDeploymentContractError,
    _absolute_deployment_path,
    _compose_project_name,
    _public_bindings,
    _require_exact_keys,
    _required_mapping,
    _required_string_mapping,
    _validate_common_hardening,
    host_secret_file_requirements,
    load_rendered_compose_config,
    resolve_compose_host_files,
    resolve_edge_tls_host_files,
    validate_build_repository_sources,
    validated_compose_runtime_environment,
)

_FROZEN_RUNTIME_TOPOLOGY = load_frozen_runtime_topology()

_URL_SCHEME_SEPARATOR = ":" + "//"
_TEST_COMMIT = "a" * 40
_TEST_RECIPE_DIGEST = "b" * 64
_TEST_BUILD_TIME = "2026-01-01T00:00:00Z"
_TEST_IMAGE_TAG = DEPLOYMENT_IDENTITY_POLICY.image_tag(
    _TEST_COMMIT,
    _TEST_RECIPE_DIGEST,
)


def _repository_url(scheme: str, authority_and_path: str) -> str:
    """构造不在源码中固化外部端点字面值的仓库 URL 测试样本。

    参数:
        scheme（str）表示待验证的 URL scheme。
        authority_and_path（str）表示测试 host、用户信息或路径组合。

    返回:
        str: 运行时组合的 URL 合同测试值。
    """

    return f"{scheme}{_URL_SCHEME_SEPARATOR}{authority_and_path}"


def _build_metadata(
    *,
    build_commit: str = _TEST_COMMIT,
    build_time: str = _TEST_BUILD_TIME,
    image_tag: str | None = None,
) -> ComposeBuildMetadata:
    """构造具备完整冻结身份的 Compose 合同测试元数据。

    参数:
        build_commit（str）表示待验证的安全提交引用。
        build_time（str）表示待验证的 OCI created 文本。
        image_tag（str | None）表示显式覆盖的镜像 tag；为空时使用与默认提交和配方匹配的 tag。

    返回:
        ComposeBuildMetadata: 使用稳定合成配方摘要和镜像 tag 的完整元数据。
    """

    return ComposeBuildMetadata(
        build_commit=build_commit,
        build_time=build_time,
        build_recipe_digest=_TEST_RECIPE_DIGEST,
        image_tag=_TEST_IMAGE_TAG if image_tag is None else image_tag,
    )


def test_host_secret_permissions_derive_from_runtime_identity() -> None:
    """登记宿主 Secret 的 owner 与父目录组必须来自统一运行身份。"""

    requirements = host_secret_file_requirements()
    assert requirements
    assert {
        (
            requirement.owner_uid,
            requirement.owner_gid,
            requirement.parent_owner_uid,
            requirement.parent_owner_gid,
        )
        for requirement in requirements
    } == {
        (
            str(RUNTIME_UID),
            str(RUNTIME_GID),
            str(CONTROL_UID),
            str(RUNTIME_GID),
        )
    }


def test_compose_service_validation_consumes_synthetic_runtime_projection() -> None:
    """修改镜像运行规格即可同步改变渲染投影、字段闭集与校验结果。"""

    runtime = deployment_image_specs_by_role()[_FROZEN_RUNTIME_TOPOLOGY.backend.role.value].compose_runtime
    assert runtime is not None
    synthetic = replace(
        runtime,
        cpu_limit_millicores=runtime.cpu_limit_millicores + 250,
        memory_limit_bytes=runtime.memory_limit_bytes + 1024 * 1024,
        stop_grace_period_seconds=runtime.stop_grace_period_seconds + 1,
    )
    rendered = {field: object() for field in synthetic.service_specific_fields}
    rendered.update(synthetic.compose_runtime_projection())

    _validate_common_hardening(
        rendered,
        service_name="synthetic",
        runtime=synthetic,
    )
    rendered["cpus"] = runtime.compose_runtime_projection()["cpus"]
    with pytest.raises(ComposeDeploymentContractError, match="cpus"):
        _validate_common_hardening(
            rendered,
            service_name="synthetic",
            runtime=synthetic,
        )


@pytest.mark.parametrize("commit", ["", "bad/tag", " space", "a" * 39, "g" * 40])
def test_build_metadata_rejects_invalid_commit(commit: str) -> None:
    """构建提交必须是完整小写 Git 提交。

    参数:
        commit（str）表示一个非法构建提交引用。
    """

    with pytest.raises(ComposeDeploymentContractError, match="构建身份字段非法"):
        _build_metadata(build_commit=commit)


@pytest.mark.parametrize(
    "build_time",
    ["", "line\nbreak", "2026-01-01", "2026-13-01T00:00:00Z", "test-time"],
)
def test_build_metadata_rejects_invalid_time(build_time: str) -> None:
    """构建时间必须是有效且时区明确的规范时间。

    参数:
        build_time（str）表示一个非法 OCI created 文本。
    """

    with pytest.raises(ComposeDeploymentContractError, match="构建身份字段非法"):
        _build_metadata(build_time=build_time)


@pytest.mark.parametrize(
    "recipe_digest",
    ["local", "", "a" * 63, "g" * 64],
)
def test_build_metadata_requires_frozen_recipe_digest(
    recipe_digest: str,
) -> None:
    """配方摘要必须是 plan 冻结的完整小写 SHA-256。

    参数:
        recipe_digest（str）表示占位、截断或非十六进制摘要。
    """

    with pytest.raises(
        ComposeDeploymentContractError,
        match="构建身份字段非法",
    ):
        ComposeBuildMetadata(
            build_commit=_TEST_COMMIT,
            build_time=_TEST_BUILD_TIME,
            build_recipe_digest=recipe_digest,
            image_tag=_TEST_IMAGE_TAG,
        )


def test_build_metadata_rejects_image_tag_not_derived_from_inputs() -> None:
    """镜像 tag 绑定冻结提交、配方与实例；不能借用其他实例或丢失实例身份。"""

    with pytest.raises(
        ComposeDeploymentContractError,
        match="镜像 tag 与冻结提交、配方及实例身份不一致",
    ):
        _build_metadata(image_tag="independent-tag")
    identity = "a" * 16
    bound = replace(
        _build_metadata(),
        instance_id=identity,
        image_tag=DEPLOYMENT_IDENTITY_POLICY.image_tag(_TEST_COMMIT, _TEST_RECIPE_DIGEST, instance_id=identity),
    )
    for other in (None, "b" * 16):
        with pytest.raises(ComposeDeploymentContractError, match="镜像 tag 与冻结提交、配方及实例身份不一致"):
            replace(bound, instance_id=other)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("GO_MODULE_PROXY_URL", _repository_url("ftp", "packages.example/simple")),
        ("GO_MODULE_PROXY_URL", _repository_url("https", "/simple")),
        ("GO_MODULE_PROXY_URL", _repository_url("https", "packages.example/simple#fragment")),
        ("GO_MODULE_PROXY_URL", _repository_url("https", "modules.example/proxy bad")),
        ("GO_MODULE_PROXY_URL", _repository_url("https", "user@modules.example/proxy")),
        ("GO_MODULE_PROXY_URL", _repository_url("https", "modules.example/proxy?fallback=direct")),
        (
            "GO_MODULE_PROXY_URL",
            f"{_repository_url('https', 'one.example/simple')}  " f"{_repository_url('https', 'two.example/simple')}",
        ),
        (
            "GO_MODULE_PROXY_URL",
            f"{_repository_url('https', 'one.example/simple')}\t" f"{_repository_url('https', 'two.example/simple')}",
        ),
    ],
)
def test_repository_urls_reject_ambiguous_lists_and_unsafe_components(key: str, value: str) -> None:
    """包仓库来源必须是无凭据、无 query/fragment 的明确 HTTP(S) URL 列表。

    参数:
        key（str）表示单值或多值仓库环境键。
        value（str）表示带单一安全缺陷的 URL 文本。
    """

    values = {
        "GO_MODULE_PROXY_URL": "",
        key: value,
    }
    with pytest.raises(ComposeDeploymentContractError):
        validate_build_repository_sources(values)


def test_repository_urls_accept_empty_and_explicit_https_source() -> None:
    """剩余 Go 来源允许空值或唯一规范 URL，Python 构建只消费宿主资产。"""

    validate_build_repository_sources(
        {
            "GO_MODULE_PROXY_URL": _repository_url("https", "modules.example/proxy"),
        }
    )
    validate_build_repository_sources({"GO_MODULE_PROXY_URL": ""})


def test_host_secret_paths_are_anchored_and_cannot_escape_env_directory(tmp_path: Path) -> None:
    """相对 Secret 路径必须锚定 env 目录，缺失、空白和父级逃逸都要拒绝。

    参数:
        tmp_path（Path）表示 pytest 独占部署目录。
    """

    env_file = (tmp_path / "deploy" / ".env").resolve()
    values = {
        requirement.environment_name: f"secrets/{index}.secret"
        for index, requirement in enumerate(host_secret_file_requirements())
    }
    resolved = resolve_compose_host_files(env_file, values)
    assert all(path.is_absolute() and path.is_relative_to(env_file.parent) for path in resolved.values())

    first = host_secret_file_requirements()[0].environment_name
    for invalid in ("", " padded.secret ", "../escape.secret", "bad\npath"):
        corrupted = {**values, first: invalid}
        with pytest.raises(ComposeDeploymentContractError):
            resolve_compose_host_files(env_file, corrupted)
    with pytest.raises(ComposeDeploymentContractError, match="必须是绝对路径"):
        resolve_compose_host_files(Path("deploy/.env"), values)


def test_edge_tls_host_paths_consume_central_binding_names(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Compose TLS 路径解析必须消费中央绑定，不能保留环境键第二真源。

    参数:
        tmp_path（Path）表示 pytest 独占部署目录。
        monkeypatch（pytest.MonkeyPatch）表示注入合成 TLS 绑定。
    """

    bindings = tuple(
        replace(
            binding,
            host_environment_name=(
                "CUSTOM_EDGE_CERTIFICATE_FILE" if binding.role == "certificate" else "CUSTOM_EDGE_PRIVATE_KEY_FILE"
            ),
        )
        for binding in DEPLOYMENT_TLS_BINDINGS
    )
    monkeypatch.setattr(
        compose_contract,
        "DEPLOYMENT_TLS_BINDINGS",
        bindings,
    )
    env_file = (tmp_path / "deploy/.env").resolve()
    values = {binding.host_environment_name: f"tls/{binding.canonical_file_name}" for binding in bindings}

    resolved = resolve_edge_tls_host_files(env_file, values)

    assert set(resolved) == set(values)
    for binding in bindings:
        assert resolved[binding.host_environment_name] == (env_file.parent / f"tls/{binding.canonical_file_name}")


@pytest.mark.parametrize(
    ("content", "expected_message"),
    [
        (b"\xff", "UTF-8 JSON"),
        (b"{not-json", "UTF-8 JSON"),
        (b"[]", "顶层必须是 object"),
        (b'{"services":{},"services":{}}', "UTF-8 JSON"),
        (b'{"value":NaN}', "UTF-8 JSON"),
        (b'{"value":Infinity}', "UTF-8 JSON"),
        (b'{"value":1e999}', "UTF-8 JSON"),
        (b'{"nested":[{"value":-1e999}]}', "UTF-8 JSON"),
    ],
)
def test_rendered_compose_loader_rejects_encoding_shape_and_duplicate_keys(
    tmp_path: Path,
    content: bytes,
    expected_message: str,
) -> None:
    """Compose JSON 必须是有界 UTF-8 object，拒绝重复键和非有限数值。

    参数:
        tmp_path（Path）表示 pytest 独占渲染结果目录。
        content（bytes）表示带单一格式缺陷的文件内容。
        expected_message（str）表示稳定错误摘要片段。
    """

    rendered = tmp_path / "compose.json"
    rendered.write_bytes(content)
    with pytest.raises(ComposeDeploymentContractError, match=expected_message):
        load_rendered_compose_config(rendered)


def test_rendered_compose_loader_rejects_missing_and_oversized_files(tmp_path: Path) -> None:
    """缺失或超过 1 MiB 的 Compose 渲染结果必须在 JSON 解析前拒绝。

    参数:
        tmp_path（Path）表示 pytest 独占渲染结果目录。
    """

    with pytest.raises(ComposeDeploymentContractError, match="不可读取"):
        load_rendered_compose_config(tmp_path / "missing.json")
    oversized = tmp_path / "oversized.json"
    oversized.write_bytes(b"x" * (1024 * 1024 + 1))
    with pytest.raises(ComposeDeploymentContractError, match="大小"):
        load_rendered_compose_config(oversized)

    rendered = tmp_path / "rendered.json"
    rendered.write_text("{}\n", encoding="utf-8")
    hardlink = tmp_path / "rendered-hardlink.json"
    try:
        hardlink.hardlink_to(rendered)
    except OSError:
        pass
    else:
        with pytest.raises(ComposeDeploymentContractError, match="单链接普通文件"):
            load_rendered_compose_config(rendered)


@pytest.mark.parametrize("value", ["", "abc", "01", "０１", "0", "65536"])
def test_public_port_rejects_noncanonical_or_out_of_range_values(value: str) -> None:
    """发布端口必须是 1～65535 的规范 ASCII 十进制文本。

    参数:
        value（str）表示一个非法端口文本。
    """

    environment_name = deployment_input_specs_by_role()["public_bindings"].name
    with pytest.raises(ComposeDeploymentContractError, match=environment_name):
        _public_bindings({environment_name: json.dumps([{"bind_ipv4":"192.0.2.10", "port":value}]),
                          "EDGE_ALLOWED_SOURCE_CIDRS":"198.51.100.20/32"})
    assert _public_bindings({environment_name:'[{"bind_ipv4":"192.0.2.10","port":443}]',
                             "EDGE_ALLOWED_SOURCE_CIDRS":"198.51.100.20/32"}) == (("192.0.2.10", "443"),)


@pytest.mark.parametrize("value", ["", "UPPER", "-leading", "space name", "dotted.name", "a" * 64])
def test_compose_project_name_rejects_values_outside_runtime_identity_contract(value: str) -> None:
    """部署项目名必须复用 Docker 运行证据的唯一安全闭集。

    参数:
        value（str）表示一个缺失、字符或长度不合法的项目名称。
    """

    environment_name = deployment_input_specs_by_derived_value_kind()["compose_project"].name
    with pytest.raises(ComposeDeploymentContractError, match=environment_name):
        _compose_project_name({environment_name: value})


def test_compose_project_name_accepts_independent_candidate_identity() -> None:
    """隔离候选项目名应原样进入渲染、运行和清理身份。"""

    value = "itsa-candidate-0123456789ab"
    environment_name = deployment_input_specs_by_derived_value_kind()["compose_project"].name
    assert _compose_project_name({environment_name: value}) == value


@pytest.mark.parametrize(
    "value",
    [
        "",
        "localhost",
        "0.0.0.0",
        "127.0.0.01",
        "127.0.0.1",
        "::1",
        pytest.param(str(IPv4Address(0xA9FE0101)), id="link-local"),
        "224.0.0.1",
        "255.255.255.255",
        " 127.0.0.1",
    ],
)
def test_public_bind_address_rejects_ambiguous_or_unsafe_values(value: str) -> None:
    """发布绑定地址必须是规范 IPv4，且不得使用通配、链路本地、组播、广播或保留地址。

    参数:
        value（str）表示一个非法或存在解析歧义的绑定地址。
    """

    environment_name = deployment_input_specs_by_role()["public_bindings"].name
    with pytest.raises(ComposeDeploymentContractError, match=environment_name):
        _public_bindings({environment_name: json.dumps([{"bind_ipv4":value, "port":443}]),
                          "EDGE_ALLOWED_SOURCE_CIDRS":"198.51.100.20/32"})


@pytest.mark.parametrize("value", ["192.0.2.10", "10.20.0.1"])
def test_public_bind_address_accepts_unicast(value: str) -> None:
    """正式单播地址保持原值，候选回环由候选模式独立裁决。

    参数:
        value（str）表示一个规范 IPv4 绑定地址。
    """

    environment_name = deployment_input_specs_by_role()["public_bindings"].name
    assert _public_bindings({environment_name: json.dumps([{"bind_ipv4":value, "port":443}]),
                             "EDGE_ALLOWED_SOURCE_CIDRS":"198.51.100.20/32"}) == ((value, "443"),)


def test_absolute_paths_and_required_mapping_helpers_enforce_exact_shapes(tmp_path: Path) -> None:
    """部署目录和 Compose object 辅助入口必须拒绝空白、相对或非文本映射。

    参数:
        tmp_path（Path）表示合法绝对目录样本。
    """

    key = deployment_input_specs_by_role()["instance_root"].name
    assert _absolute_deployment_path({key: str(tmp_path.resolve())}, key) == tmp_path.resolve()
    for invalid in ("", " relative", "relative/path", "bad\npath"):
        with pytest.raises(ComposeDeploymentContractError, match=key):
            _absolute_deployment_path({key: invalid}, key)

    assert _required_mapping({"item": {"key": "value"}}, "item", "item") == {"key": "value"}
    with pytest.raises(ComposeDeploymentContractError, match="必须是 object"):
        _required_mapping({"item": []}, "item", "item")
    assert _required_string_mapping({"item": {"key": "value"}}, "item", "item") == {"key": "value"}
    with pytest.raises(ComposeDeploymentContractError, match="string-to-string"):
        _required_string_mapping({"item": {"key": 1}}, "item", "item")
    _require_exact_keys({"one": 1}, {"one"}, "closed")
    with pytest.raises(ComposeDeploymentContractError, match="字段全集漂移"):
        _require_exact_keys({"one": 1, "extra": 2}, {"one"}, "closed")


def test_runtime_environment_rejects_path_root_and_host_projection_drift(tmp_path: Path) -> None:
    """完整 Compose 校验必须在解析 JSON 前拒绝相对根、实例根漂移和宿主 Secret 投影漂移。

    参数:
        tmp_path（Path）表示构造绝对仓库、实例和部署 env 路径的隔离目录。
    """

    absolute_root = tmp_path.resolve()
    metadata = _build_metadata()
    with pytest.raises(ComposeDeploymentContractError, match="必须全部是绝对路径"):
        validated_compose_runtime_environment(
            compose_config_file=absolute_root / "compose.json",
            env_file=Path("relative.env"),
            deployment_values={},
            host_files={},
            build_metadata=metadata,
            instance_root=absolute_root / "instance",
        )

    instance_root_name = deployment_input_specs_by_role()["instance_root"].name
    derived_inputs = deployment_input_specs_by_derived_value_kind()
    application_state_name = derived_inputs["application_state"].name
    storage_generation_name = derived_inputs["storage_generation"].name
    values = {
        instance_root_name: str(absolute_root / "configured-instance"),
        application_state_name: str(absolute_root / "configured-instance" / LOCAL_STATE_PATH),
        storage_generation_name: "generation-1",
    }
    with pytest.raises(ComposeDeploymentContractError, match="稳定实例根不一致"):
        validated_compose_runtime_environment(
            compose_config_file=absolute_root / "compose.json",
            env_file=absolute_root / ".env",
            deployment_values=values,
            host_files={},
            build_metadata=metadata,
            instance_root=absolute_root / "runtime-instance",
        )

    instance_root = absolute_root / "configured-instance"
    complete_values = {
        **values,
        **{
            requirement.environment_name: f"secrets/{index}.secret"
            for index, requirement in enumerate(host_secret_file_requirements())
        },
    }
    with pytest.raises(ComposeDeploymentContractError, match="宿主 Secret 路径投影不一致"):
        validated_compose_runtime_environment(
            compose_config_file=absolute_root / "compose.json",
            env_file=absolute_root / ".env",
            deployment_values=complete_values,
            host_files={},
            build_metadata=metadata,
            instance_root=instance_root,
            storage_generation_ref="generation-1",
        )
