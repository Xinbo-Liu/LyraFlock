"""验证部署输入、Secret/TLS、镜像与 release 输入唯一目录的闭合失败。"""

from __future__ import annotations

import dataclasses
import ipaddress
from pathlib import Path
from typing import cast

import pytest

from agent_contracts.deployment import configuration as deployment_configuration
from agent_contracts.deployment import container as deployment_container
from agent_contracts.deployment import release as deployment_release
from agent_contracts.deployment.runtime_layout import (
    CONTAINER_APPLICATION_ROOT,
    RUNTIME_GID,
    RUNTIME_UID,
)


def _test_url(scheme: str, authority_and_path: str) -> str:
    """构造不在测试源码保留网络端点字面量的合成 URL。

    参数:
        scheme（str）表示测试协议名。
        authority_and_path（str）表示合成 authority 与路径。

    返回:
        str: 仅供解析器正负向测试的 URL。
    """

    return f"{scheme}{chr(58)}{chr(47)}{chr(47)}{authority_and_path}"


def test_operations_container_runtime_reuses_central_application_root() -> None:
    """离线 operations 的工作目录和虚拟环境入口不得复制另一份容器应用根。"""

    runtime = next(
        spec.container_runtime
        for spec in deployment_container.DEPLOYMENT_IMAGE_SPECS
        if spec.container_runtime is not None
    )

    assert runtime.working_directory == CONTAINER_APPLICATION_ROOT.as_posix()
    assert runtime.path_entries[0] == (CONTAINER_APPLICATION_ROOT / ".venv" / "bin").as_posix()


def test_runtime_image_help_commands_and_config_identity_have_one_catalog_owner() -> None:
    """backend 验收入口显式登记，operations 则必须由真实 Entrypoint/Cmd 派生。"""

    specs = deployment_container.deployment_image_specs_by_role()
    backend = specs["backend"]
    operations = specs["operations"]
    assert backend.runtime_validation_command == ("python", "start.py", "--help")
    assert operations.container_runtime is not None
    assert operations.runtime_validation_command == (
        *operations.container_runtime.entrypoint,
        *operations.container_runtime.command,
    )
    assert backend.runtime_application_input_digest_keys == ()
    assert operations.runtime_application_input_digest_keys == ("runtime_policy_digest",)
    assert backend.runtime_user == f"{RUNTIME_UID}:{RUNTIME_GID}"
    assert operations.runtime_user == operations.container_runtime.user
    assert {
        backend.runtime_working_directory,
        operations.runtime_working_directory,
    } == {CONTAINER_APPLICATION_ROOT.as_posix()}


def test_input_parsers_cover_empty_valid_and_rejected_values(
    tmp_path: Path,
) -> None:
    """部署输入解析器规范化类型并保持诊断值脱敏。"""

    assert deployment_configuration._identity_parser("value") == "value"
    absolute = tmp_path / "deployment"
    assert deployment_configuration._absolute_path_parser(str(absolute)) == str(absolute)
    for invalid in ("relative", str(Path(absolute.anchor))):
        with pytest.raises(ValueError):
            deployment_configuration._absolute_path_parser(invalid)

    loopback = ipaddress.IPv4Network((int(ipaddress.IPv4Address(0x7F000001)), 32))
    private_network = ipaddress.IPv4Network((0x0A000000, 24))
    network_text = f"{loopback} {private_network}"
    assert deployment_configuration._ipv4_networks_parser(network_text) == network_text
    invalid_ipv4 = (
        "",
        f"{ipaddress.IPv4Address(int(private_network.network_address) + 1)}/24",
        str(ipaddress.IPv6Network((0x20010DB8000000000000000000000000, 64))),
    )
    for invalid in invalid_ipv4:
        with pytest.raises(ValueError):
            deployment_configuration._ipv4_networks_parser(invalid)

    assert deployment_configuration._build_source_parser("  ") == ""
    assert deployment_configuration._build_source_parser(
        _test_url("https", "packages.invalid/simple"),
    ) == _test_url("https", "packages.invalid/simple")
    multiple_sources = " ".join(
        (
            _test_url("https", "packages.invalid/simple"),
            _test_url("http", "cache.invalid/simple"),
        )
    )
    for invalid in (
        "direct",
        "off",
        "direct,off",
        multiple_sources,
        _test_url("ftp", "packages.invalid"),
        _test_url("https", "user@packages.invalid"),
        _test_url("https", "packages.invalid:"),
        _test_url("https", "packages.invalid:invalid/simple"),
        _test_url("https", "packages.invalid:70000/simple"),
        f"{_test_url('https', 'packages.invalid/simple')}?token=hidden",
        f"{_test_url('https', 'packages.invalid/')}#fragment",
        f"{_test_url('https', 'packages.invalid/simple')}\x7f",
        _test_url("https", "/missing-host"),
    ):
        with pytest.raises(ValueError):
            deployment_configuration._build_source_parser(invalid)

    deployment_configuration._required_validator("configured")
    with pytest.raises(ValueError):
        deployment_configuration._required_validator("")


