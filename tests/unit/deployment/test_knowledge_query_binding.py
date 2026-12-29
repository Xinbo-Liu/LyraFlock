"""验证知识查询绑定的冻结、来源身份及宿主运行材料核验。"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import deploy.control_plane.knowledge_query as query_host
import deploy.control_plane.runtime_evidence as control_runtime_evidence
import host_filesystem.trusted_posix_path as trusted_path
import knowledge_base.adapters.filesystem.query_installation as installation
from agent_contracts.deployment.knowledge_instance import KnowledgeInstanceResourcesV1
from agent_contracts.deployment.knowledge_query import (
    KNOWLEDGE_QUERY_SECRET_NAMES,
    knowledge_query_compose_fragment,
    knowledge_query_network_addresses,
    validate_knowledge_query_binding,
)
from agent_contracts.deployment.layout import DeploymentReleaseLayout
from agent_contracts.deployment.runtime_layout import (
    ISOLATED_KNOWLEDGE_RUN_LABEL,
    KNOWLEDGE_APPLICATION_READER_PATH,
    KNOWLEDGE_BINDING_PROBE_PATH,
    KNOWLEDGE_BINDING_RECORD_ROOT_PATH,
    KNOWLEDGE_CANDIDATE_LOCK_PATH,
    KNOWLEDGE_CANONICAL_ROOT_PATH,
    KNOWLEDGE_STORAGE_CAPACITY_PATH,
    KNOWLEDGE_VERSION_MANIFEST_SOURCE_PATH,
    MODEL_RESOURCE_LOCK_DIRECTORY_PATH,
)
from deploy.control_plane.contracts import CompletedCommand, DeploymentControlError, _StableContainerStatus
from host_filesystem.file_identity import read_posix_access_acl_v1
from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1
from knowledge_base.adapters.filesystem.backend_binding_files import _reader_acl_bytes_v1
from knowledge_base.adapters.filesystem.version_baseline import KnowledgeContractBaselineError
from knowledge_base.adapters.postgres.contract import PostgresCredentialError
from knowledge_base.adapters.postgres.init_profile import postgres_hba_policy_bytes_v1
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointProfileV1,
    KnowledgeServiceEndpointsV1,
)
from tests.unit.deployment.support import synthetic_knowledge_query_binding


class QueryNetworkRunner:
    """提供真实 inspect 文档形状，并拒绝任何 mutation 命令。"""

    @property
    def control_environment(self) -> Mapping[str, str]:
        """网络观察不需要额外进程环境。"""
        return {}

    def __init__(self, binding: dict[str, Any], *, candidate: bool = True) -> None:
        self.binding = binding
        self.container_id = "a" * 64
        self.ai = ("candidate_ai", "172.30.0.2")
        self.labels = {"com.docker.compose.project": "candidate", "com.docker.compose.service": "backend",
                       "com.docker.compose.project.config_files": "/release/base.yml,/release/query.json"}
        self.networks: dict[str, Any] = {}
        self.document: dict[str, Any] = {
            "Id": self.container_id, "Image": "sha256:" + "b" * 64,
            "State": {"Running": True, "Status": "running"},
            "Config": {"Labels": dict(self.labels)}, "NetworkSettings": {"Networks": {}},
        }
        for entry in binding["networks"].values():
            name = entry["name"]
            address = entry["candidate_address" if candidate else "production_address"]
            subnet = address.rsplit(".", 1)[0]
            self.networks[name] = {
                "Id": entry["id"], "Name": name, "Driver": "bridge", "Internal": True, "EnableIPv6": False,
                "Labels": {ISOLATED_KNOWLEDGE_RUN_LABEL: Path(binding["deployment_identity"]["run_root"]).name},
                "IPAM": {"Driver": "default", "Config": [{"Subnet": subnet + ".0/24", "Gateway": subnet + ".1",
                                                          "IPRange": ""}]},
                "Containers": {self.container_id: {"IPv4Address": address + "/24"}},
            }
            self.document["NetworkSettings"]["Networks"][name] = {
                "IPAMConfig": {"IPv4Address": address}, "IPAddress": address, "NetworkID": entry["id"],
            }
        self.networks[self.ai[0]] = {"Id": "c" * 64, "Name": self.ai[0],
                                   "Containers": {self.container_id: {"IPv4Address": self.ai[1] + "/28"}}}
        self.document["NetworkSettings"]["Networks"][self.ai[0]] = {
            "IPAMConfig": {"IPv4Address": self.ai[1]}, "IPAddress": self.ai[1], "NetworkID": "c" * 64,
        }

    def run(self, args: Sequence[str], **_kwargs: Any) -> CompletedCommand:
        if tuple(args[:3]) == ("docker", "network", "inspect"):
            document = self.networks[args[3]]
        elif tuple(args[:3]) == ("docker", "container", "inspect") and args[3] == self.container_id:
            document = self.document
        else:
            raise AssertionError("查询边界不允许 mutation 或其他对象读取")
        return CompletedCommand(tuple(args), 0, json.dumps([document]), "")


@pytest.mark.parametrize("field,value", [
    ("schema_version", True), ("source_commit", "unknown"), ("candidate_lock_sha256", "short"),
    ("network_plan", []), ("mounts", {}), ("query_secrets", {}), ("networks", {}),
    ("unregistered", "a" * 40),
])
def test_binding_rejects_malformed_consumed_fields(field: str, value: object) -> None:
    binding = synthetic_knowledge_query_binding()
    binding[field] = value
    with pytest.raises(ValueError):
        validate_knowledge_query_binding(binding)


def test_binding_verifies_query_runtime_contract_before_host_access(monkeypatch: pytest.MonkeyPatch) -> None:
    """查询方需支持当前应用运行合同，缺少约束时不得调用宿主命令。"""

    binding = synthetic_knowledge_query_binding()
    checked = validate_knowledge_query_binding(binding)
    assert checked["source_commit"] == binding["source_commit"]
    assert checked["mounts"] == binding["mounts"]
    candidate = {"fixed_policies": {"deployment": {"environment_paths": {"isolated_test": {
        "application_runtime_binding": {"schema_version": 3, "runtime_kind": "compose"},
    }}}}}
    monkeypatch.setattr(query_host, "bind_query_installation_v1",
                        lambda _path: nullcontext((DeploymentPathsV1(), {})))
    monkeypatch.setattr(installation, "verify_query_reader_mount_sources_v1", lambda _paths: {})
    monkeypatch.setattr(installation, "read_application_reader_uid_v1", lambda _paths: 10001)
    monkeypatch.setattr(installation, "read_installed_capacity_profile_v1", lambda _paths: None)
    monkeypatch.setattr(installation, "_require_query_postgres_access", lambda _paths: None)
    monkeypatch.setattr(installation, "KnowledgeContractBaselineResolverV1",
                        lambda **_kwargs: SimpleNamespace(resolve=lambda: None))
    monkeypatch.setattr(installation, "read_trusted_root_regular_v1",
                        lambda *_args, **_kwargs: json.dumps(candidate).encode())

    def no_command(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("合同不完整时不得进入网络或容器操作")

    with pytest.raises(DeploymentControlError) as failure:
        query_host.capture_knowledge_query_binding(Path("/installation"), SimpleNamespace(run=no_command))
    assert failure.value.diagnostics[0].code == "KNOWLEDGE_QUERY_INSTALLATION_INVALID"
    assert str(failure.value.__cause__) == "application_runtime_contract_invalid"


@pytest.mark.parametrize("candidate", (False, True))
def test_projection_only_grants_backend_readonly_query_access(candidate: bool) -> None:
    """查询投影交付授权资料、两个查询凭据副本及无秘密的只读模型资源许可。"""
    binding = synthetic_knowledge_query_binding()
    release = DeploymentReleaseLayout(Path("/opt/releases/test"))
    fragment = knowledge_query_compose_fragment(
        binding, release, network_addresses=knowledge_query_network_addresses(binding, candidate=candidate),
    )
    assert set(fragment["services"]) == {"backend"}
    allowed_targets = {str(target) for target in (
        KNOWLEDGE_APPLICATION_READER_PATH, KNOWLEDGE_BINDING_PROBE_PATH, KNOWLEDGE_BINDING_RECORD_ROOT_PATH,
        KNOWLEDGE_CANDIDATE_LOCK_PATH, KNOWLEDGE_CANONICAL_ROOT_PATH, KNOWLEDGE_STORAGE_CAPACITY_PATH,
        KNOWLEDGE_VERSION_MANIFEST_SOURCE_PATH,
    )} | {"/data/tokenizer", "/opt/lyraflock-kb/tzdb/tzdata-test.whl"}
    expected_sources = {target: binding["mounts"][target]["source"] for target in allowed_targets}
    expected_sources.update({
        "/run/secrets/" + name: str(release.knowledge_query_secret_root / name)
        for name in ("postgres_query_reader_credentials", "qdrant_read_only_api_key")
    })
    expected_sources[str(MODEL_RESOURCE_LOCK_DIRECTORY_PATH)] = str(MODEL_RESOURCE_LOCK_DIRECTORY_PATH)
    volumes = fragment["services"]["backend"]["volumes"]
    targets = [item["target"] for item in volumes]
    assert len(targets) == len(set(targets))
    assert {item["target"]: item["source"] for item in volumes} == expected_sources
    assert all(item["type"] == "bind" and item["read_only"] is True
               and item["bind"] == {"create_host_path": False} for item in volumes)
    address_field = "candidate_address" if candidate else "production_address"
    assert fragment["services"]["backend"]["networks"] == {
        name: {"ipv4_address": binding["networks"][name][address_field]}
        for name in ("knowledge_data", "knowledge_embedding")
    }
    assert fragment["networks"] == {
        name: {"external": True, "name": binding["networks"][name]["name"]}
        for name in ("knowledge_data", "knowledge_embedding")
    }


@pytest.mark.parametrize("target", (
    "/etc/lyraflock-kb/generation-endpoint.json", "/var/lib/lyraflock-kb/grounded-profile/model-manifest.json",
    "/etc/lyraflock-kb/application-binding.json", "/srv/lyraflock-kb/inbox", "/srv/lyraflock-kb/cas",
))
def test_projection_rejects_nonquery_mount_even_when_material_count_is_unchanged(target: str) -> None:
    """替换一个读取目标也不能借原材料数量获得旧生成、管理或可写资料能力。"""
    binding = synthetic_knowledge_query_binding()
    binding["mounts"][target] = binding["mounts"].pop(str(KNOWLEDGE_APPLICATION_READER_PATH))
    with pytest.raises(ValueError, match="knowledge_query_binding_invalid"):
        knowledge_query_compose_fragment(
            binding, DeploymentReleaseLayout(Path("/opt/releases/test")),
            network_addresses={name: entry["candidate_address"] for name, entry in binding["networks"].items()},
        )


@pytest.mark.parametrize("secret", ("postgres_control_service_credentials", "qdrant_management_api_key"))
def test_projection_rejects_management_credentials_even_when_secret_count_is_unchanged(secret: str) -> None:
    """管理凭据不能替换查询凭据后进入后端只读查询投影。"""
    binding = synthetic_knowledge_query_binding()
    binding["query_secrets"][secret] = binding["query_secrets"].pop("postgres_query_reader_credentials")
    with pytest.raises(ValueError, match="knowledge_query_binding_invalid"):
        knowledge_query_compose_fragment(
            binding, DeploymentReleaseLayout(Path("/opt/releases/test")),
            network_addresses={name: entry["candidate_address"] for name, entry in binding["networks"].items()},
        )


@pytest.mark.parametrize("empty_defaults", ({}, {"IPRange": ""}, {"IPRange": "", "AuxiliaryAddresses": {}}))
def test_network_observation_accepts_docker_empty_ipam_defaults(empty_defaults: dict[str, Any]) -> None:
    """Docker 可省略或显式返回空 IPAM 默认值，不改变冻结的网段与网关。"""
    binding = synthetic_knowledge_query_binding()
    runner = QueryNetworkRunner(binding)
    for network in runner.networks.values():
        if "IPAM" in network:
            configuration = network["IPAM"]["Config"][0]
            configuration.pop("IPRange")
            configuration.update(empty_defaults)
    assert set(query_host._network_documents(binding, runner)) == set(binding["networks"])


@pytest.mark.parametrize("field,value", (
    ("Subnet", "172.31.0.0/24"), ("Gateway", "172.31.0.1"), ("IPRange", "172.28.241.128/25"),
    ("AuxiliaryAddresses", {"reserved": "172.28.241.21"}), ("undeclared", "value"),
))
def test_network_observation_rejects_changed_ipam_allocation(field: str, value: object) -> None:
    """非空范围、预留地址和未声明配置不能借由空默认值容忍获得准入。"""
    binding = synthetic_knowledge_query_binding()
    runner = QueryNetworkRunner(binding)
    network = runner.networks[next(iter(binding["networks"]))]
    network["IPAM"]["Config"][0][field] = value
    with pytest.raises(ValueError, match="knowledge_query_network_contract_invalid"):
        query_host._network_documents(binding, runner)


@pytest.mark.parametrize("bad_shape", ["settings", "allocation", "members", "address", "network_id", "member_address"])
def test_bad_network_shapes_raise_known_value_error(bad_shape: str) -> None:
    binding = synthetic_knowledge_query_binding()
    runner = QueryNetworkRunner(binding)
    name = next(iter(binding["networks"]))
    attachment = runner.document["NetworkSettings"]["Networks"][name]
    if bad_shape == "settings":
        runner.document["NetworkSettings"] = None
    elif bad_shape == "allocation":
        attachment["IPAMConfig"] = None
    elif bad_shape == "members":
        runner.networks[name]["Containers"] = None
    elif bad_shape == "address":
        attachment["IPAddress"] = []
    elif bad_shape == "network_id":
        attachment["NetworkID"] = {}
    else:
        runner.networks[name]["Containers"][runner.container_id]["IPv4Address"] = None
    with pytest.raises(DeploymentControlError):
        query_host.verify_query_container_networks(binding, runner.document, runner, candidate=True, running=True,
                                                  expected_ai_attachment=runner.ai)
    if bad_shape in {"members", "member_address"}:
        with pytest.raises(DeploymentControlError):
            query_host.require_query_network_slot(binding, runner, candidate=True)


def test_unknown_start_resumes_only_same_frozen_backend() -> None:
    binding = synthetic_knowledge_query_binding()
    runner = QueryNetworkRunner(binding)
    owner = query_host.query_slot_owner_container_id(
        binding, runner, [runner.container_id], expected_image_id=runner.document["Image"],
        expected_labels=runner.labels, candidate=True, expected_ai_attachment=runner.ai,
    )
    assert owner == runner.container_id
    query_host.require_query_network_slot(binding, runner, candidate=True, owner_container_id=owner)
    with pytest.raises(DeploymentControlError):
        query_host.require_query_network_slot(binding, runner, candidate=True)
    runner.document["Config"]["Labels"]["com.docker.compose.project.config_files"] = "/different.yml"
    with pytest.raises(DeploymentControlError):
        query_host.query_slot_owner_container_id(
            binding, runner, [runner.container_id], expected_image_id=runner.document["Image"],
            expected_labels=runner.labels, candidate=True, expected_ai_attachment=runner.ai,
        )


def test_production_network_capture_uses_registered_physical_names() -> None:
    """正式后端的两个实例专属 KB 附件核验后，才提取可回退的唯一 AI 网络。"""
    resources = KnowledgeInstanceResourcesV1.create(
        instance_id="production", endpoint_profile="production", source_commit="a" * 40, operator_gid=10102,
    )
    binding = synthetic_knowledge_query_binding(resources)
    runner = QueryNetworkRunner(binding, candidate=False)
    assert control_runtime_evidence._container_network_attachment(
        container_id=runner.container_id, expected_address=ipaddress.IPv4Address(runner.ai[1]),
        expected_status=_StableContainerStatus.RUNNING, runner=runner, knowledge_binding=binding,
    ) == (runner.ai[0], "c" * 64)
    attachments = runner.document["NetworkSettings"]["Networks"]
    attachments["foreign"] = dict(attachments[runner.ai[0]])
    with pytest.raises(DeploymentControlError):
        control_runtime_evidence._container_network_attachment(
            container_id=runner.container_id, expected_address=ipaddress.IPv4Address(runner.ai[1]),
            expected_status=_StableContainerStatus.RUNNING, runner=runner, knowledge_binding=binding,
        )


def test_replaced_network_or_unrelated_third_attachment_is_rejected() -> None:
    binding = synthetic_knowledge_query_binding()
    runner = QueryNetworkRunner(binding)
    name = next(iter(binding["networks"]))
    original = runner.networks[name]["Id"]
    runner.networks[name]["Id"] = "f" * 64
    with pytest.raises(DeploymentControlError):
        query_host.require_query_network_slot(binding, runner, candidate=True, owner_container_id=runner.container_id)
    runner.networks[name]["Id"] = original
    networks = runner.document["NetworkSettings"]["Networks"]
    networks["foreign"] = networks.pop(runner.ai[0])
    with pytest.raises(DeploymentControlError):
        query_host.verify_query_container_networks(binding, runner.document, runner, candidate=True, running=True,
                                                  expected_ai_attachment=runner.ai)


def test_cleanup_proves_removed_ids_without_rejecting_next_legal_candidate() -> None:
    binding = synthetic_knowledge_query_binding()
    runner = QueryNetworkRunner(binding)
    removed = "d" * 64
    query_host.require_query_network_containers_absent(binding, runner, [removed])
    with pytest.raises(DeploymentControlError):
        query_host.require_query_network_containers_absent(binding, runner, [runner.container_id])


@pytest.mark.parametrize("error_type", (
    OSError, ValueError, KnowledgeContractBaselineError, PostgresCredentialError,
))
def test_expected_query_evidence_errors_are_diagnostic_and_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error_type: type[Exception],
) -> None:
    """公开宿主入口仅转换预期材料失败，固定诊断不带原异常中的路径或凭据。"""
    def fail_read(*_args: object, **_kwargs: object) -> bytes:
        raise error_type("private-credential-and-host-path")

    monkeypatch.setattr(trusted_path, "read_trusted_root_regular_v1", fail_read)
    with pytest.raises(DeploymentControlError) as captured:
        query_host.load_release_query_binding(DeploymentReleaseLayout(tmp_path))
    assert captured.value.diagnostics[0].code == "KNOWLEDGE_QUERY_EVIDENCE_INVALID"
    assert "private-credential-and-host-path" not in str(captured.value.diagnostics)


@pytest.mark.parametrize("error", (RuntimeError("unknown-program-failure"), asyncio.CancelledError()))
def test_unknown_query_failure_and_cancellation_propagate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: BaseException,
) -> None:
    def fail_read(*_args: object, **_kwargs: object) -> bytes:
        raise error

    monkeypatch.setattr(trusted_path, "read_trusted_root_regular_v1", fail_read)
    with pytest.raises(type(error)) as captured:
        query_host.load_release_query_binding(DeploymentReleaseLayout(tmp_path))
    assert captured.value is error


def test_qdrant_secret_uses_consumer_byte_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    candidate = {"fixed_policies": {
        "deployment": {"services": {"backend": {"file_secret_ids": list(KNOWLEDGE_QUERY_SECRET_NAMES)}}},
        "secret_files": {"entries": {
            name: {"storage_class": "host_static", "host_path": "/etc/lyraflock-kb/secrets/" + name,
                   "container_path": "/run/secrets/" + name, "host_mode": "0400", "container_mode": "0400",
                   "consumers": ["backend"], "format_code": ("postgres_connection_file" if index == 0
                       else "qdrant_api_key_utf8_single_line"), "binding": {"role_id": "kb_query_reader"}}
            for index, name in enumerate(KNOWLEDGE_QUERY_SECRET_NAMES)
        }},
    }}
    observed: list[int] = []
    length = 8192

    def read(path: Path, *, maximum_bytes: int, **_kwargs: Any) -> bytes:
        observed.append(maximum_bytes)
        if path.name == KNOWLEDGE_QUERY_SECRET_NAMES[0]:
            return b"{}"
        if length > maximum_bytes:
            raise OSError("bounded_secret")
        return b"a" * length

    monkeypatch.setattr(installation, "read_trusted_root_regular_v1", read)
    monkeypatch.setattr(installation, "_decode_connection_file", lambda *_args, **_kwargs: None)
    paths = DeploymentPathsV1()
    assert len(installation.read_query_secret_sources_v1(paths, candidate)[KNOWLEDGE_QUERY_SECRET_NAMES[1]]) == 8192
    assert observed == [65536, 8192]
    length = 8193
    with pytest.raises(OSError, match="bounded_secret"):
        installation.read_query_secret_sources_v1(paths, candidate)


@pytest.fixture
def posix_parent(monkeypatch: pytest.MonkeyPatch) -> None:
    """替换已由其他测试覆盖的祖先信任端口，叶子所有读写及 ACL 使用实际内核。"""
    if os.name != "posix" or os.geteuid() != 0:
        pytest.skip("需要 POSIX root 叶子身份")

    @contextmanager
    def parent(path: Path, **_kwargs: Any) -> Iterator[tuple[Any, str]]:
        descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            yield SimpleNamespace(descriptor=descriptor), path.name
        finally:
            os.close(descriptor)

    monkeypatch.setattr(installation, "open_trusted_root_parent_v1", parent)
    monkeypatch.setattr(query_host, "open_trusted_root_parent_v1", parent)


@pytest.mark.requires_root
def test_source_directory_growth_is_allowed_but_acl_change_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, posix_parent: None,
) -> None:
    directory = tmp_path / "records"
    directory.mkdir(mode=0o750)
    acl = _reader_acl_bytes_v1(0o750, 1, reader_uids=(10001, 10030))
    os.setxattr(directory, "system.posix_acl_access", acl)
    paths = DeploymentPathsV1()
    before = installation._source_fact(directory, paths, directory=True, mode=0o750, expected_acl=acl)
    (directory / "new-record").write_bytes(b"growth")
    assert installation._source_fact(directory, paths, directory=True, mode=0o750, expected_acl=acl) == before
    calls = 0

    def changed(descriptor: int) -> bytes | None:
        nonlocal calls
        calls += 1
        if calls == 2:
            os.setxattr(descriptor, "system.posix_acl_access",
                        _reader_acl_bytes_v1(0o750, 1, reader_uids=(10001, 10031)))
        return read_posix_access_acl_v1(descriptor)

    monkeypatch.setattr(installation, "read_posix_access_acl_v1", changed)
    with pytest.raises(ValueError, match="source_changed"):
        installation._source_fact(directory, paths, directory=True, mode=0o750, expected_acl=acl)


@pytest.mark.requires_root
def test_query_files_can_be_restored_without_replacing_directories_or_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, posix_parent: None,
) -> None:
    """真实原子还原可产生新文件 inode；内容变化和目录换绑仍阻断发布恢复。"""
    source = tmp_path / "manifest"
    source.write_bytes(b"original")
    source.chmod(0o444)
    directory = tmp_path / "records"
    directory.mkdir()
    directory.chmod(0o750)
    paths = DeploymentPathsV1()

    def capture(_paths: DeploymentPathsV1) -> tuple[dict[str, Any], dict[str, Any]]:
        return {"mounts": {
            "manifest": installation._source_fact(source, paths, mode=0o444, maximum=1024),
            "records": installation._source_fact(directory, paths, directory=True, mode=0o750),
        }}, {}

    monkeypatch.setattr(installation, "_capture_query_mount_inputs", capture)
    frozen, _ = capture(paths)
    restored = tmp_path / "restored"
    restored.write_bytes(b"original")
    restored.chmod(0o444)
    restored.replace(source)
    assert source.stat().st_ino != frozen["mounts"]["manifest"]["inode"]
    installation.verify_frozen_query_reader_inputs_v1(paths, frozen)
    source.write_bytes(b"modified")
    with pytest.raises(ValueError, match="frozen_inputs_changed"):
        installation.verify_frozen_query_reader_inputs_v1(paths, frozen)
    source.write_bytes(b"original")
    directory.rename(tmp_path / "original-records")
    directory.mkdir()
    directory.chmod(0o750)
    with pytest.raises(ValueError, match="frozen_inputs_changed"):
        installation.verify_frozen_query_reader_inputs_v1(paths, frozen)


@pytest.mark.requires_root
def test_frozen_secret_copy_rejects_damage_without_reading_live_secret(
    tmp_path: Path, posix_parent: None,
) -> None:
    binding = synthetic_knowledge_query_binding()
    release = DeploymentReleaseLayout(tmp_path)
    release.knowledge_query_secret_root.mkdir(parents=True, mode=0o700)
    for name in KNOWLEDGE_QUERY_SECRET_NAMES:
        copy_path = release.knowledge_query_secret_root / name
        copy_path.write_bytes(name.encode())
        os.chown(copy_path, 10001, 10001)
        copy_path.chmod(0o400)
    query_host.verify_query_secret_copies(binding, release)
    copy_path = release.knowledge_query_secret_root / KNOWLEDGE_QUERY_SECRET_NAMES[1]
    copy_path.write_bytes(b"damaged")
    with pytest.raises(DeploymentControlError):
        query_host.verify_query_secret_copies(binding, release)


@pytest.mark.requires_root
def test_current_hba_rejects_old_policy_links_and_short_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, posix_parent: None,
) -> None:
    postgres = tmp_path / "postgres"
    postgres.mkdir(mode=0o700)
    os.chown(postgres, 999, 999)
    endpoints = KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION)
    hba = postgres / "pg_hba.conf"
    expected = postgres_hba_policy_bytes_v1(endpoints)
    hba.write_bytes(expected)
    os.chown(hba, 999, 999)
    hba.chmod(0o600)
    paths = DeploymentPathsV1()
    monkeypatch.setattr(DeploymentPathsV1, "host_path", lambda _self, _path: tmp_path)
    monkeypatch.setattr(DeploymentPathsV1, "service_endpoints", property(lambda _self: endpoints))
    installation._require_query_postgres_access(paths)
    os.link(hba, postgres / "extra-link")
    with pytest.raises(ValueError):
        installation._require_query_postgres_access(paths)
    (postgres / "extra-link").unlink()
    hba.write_bytes(expected + b"unexpected tail")
    real_read = os.read
    monkeypatch.setattr(os, "read", lambda descriptor, size: real_read(descriptor, len(expected)))
    with pytest.raises(ValueError):
        installation._require_query_postgres_access(paths)