def test_production_project_identity_tracks_the_complete_release_identity() -> None:
    """同源码和配方下的部署输入变化仍必须形成不同生产 Compose 项目。"""

    identity = deployment_release.DEPLOYMENT_IDENTITY_POLICY
    first_release = identity.release_id(
        "a" * 40,
        "b" * 64,
        "c" * 64,
    )
    second_release = identity.release_id(
        "a" * 40,
        "b" * 64,
        "d" * 64,
    )
    policy = deployment_release.DEPLOYMENT_PROJECT_NAME_POLICY
    first_project = policy.production(first_release)
    second_project = policy.production(second_release)

    assert first_release != second_release
    assert first_project != second_project
    assert first_project.endswith(first_release)
    assert len(first_project) <= 63
    with pytest.raises(ValueError):
        policy.production("../release")


def test_build_time_rejects_offset_overflow_and_preserves_valid_precision() -> None:
    """构建时间保留合法偏移和微秒原文，拒绝会被标准库进位的非法时区分钟。"""
    for offset in ("Z", "+23:59", "-23:59"):
        value = f"2026-08-11T12:00:00.123456{offset}"
        assert deployment_release.DEPLOYMENT_IDENTITY_POLICY.build_time(value) == value
    for offset in ("+08:60", "-00:60", "+00:99", "+24:00"):
        with pytest.raises(ValueError):
            deployment_release.DEPLOYMENT_IDENTITY_POLICY.build_time(f"2026-08-11T12:00:00{offset}")


def test_input_catalog_rejects_duplicate_and_unclosed_semantics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """部署输入目录拒绝名称、派生语义及职责的重复或错配。"""

    original = deployment_configuration.DEPLOYMENT_INPUT_SPECS
    first = original[0]
    derived = next(spec for spec in original if spec.derived_value_kind is not None)
    role = next(spec for spec in original if spec.role is not None)
    invalid_catalogs = (
        (*original, dataclasses.replace(first)),
        (
            *original,
            dataclasses.replace(
                first,
                name="SYNTHETIC_DERIVED",
                exposure="derived",
                derived_value_kind=None,
            ),
        ),
        (
            *original,
            dataclasses.replace(
                derived,
                name="SYNTHETIC_DERIVED",
            ),
        ),
        (
            *original,
            dataclasses.replace(
                role,
                name="SYNTHETIC_ROLE",
            ),
        ),
    )
    for catalog in invalid_catalogs:
        monkeypatch.setattr(
            deployment_configuration,
            "DEPLOYMENT_INPUT_SPECS",
            catalog,
        )
        with pytest.raises(RuntimeError):
            deployment_configuration.deployment_input_specs_by_name()
    monkeypatch.setattr(
        deployment_configuration,
        "DEPLOYMENT_INPUT_SPECS",
        original,
    )
    assert len(deployment_configuration.deployment_input_specs_by_name()) == len(original)


def test_secret_catalog_rejects_duplicate_dimensions_and_content_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Secret 目录拒绝各稳定标识复用及内容/输入/空值语义错配。"""

    original = deployment_configuration.DEPLOYMENT_SECRET_BINDINGS
    first = original[0]
    invalid_catalogs = [
        (*original, dataclasses.replace(first)),
        (
            *original,
            dataclasses.replace(
                first,
                settings_field_name="synthetic_field",
            ),
        ),
    ]
    for field_name in (
        "host_environment_name",
        "runtime_environment_name",
        "compose_source_name",
        "target_name",
        "canonical_file_name",
    ):
        invalid_catalogs.append(
            (
                *original,
                dataclasses.replace(
                    original[1],
                    settings_field_name=f"synthetic_{field_name}",
                    **{field_name: getattr(first, field_name)},
                ),
            )
        )
    # 内容变异保留合法的实例归属和 PG 角色组合，确保进入目录级语义检查。
    invalid_catalogs.extend(
        (
            (dataclasses.replace(first, allow_empty=not first.allow_empty), *original[1:]),
            (
                dataclasses.replace(
                    first,
                    content_kind="backup_key",
                    settings_input_kind="secret_value",
                    postgres_profile_role=None,
                    instance_owned=True,
                ),
                *original[1:],
            ),
            (
                dataclasses.replace(
                    first,
                    content_kind="provider_credential",
                    settings_input_kind="secret_file_reference",
                    allow_empty=False,
                    postgres_profile_role=None,
                    instance_owned=False,
                ),
                *original[1:],
            ),
            (
                dataclasses.replace(
                    first, content_kind="postgres_profile", postgres_profile_role="app_core",
                    settings_input_kind="secret_value", instance_owned=True,
                ),
                *original[1:],
            ),
        )
    )
    for catalog in invalid_catalogs:
        monkeypatch.setattr(
            deployment_configuration,
            "DEPLOYMENT_SECRET_BINDINGS",
            catalog,
        )
        with pytest.raises(RuntimeError):
            deployment_configuration.deployment_secret_bindings_by_field()
    monkeypatch.setattr(
        deployment_configuration,
        "DEPLOYMENT_SECRET_BINDINGS",
        original,
    )
    assert len(deployment_configuration.deployment_secret_bindings_by_field()) == len(original)


def test_tls_catalog_rejects_role_target_filename_and_limit_drift(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TLS 目录拒绝职责/环境/目标复用及文件、权限、大小语义漂移。"""

    original = deployment_configuration.DEPLOYMENT_TLS_BINDINGS
    first, second = original[:2]
    non_boolean_owner = dataclasses.replace(second)
    object.__setattr__(
        non_boolean_owner,
        "requires_gateway_user_owner",
        1,
    )
    with pytest.raises(ValueError):
        dataclasses.replace(second, host_mode=-1)
    with pytest.raises(ValueError):
        dataclasses.replace(second, host_mode=0o1000)
    with pytest.raises(ValueError):
        dataclasses.replace(second, max_bytes=0)

    invalid_variants = (
        dataclasses.replace(second, role=first.role),
        dataclasses.replace(
            second,
            host_environment_name=first.host_environment_name,
        ),
        dataclasses.replace(second, container_path=first.container_path),
        dataclasses.replace(
            second,
            canonical_file_name=first.canonical_file_name,
        ),
        dataclasses.replace(second, container_path="relative/path"),
        dataclasses.replace(
            second,
            container_path="/runtime/not-the-file.pem",
        ),
        non_boolean_owner,
    )
    for variant in invalid_variants:
        monkeypatch.setattr(
            deployment_configuration,
            "DEPLOYMENT_TLS_BINDINGS",
            (first, variant),
        )
        with pytest.raises(RuntimeError):
            deployment_configuration.deployment_tls_bindings_by_role()
    monkeypatch.setattr(
        deployment_configuration,
        "DEPLOYMENT_TLS_BINDINGS",
        original,
    )
    assert len(deployment_configuration.deployment_tls_bindings_by_role()) == len(original)


def test_image_catalog_rejects_duplicate_recipe_and_build_family_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """镜像目录拒绝重复 target、配方分叉及构建族根身份绑定不闭合。"""

    original = deployment_container.DEPLOYMENT_IMAGE_SPECS
    first, second = original[:2]
    offline_runtime = next(spec.container_runtime for spec in original if spec.container_runtime is not None)
    root_build_argument = first.external_base_images[0].build_argument
    common_build_argument = next(
        spec.name
        for spec in deployment_configuration.DEPLOYMENT_INPUT_SPECS
        if spec.derived_value_kind == "build_commit"
    )
    invalid_catalogs = (
        (*original, dataclasses.replace(first)),
        (
            first,
            dataclasses.replace(second, repository=first.repository),
            *original[2:],
        ),
        (
            first,
            dataclasses.replace(second, build_target=first.build_target),
            *original[2:],
        ),
        (
            first,
            dataclasses.replace(second, dockerignore="deploy/other.dockerignore"),
            *original[2:],
        ),
        (
            first,
            dataclasses.replace(second, dockerfile="deploy/other.Dockerfile"),
            *original[2:],
        ),
        (
            dataclasses.replace(
                first,
                build_family_root_role="missing-role",
                build_family_root_image_id_build_argument="BASE_ID",
                build_family_root_image_id_label="base-id",
            ),
            *original[1:],
        ),
        (
            dataclasses.replace(
                first,
                build_family_root_role=second.role,
                build_family_root_image_id_build_argument=None,
                build_family_root_image_id_label="base-id",
            ),
            *original[1:],
        ),
        (
            dataclasses.replace(
                first,
                build_family_root_role=second.role,
                build_family_root_image_id_build_argument="BASE_ID",
                build_family_root_image_id_label="base-id",
            ),
            second,
            *original[2:],
        ),
        (
            first,
            dataclasses.replace(
                second,
                build_family_root_image_id_build_argument=root_build_argument,
            ),
            *original[2:],
        ),
        (
            first,
            dataclasses.replace(
                second,
                build_family_root_image_id_build_argument=common_build_argument,
            ),
            *original[2:],
        ),
        (
            first,
            dataclasses.replace(
                second,
                build_family_root_image_id_label=deployment_container.DEPLOYMENT_IMAGE_ROLE_LABEL,
            ),
            *original[2:],
        ),
        (
            first,
            dataclasses.replace(second, build_target="Invalid Target"),
            *original[2:],
        ),
        (
            dataclasses.replace(
                first,
                container_runtime=offline_runtime,
            ),
            *original[1:],
        ),
        tuple(
            dataclasses.replace(spec, validation_command=("",)) if spec.validation_command is not None else spec
            for spec in original
        ),
        (
            first,
            dataclasses.replace(
                second,
                validation_command=("validate",),
            ),
            *original[2:],
        ),
    )
    for catalog in invalid_catalogs:
        monkeypatch.setattr(
            deployment_container,
            "DEPLOYMENT_IMAGE_SPECS",
            catalog,
        )
        with pytest.raises(RuntimeError):
            deployment_container.deployment_image_specs_by_role()
    monkeypatch.setattr(
        deployment_container,
        "DEPLOYMENT_IMAGE_SPECS",
        original,
    )
    assert len(deployment_container.deployment_image_specs_by_role()) == len(original)


def test_gateway_commands_share_one_command_spec() -> None:
    """gateway 常驻、语法和执行树验收命令必须从同一共享参数规格派生。"""

    gateway = deployment_container.deployment_image_specs_by_role()["gateway"]
    runtime = gateway.compose_runtime

    assert runtime is not None
    command_spec = deployment_container.DEPLOYMENT_GATEWAY_COMMAND_SPEC
    commands = (
        command_spec.runtime_command,
        command_spec.validation_command,
        command_spec.adaptation_command,
    )
    assert (runtime.command, gateway.validation_command) == commands[:2]
    assert commands[2] == (
        command_spec.executable,
        command_spec.adaptation_operation,
        *commands[0][2:],
    )
    assert len({command[1] for command in commands}) == 3


def test_image_catalog_binds_dockerignore_to_dockerfile_sidecar(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BuildKit 实际读取的 sidecar ignore 路径不能与 catalog recipe identity 分叉。"""

    original = deployment_container.DEPLOYMENT_IMAGE_SPECS
    backend = original[0]
    monkeypatch.setattr(
        deployment_container,
        "DEPLOYMENT_IMAGE_SPECS",
        (
            dataclasses.replace(backend, dockerignore="deploy/shared.dockerignore"),
            *original[1:],
        ),
    )

    with pytest.raises(RuntimeError, match="Dockerfile target"):
        deployment_container.deployment_image_specs_by_role()


def test_image_catalog_rejects_numeric_build_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """镜像 target 与 COPY source stage 共享同一非数字 alias 合同。"""

    original = deployment_container.DEPLOYMENT_IMAGE_SPECS
    monkeypatch.setattr(
        deployment_container,
        "DEPLOYMENT_IMAGE_SPECS",
        (dataclasses.replace(original[0], build_target="0"), *original[1:]),
    )
    with pytest.raises(RuntimeError, match="Dockerfile target"):
        deployment_container.deployment_image_specs_by_role()


@pytest.mark.parametrize(
    "path",
    ("C:/outside", "deploy//backend.Dockerfile", "deploy/./backend.Dockerfile"),
)
def test_image_catalog_rejects_noncanonical_dockerfile_paths(
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    """Dockerfile 及实际 sidecar 必须共享不可逃逸的仓库相对 POSIX 路径。"""

    original = deployment_container.DEPLOYMENT_IMAGE_SPECS
    backend = original[0]
    monkeypatch.setattr(
        deployment_container,
        "DEPLOYMENT_IMAGE_SPECS",
        (
            dataclasses.replace(
                backend,
                dockerfile=path,
                dockerignore=f"{path}.dockerignore",
            ),
            *original[1:],
        ),
    )

    with pytest.raises(RuntimeError, match="Dockerfile target"):
        deployment_container.deployment_image_specs_by_role()


@pytest.mark.parametrize(
    "path",
    (
        "C:/outside-runtime-modules.json",
        "deploy//backend-runtime-modules.json",
        "deploy/./backend-runtime-modules.json",
    ),
)
def test_image_catalog_rejects_noncanonical_runtime_contract_paths(
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    """runtime contract 复用同一仓库路径合同，不能保留较宽的局部解析。"""

    original = deployment_container.DEPLOYMENT_IMAGE_SPECS
    backend = original[0]
    monkeypatch.setattr(
        deployment_container,
        "DEPLOYMENT_IMAGE_SPECS",
        (
            dataclasses.replace(backend, runtime_module_contract=path),
            *original[1:],
        ),
    )

    with pytest.raises(RuntimeError, match="Dockerfile target"):
        deployment_container.deployment_image_specs_by_role()


@pytest.mark.parametrize(
    "digest_keys",
    (("unknown_digest",), ("runtime_policy_digest", "runtime_policy_digest")),
)
def test_image_catalog_rejects_unregistered_or_duplicate_runtime_application_inputs(
    digest_keys: tuple[str, ...],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """角色镜像只能引用中央 release 输入职责，不能另建路径表或重复登记。"""

    original = deployment_container.DEPLOYMENT_IMAGE_SPECS
    operations = original[1]
    monkeypatch.setattr(
        deployment_container,
        "DEPLOYMENT_IMAGE_SPECS",
        (
            original[0],
            dataclasses.replace(
                operations,
                runtime_application_input_digest_keys=digest_keys,
            ),
            *original[2:],
        ),
    )

    with pytest.raises(RuntimeError, match="Dockerfile target"):
        deployment_container.deployment_image_specs_by_role()


@pytest.mark.parametrize(
    "path",
    ("C:/outside", "deploy//input.json", "deploy/./input.json"),
)
def test_build_recipe_rejects_noncanonical_shared_inputs(path: str) -> None:
    """共享配方输入不得使用驱动器、重复分隔符或点段。"""

    recipe = dataclasses.replace(
        deployment_container.DEPLOYMENT_BUILD_RECIPE_SPEC,
        shared_input_paths=(path,),
    )
    with pytest.raises(RuntimeError, match="仓库相对路径"):
        recipe.input_paths(
            deployment_container.DEPLOYMENT_IMAGE_SPECS,
            deployment_release.DEPLOYMENT_RELEASE_INPUT_SPECS,
        )


def test_release_input_catalog_rejects_duplicate_or_escaping_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """release 输入目录拒绝摘要复用、路径复用、空值、绝对路径和越界。"""

    original = deployment_release.DEPLOYMENT_RELEASE_INPUT_SPECS
    first, second = original[:2]
    invalid_variants = (
        dataclasses.replace(second, digest_key=first.digest_key),
        dataclasses.replace(second, relative_path=first.relative_path),
        dataclasses.replace(second, relative_path=""),
        dataclasses.replace(second, relative_path="/absolute"),
        dataclasses.replace(second, relative_path=r"windows\path"),
        dataclasses.replace(second, relative_path="../escape"),
        dataclasses.replace(second, relative_path="C:/outside"),
        dataclasses.replace(second, relative_path="deploy//input.json"),
        dataclasses.replace(second, relative_path="deploy/./input.json"),
        # 负向类型测试：用整数冒充构建配方布尔标志，验证运行时类型检查失败关闭。
        dataclasses.replace(second, include_in_build_recipe=cast(bool, 1)),
        # 负向类型测试：用整数冒充活动合同布尔标志，验证运行时类型检查失败关闭。
        dataclasses.replace(second, include_in_active_runtime_contract=cast(bool, 1)),
    )
    for variant in invalid_variants:
        monkeypatch.setattr(
            deployment_release,
            "DEPLOYMENT_RELEASE_INPUT_SPECS",
            (first, variant, *original[2:]),
        )
        with pytest.raises(RuntimeError):
            deployment_release.deployment_release_input_specs_by_digest_key()
    monkeypatch.setattr(
        deployment_release,
        "DEPLOYMENT_RELEASE_INPUT_SPECS",
        original,
    )
    assert len(deployment_release.deployment_release_input_specs_by_digest_key()) == len(original)


def test_public_surface_policy_is_an_active_release_input_without_expanding_build_recipe() -> None:
    """公开面策略进入 plan 与活动合同，但不冒充镜像构建配方。"""

    spec = deployment_release.deployment_release_input_specs_by_digest_key()["public_surface_policy_digest"]

    assert spec.relative_path == "scripts/governance/policies/public_surface_policy.json"
    assert spec.include_in_active_runtime_contract is True
    assert spec.include_in_build_recipe is False
    assert spec.relative_path not in deployment_container.DEPLOYMENT_BUILD_RECIPE_SPEC.input_paths(
        deployment_container.DEPLOYMENT_IMAGE_SPECS,
        deployment_release.DEPLOYMENT_RELEASE_INPUT_SPECS,
    )
