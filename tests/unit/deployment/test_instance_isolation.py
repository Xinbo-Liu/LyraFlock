"""实例根、冻结材料、命令归属和跨实例重定向的行为验证。"""

from __future__ import annotations

import argparse
import functools
import json
import os
import stat
import subprocess
import sys
from collections import Counter
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import Any

import pytest

from agent_contracts.deployment.configuration import DEPLOYMENT_PROFILE_SCHEMA
from agent_contracts.deployment.container import DEPLOYMENT_IMAGE_SPECS
from agent_contracts.deployment.instance import DEPLOYMENT_INSTANCE_BINDING_SCHEMA, DeploymentInstanceIdentity
from agent_contracts.deployment.layout import DeploymentLayout
from agent_contracts.deployment.package import DeploymentPackage, PackageFile, PackageManagement, image_archive_path
from agent_contracts.deployment.python_runtime import isolated_python_environment
from agent_contracts.deployment.release import (
    DEPLOYMENT_IDENTITY_POLICY,
    DEPLOYMENT_RELEASE_INPUT_SPECS,
    deployment_file_tree_digest,
)
from agent_contracts.release_identity import APPLICATION_VERSION
from agent_contracts.runtime_topology import RuntimeTopologyContract
from deploy import bounded_subprocess, cli_commands, instance_entry
from deploy.bounded_subprocess import run_bounded_process
from deploy.control_plane import state_store
from deploy.control_plane.contracts import (
    DEPLOYMENT_CONFIRMATION_ENVIRONMENT,
    PACKAGE_PLAN_SCHEMA,
    PLAN_SCHEMA,
    RUN_SCHEMA,
    SUPPORTED_PLAN_SCHEMAS,
    DeploymentControlError,
)
from deploy.control_plane.instance import instance_materials, project_instance
from deploy.control_plane.local_io import load_json_file, render_env, sha256_bytes
from deploy.control_plane.planning import load_release_runtime_policy, release_input_path
from deploy.control_plane.state_store import INDEX_SCHEMA, RELEASE_SNAPSHOT_SCHEMA
from deploy.json_contract import canonical_json_bytes
from deploy.operator_control import require_bound_instance_target
from scripts.common.deployment_package import package_file_identity, package_snapshot_digest
from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.common.stable_file_input import StableFileReader, consume_stable_regular_file
from scripts.operations.edge_security import install
from scripts.operations.edge_security.runtime import (
    EdgeRuntimePolicyDocument,
    EdgeSecurityError,
    parse_edge_runtime_policy_document,
)
from tests.unit.deployment.support import isolated_knowledge_query_host as isolated_knowledge_query_host
from tests.unit.deployment.support import profile_values, synthetic_knowledge_query_binding


def _project_installed_owner(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    owner: tuple[int, int],
) -> None:
    """在非特权临时目录模拟 root 安装执行者与指定文件身份，其余文件事实保持真实。"""

    if sys.platform != "linux":
        return
    original_stat = Path.stat
    original_fstat = os.fstat
    root_parts = root.parts
    attribute_names = tuple(
        name for name in dir(os.stat_result)
        if name.startswith("st_") and name not in {"st_uid", "st_gid"}
    )

    def project(metadata: os.stat_result) -> os.stat_result:
        """只替换 uid/gid，保留 inode、权限、链接数和纳秒时间供真实稳定读取校验。"""

        fields = list(metadata)
        fields[stat.ST_UID], fields[stat.ST_GID] = owner
        attributes = {name: getattr(metadata, name) for name in attribute_names}
        return os.stat_result(fields, attributes)

    def installed_stat(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        """仅投影本例安装根内的路径，包括事务创建后原子替换的临时文件。"""

        metadata = original_stat(path, follow_symlinks=follow_symlinks)
        return project(metadata) if path.parts[:len(root_parts)] == root_parts else metadata

    def installed_fstat(descriptor: int) -> os.stat_result:
        """从 Linux 句柄路径限定同一安装根，避免路径和句柄得到不同所有者。"""

        metadata = original_fstat(descriptor)
        path = Path(os.readlink(f"/proc/self/fd/{descriptor}"))
        return project(metadata) if path.parts[:len(root_parts)] == root_parts else metadata

    monkeypatch.setattr(Path, "stat", installed_stat)
    monkeypatch.setattr(os, "fstat", installed_fstat)
    # 安装身份投影必须包含执行者；否则文件显示 root 所有，真实非 root 测试进程却无法通过原子写入检查。
    monkeypatch.setattr(os, "geteuid", lambda: 0)


_REGISTERED_TEST_PYTHON = (PurePosixPath("/fixture/registered-python") if os.name == "nt"
                           else PurePosixPath(Path(sys.executable).resolve().as_posix()))


def _use_registered_test_python(monkeypatch: pytest.MonkeyPatch) -> None:
    """以当前测试解释器执行真实子进程，其余解释器路径仍按宿主规则核验。"""

    original_python_path = bounded_subprocess._registered_python_path

    def fixture_python_path(executable: bounded_subprocess.RegisteredPythonExecutable) -> str:
        # 入口归属与输出边界使用当前解释器，不依赖运行测试的宿主安装所有者。
        if str(executable) == _REGISTERED_TEST_PYTHON.as_posix():
            return str(Path(sys.executable).resolve())
        return original_python_path(executable)

    monkeypatch.setattr(bounded_subprocess, "_registered_python_path", fixture_python_path)


def _write(path: Path, content: bytes, mode: int = 0o600) -> None:
    """只物化本例的完整身份文件。"""

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    path.chmod(mode)


def _projection(
    root: Path, name: str, subnet: str,
) -> tuple[dict[str, Any], EdgeRuntimePolicyDocument, RuntimeTopologyContract]:
    """复用真实模板生成本例实例投影。"""

    profile = profile_values(root)
    profile.update(DEPLOYMENT_ROOT=str(root), DEPLOY_COMMAND_NAME=name, DEPLOY_NETWORK_CIDR=subnet)
    return project_instance(
        profile,
        load_release_runtime_policy(REPOSITORY_ROOT),
        load_json_file(
            release_input_path(REPOSITORY_ROOT, "runtime_topology_digest"),
            label="topology",
        ),
    )


@functools.cache
def _release_sources() -> dict[str, bytes]:
    """冻结入口实际加载的源码和机器输入，避免每个归属用例反复校验无关宿主工具。

    依赖从未修改的仓库入口在隔离解释器内取得；各例仍独立物化并校验完整冻结快照，
    后续对入口、依赖或清单的篡改不会被缓存或省略。
    """

    inputs = {spec.relative_path for spec in DEPLOYMENT_RELEASE_INPUT_SPECS}
    program = (
        "import json, runpy, sys\n"
        "from pathlib import Path\n"
        "root = Path(sys.argv[1])\n"
        "sys.path[:0] = [str(root / 'src'), str(root)]\n"
        "runpy.run_path(str(root / 'deploy/instance_entry.py'))\n"
        "paths = {Path(module.__file__).resolve() for module in tuple(sys.modules.values()) "
        "if getattr(module, '__file__', None)}\n"
        "print(json.dumps(sorted(path.relative_to(root).as_posix() for path in paths "
        "if path.is_relative_to(root))))\n"
    )
    discovered = subprocess.run(
        (sys.executable, "-IBS", "-c", program, str(REPOSITORY_ROOT)),
        capture_output=True, text=True, encoding="utf-8", check=True, timeout=5,
        env=isolated_python_environment(),
    )
    inputs.update(json.loads(discovered.stdout))
    inputs.update(("deploy/instance_entry.py", "deploy/deploy.py"))
    return {relative: (REPOSITORY_ROOT / relative).read_bytes() for relative in sorted(inputs)}


def _registered_release(
    layout: DeploymentLayout,
    release_id: str,
    command_name: str,
    *,
    template_suffix: bytes,
    package_input: bool = False,
) -> EdgeRuntimePolicyDocument:
    """登记生成器完整材料、真实摘要与实例投影；模板后缀模拟不同发布版本的合法字节差异。"""

    release = layout.release_layout(release_id)
    binding, _, _ = _projection(layout.root, command_name, "172.29.44.0/24")
    sources = dict(_release_sources())
    sources["deploy/instance_entry.py"] += (
        "\n_original_renderer = render_instance_launcher\n"
        "def render_instance_launcher(**arguments):\n"
        f"    return _original_renderer(**arguments) + {template_suffix!r}\n"
    ).encode()
    for relative, content in sources.items():
        _write(release.root / relative, content)
    for path, content in instance_materials(binding, release).items():
        _write(path, content)
    profile = render_env({
        "DEPLOYMENT_PROFILE_SCHEMA": DEPLOYMENT_PROFILE_SCHEMA,
        "DEPLOYMENT_ROOT": layout.root.as_posix(),
        "DEPLOY_COMMAND_NAME": command_name,
        "DEPLOY_NETWORK_CIDR": "172.29.44.0/24",
    })
    _write(release.profile_snapshot, profile)
    _write(release.resolved_environment, b"PROFILE=resolved\n")
    from deploy.control_plane.knowledge_query import materialize_knowledge_query
    materialize_knowledge_query(synthetic_knowledge_query_binding(), release)
    files = {relative: sha256_bytes(content) for relative, content in sources.items()}
    source_identity = {"commit": "a" * 40, "tree_digest": deployment_file_tree_digest(sorted(files.items()))}
    package = None
    if package_input:
        # 本例只证明管理读取范围；随包工具和镜像是静态载荷，生成器仍使用原登记测试解释器。
        payloads = {"management/python": b"python fixture", "management/uv": b"uv fixture",
                    **{image_archive_path(spec.role): spec.role.encode() for spec in DEPLOYMENT_IMAGE_SPECS}}
        sources.update(payloads)
        for relative, content in payloads.items():
            _write(release.root / relative, content)
        for relative in sources:
            (release.root / relative).chmod(0o755 if relative.startswith("management/") else 0o644)
        package = DeploymentPackage(
            APPLICATION_VERSION, {**source_identity, "commit_time": "2026-11-08T00:00:00Z"},
            {"os": "linux", "architecture": "amd64", "runtime_mode": "container"},
            ("toolchain/python", "toolchain/uv"),
            tuple(PackageFile(path, sha256_bytes(content), len(content), path.startswith("management/"))
                  for path, content in sorted(sources.items())),
            PackageManagement("management/python", "management/uv", "deploy/deploy.py", "3.12.10", "0.13.7",
                              tuple(sorted(SUPPORTED_PLAN_SCHEMAS)), (RUN_SCHEMA,),
                              (DEPLOYMENT_INSTANCE_BINDING_SCHEMA,)),
            "c" * 64, {spec.role: {
                "reference": "registry.example/project@sha256:" + "d" * 64,
                "image_id": "sha256:" + "e" * 64, "archive": image_archive_path(spec.role),
            } for spec in DEPLOYMENT_IMAGE_SPECS}, (),
        )
        sources["deploy/package.json"] = package.canonical_bytes()
        _write(release.root / "deploy/package.json", sources["deploy/package.json"], 0o644)
        files = {relative: sha256_bytes(content) for relative, content in sources.items()}
    _write(release.snapshot_manifest, canonical_json_bytes({
        "schema": RELEASE_SNAPSHOT_SCHEMA, **source_identity, "files": files,
        "tree_digest": package_snapshot_digest(package) if package is not None else source_identity["tree_digest"],
    }) + b"\n")
    interpreter = _REGISTERED_TEST_PYTHON
    body: dict[str, Any] = {
        "schema": PLAN_SCHEMA,
        "source": source_identity,
        "release": {"release_id": release_id, "candidate_ref": "candidate-" + release_id},
        "instance": {key: binding[key] for key in ("instance_id", "command_name", "network_cidr")},
        "inputs": {
            **{spec.digest_key: sha256_bytes(sources[spec.relative_path])
               for spec in DEPLOYMENT_RELEASE_INPUT_SPECS},
            "instance_binding_digest": sha256_bytes(canonical_json_bytes(binding) + b"\n"),
            "protected_instances_digest": "2" * 64,
            "profile_digest": sha256_bytes(profile),
            "knowledge_query_binding_digest": sha256_bytes(release.knowledge_query_binding.read_bytes()),
            "knowledge_query_compose_digest": sha256_bytes(release.knowledge_compose.read_bytes()),
        },
    }
    if package is not None:
        body.update({
            "schema": PACKAGE_PLAN_SCHEMA,
            "package": {"description_sha256": package.description_digest, "payload_digest": package.payload_digest,
                        "snapshot_digest": package_snapshot_digest(package)},
            "build": {"build_time": package.source["commit_time"], "recipe_digest": package.recipe_digest,
                      "prebuilt": {role: dict(image) for role, image in package.images.items()}},
        })
        body["inputs"]["package_description_digest"] = package.description_digest
    plan_id = sha256_bytes(canonical_json_bytes(body))[:32]
    index: dict[str, Any] = (
        load_json_file(layout.deployment_index_file, label="index")
        if layout.deployment_index_file.exists() else {"schema": INDEX_SCHEMA, "deployments": {}}
    )
    index["deployments"][plan_id] = body["release"]
    documents = {
        layout.plan_file(plan_id): {**body, "plan_id": plan_id},
        layout.run_file(plan_id): {
            "schema": RUN_SCHEMA,
            "plan_id": plan_id,
            "status": "promoted",
            "phase_evidence": {
                "host_preflight_passed": {
                    "python_executable_digest": sha256_bytes(interpreter.as_posix().encode()),
                }
            },
        },
        layout.deployment_index_file: index,
    }
    for path, value in documents.items():
        _write(path, canonical_json_bytes(value) + b"\n")
    return parse_edge_runtime_policy_document(binding["runtime_policy"])


def _installed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    owner: tuple[int, int] = (0, 0),
    package_input: bool = False,
) -> tuple[DeploymentLayout, Path, bytes]:
    """构造完整冻结材料和旧模板双入口，保留真实入口归属检查与生成子进程。"""

    _project_installed_owner(tmp_path, monkeypatch, owner=owner)
    _use_registered_test_python(monkeypatch)
    layout = DeploymentLayout(tmp_path / "instance-a")
    suffix = b"# frozen launcher version a\n"
    _registered_release(layout, "release-a", "lyfk-a", template_suffix=suffix, package_input=package_input)
    release = layout.release_layout("release-a")
    _write(layout.active_release_pointer, (release.root.as_posix() + "\n").encode())
    monkeypatch.setattr(instance_entry, "host_entry_path", lambda name: tmp_path / "host-bin" / name)
    content = instance_entry.render_instance_launcher(
        deployment_root=layout.root,
        release_root=release.root,
        operator_source=release.root / "deploy/deploy.py",
        python_executable=_REGISTERED_TEST_PYTHON,
        command_name="lyfk-a",
    ) + suffix
    host = instance_entry.host_entry_path("lyfk-a")
    _write(host, content, 0o755)
    _write(layout.operator_entry("lyfk-a"), content, 0o755)
    return layout, host, content


def test_instance_projection_freezes_disjoint_resources_without_editing_templates(tmp_path: Path) -> None:
    """实例身份由部署根决定；换根后控制材料、unit、ACL 和网络独立。"""

    policy_source = (REPOSITORY_ROOT / "deploy/runtime-policy.json").read_bytes()
    first, policy_a, topology_a = _projection(tmp_path / "a", "lyfk-a", "172.29.44.0/24")
    renamed, _, _ = _projection(tmp_path / "a", "lyfk-renamed", "172.29.44.0/24")
    second, policy_b, topology_b = _projection(tmp_path / "b", "lyfk-b", "172.29.45.0/24")
    assert first["instance_id"] == renamed["instance_id"] != second["instance_id"]
    assert set(policy_a.policy.systemd.managed_file_targets).isdisjoint(policy_b.policy.systemd.managed_file_targets)
    assert set(policy_a.policy.systemd.unit_names).isdisjoint(policy_b.policy.systemd.unit_names)
    assert policy_a.policy.acl.managed_chain != policy_b.policy.acl.managed_chain
    assert not topology_a.network_subnet.overlaps(topology_b.network_subnet)
    assert str(topology_a.gateway_ipv4_address) == "172.29.44.10"
    assert str(topology_b.backend_ipv4_address) == "172.29.45.20"
    assert (REPOSITORY_ROOT / "deploy/runtime-policy.json").read_bytes() == policy_source
    # 清理操作删除 tag，即使底层内容相同，两个实例也不能共享可删除的引用。
    tags = [
        DEPLOYMENT_IDENTITY_POLICY.image_tag("a" * 40, "b" * 64, instance_id=value["instance_id"])
        for value in (first, renamed, second)
    ]
    assert tags[0] == tags[1] != tags[2]
    assert all(len(tag) <= 128 for tag in tags)


@pytest.mark.parametrize("missing", ("binding", "all"))
def test_instance_material_loss_never_selects_legacy_templates(tmp_path: Path, missing: str) -> None:
    """当前 Profile 已声明实例合同，生成材料丢失不能静默退回源码单例模板。"""

    layout = DeploymentLayout(tmp_path / "deployment")
    release = layout.release_layout("release-a")
    binding, _, _ = _projection(layout.root, "lyfk-a", "172.29.44.0/24")
    for path, content in instance_materials(binding, release).items():
        _write(path, content)
    _write(release.profile_snapshot, (
        f"DEPLOYMENT_PROFILE_SCHEMA={DEPLOYMENT_PROFILE_SCHEMA}\n"
        f"DEPLOYMENT_ROOT={layout.root.as_posix()}\n"
        "DEPLOY_COMMAND_NAME=lyfk-a\nDEPLOY_NETWORK_CIDR=172.29.44.0/24\n"
    ).encode())
    assert release_input_path(release.root, "runtime_policy_digest") == release.instance_runtime_policy
    assert release_input_path(release.root, "runtime_topology_digest") == release.instance_runtime_topology
    for path in release.instance_generated_files if missing == "all" else (release.instance_binding,):
        path.unlink()
    with pytest.raises(DeploymentControlError) as error:
        release_input_path(release.root, "runtime_policy_digest")
    assert error.value.diagnostics[0].code == "INSTANCE_BINDING_DRIFT"


@pytest.mark.parametrize("schema", ("lyraflockDeploymentProfile/v1", "lyraflockDeploymentProfile/v2"))
def test_profile_schema_mismatch_cannot_select_source_templates(tmp_path: Path, schema: str) -> None:
    """冻结 Profile 版本不受支持时，缺少实例材料也不能退回源码策略。"""
    release = DeploymentLayout(tmp_path / "deployment").release_layout("release-a")
    frozen_profile = f"DEPLOYMENT_PROFILE_SCHEMA={schema}\n".encode()
    _write(release.profile_snapshot, frozen_profile)
    with pytest.raises(DeploymentControlError) as error:
        release_input_path(release.root, "runtime_policy_digest")
    assert error.value.diagnostics[0].code == "INSTANCE_BINDING_DRIFT"
    assert release.profile_snapshot.read_bytes() == frozen_profile


def test_instance_projection_drift_is_rejected_before_policy_selection(tmp_path: Path) -> None:
    """绑定仍在也不能接受与其不同的实际策略字节。"""

    layout = DeploymentLayout(tmp_path / "deployment")
    release = layout.release_layout("release-a")
    binding, _, _ = _projection(layout.root, "lyfk-a", "172.29.44.0/24")
    for path, content in instance_materials(binding, release).items():
        _write(path, content)
    _write(release.instance_runtime_policy, (REPOSITORY_ROOT / "deploy/runtime-policy.json").read_bytes())
    with pytest.raises(DeploymentControlError) as error:
        release_input_path(release.root, "runtime_policy_digest")
    assert error.value.diagnostics[0].code == "INSTANCE_BINDING_DRIFT"


@pytest.mark.usefixtures("isolated_knowledge_query_host")
def test_entry_ownership_requires_original_binding_and_never_executes_occupants(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同实例可升级，其他根或正文伪造均拒绝；查询不返回宿主路径。"""

    layout, host, original = _installed(tmp_path, monkeypatch)
    owner = DeploymentInstanceIdentity(layout.root)
    other = DeploymentInstanceIdentity(tmp_path / "instance-b")
    inspect_entry = instance_entry.inspect_entry
    observed: dict[str, Any] = {}

    def inspect(identity: DeploymentInstanceIdentity, command_name: str) -> dict[str, Any]:
        """记录准入实际取得的归属文档，每种入口状态只执行一次完整验证。"""
        nonlocal observed
        observed = inspect_entry(identity, command_name)
        return observed

    monkeypatch.setattr(instance_entry, "inspect_entry", inspect)
    instance_entry.require_entry_available(owner, "lyfk-a")
    assert observed["ownership"] == "owned"
    with pytest.raises(DeploymentControlError):
        instance_entry.require_entry_available(other, "lyfk-a")
    assert observed["ownership"] == "other_instance"
    host.write_bytes(original + b"raise RuntimeError('must never execute')\n")
    with pytest.raises(DeploymentControlError):
        instance_entry.require_entry_available(owner, "lyfk-a")
    assert observed["ownership"] == "unknown"
    instance_entry.require_entry_available(other, "unused")
    assert observed["ownership"] == "free"
    assert str(tmp_path) not in canonical_json_bytes(observed).decode()


@pytest.mark.platform_linux
@pytest.mark.skipif(sys.platform != "linux", reason="已安装薄入口依赖 POSIX execve 和固定环境，在 Linux 真实执行")
@pytest.mark.parametrize("confirmation,operation_id", (
    (None, "--deployment-root"), ("PRUNE_BACKUPS_" + "a" * 64, "--bound-deployment-root"),
))
def test_installed_launcher_preserves_only_explicit_confirmation(
    tmp_path: Path, confirmation: str | None, operation_id: str,
) -> None:
    """实际执行薄入口，只允许登记确认词进入固定子进程环境，参数与实例绑定保持完整。"""

    layout = DeploymentLayout(tmp_path / "实例 根")
    release = layout.release_layout("release-a")
    operator = release.root / "deploy/deploy.py"
    _write(operator, (
        b"import json, os, sys\n"
        b"print(json.dumps({'environment': dict(os.environ), 'arguments': sys.argv[1:]}))\n"
    ))
    launcher = layout.operator_entry("lyfk-a")
    executable = tmp_path.joinpath(*("解释器 路径" for _ in range(8))) / "python3.12"
    executable.parent.mkdir(parents=True)
    executable.symlink_to(Path(sys.executable).resolve())
    _write(launcher, instance_entry.render_instance_launcher(
        deployment_root=layout.root,
        release_root=release.root,
        operator_source=operator,
        python_executable=PurePosixPath(executable.as_posix()),
        command_name="lyfk-a",
    ), 0o755)
    environment = {"UNRELATED_SECRET": "not forwarded", "PYTHONPATH": str(tmp_path / "untrusted")}
    if confirmation is not None:
        environment[DEPLOYMENT_CONFIRMATION_ENVIRONMENT] = confirmation
    arguments = ("plugins", "operation", "--", operation_id)
    completed = subprocess.run(
        (str(launcher), *arguments),
        env=environment, capture_output=True, text=True, check=True, timeout=5,
    )
    expected = isolated_python_environment(import_root=release.root, include_utf8_locale=True)
    if confirmation is not None:
        expected[DEPLOYMENT_CONFIRMATION_ENVIRONMENT] = confirmation
    received = json.loads(completed.stdout)
    assert received == {
        "environment": expected,
        "arguments": ["--operator", "--bound-deployment-root", str(layout.root), *arguments],
    }
    parsed = cli_commands.build_operator_parser("lyfk-a").parse_args(received["arguments"][1:])
    assert parsed.bound_deployment_root == layout.root and parsed.operation_id == operation_id
    other_root = str(tmp_path / "other")
    override = (operation_id, other_root) if confirmation is None else (f"{operation_id}={other_root}",)
    rejected = subprocess.run(
        (str(launcher), *override, *arguments),
        env=environment, capture_output=True, text=True, check=False, timeout=5,
    )
    assert rejected.returncode == 2 and rejected.stdout == ""
    assert "已安装入口固定绑定自身部署根" in rejected.stderr


@pytest.mark.parametrize("when", ("before", "during", "entry"))
@pytest.mark.usefixtures("isolated_knowledge_query_host")
def test_entry_requires_unchanged_complete_source_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str,
) -> None:
    """生成前拒绝源码漂移；生成期间的冻结材料或宿主入口变更也不能形成归属。"""

    layout, host, _ = _installed(tmp_path, monkeypatch)
    source = layout.release_layout("release-a").root / "src/agent_contracts/deployment/configuration.py"
    original = source.read_bytes()

    def render(*args: Any, **kwargs: Any) -> Any:
        assert when != "before", "漂移源码不得进入生成子进程"
        assert kwargs["env"] == isolated_python_environment()
        result = run_bounded_process(*args, **kwargs)
        if when == "entry":
            host.write_bytes(host.read_bytes() + b"\n# changed installed entry\n")
        else:
            source.write_bytes(original + b"\n# changed frozen material\n")
        return result

    monkeypatch.setattr(instance_entry, "run_bounded_process", render)
    if when == "before":
        source.write_bytes(original + b"\n# changed frozen material\n")
    assert (
        instance_entry.inspect_entry(DeploymentInstanceIdentity(layout.root), "lyfk-a")["ownership"]
        == "unknown"
    )


@pytest.mark.usefixtures("isolated_knowledge_query_host")
@pytest.mark.platform_linux
@pytest.mark.skipif(sys.platform != "linux", reason="包管理读取范围依赖 Linux 文件模式与冻结生成器")
def test_registered_package_entry_checks_management_without_reading_image_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实生成器前后仍验管理材料；镜像正文留给完整验收，大小与模式不得省略。"""

    layout, _host, expected = _installed(tmp_path, monkeypatch, package_input=True)
    release = layout.release_layout("release-a")
    index = load_json_file(layout.deployment_index_file, label="index")
    plan = load_json_file(layout.plan_file(next(iter(index["deployments"]))), label="plan")
    image_paths = {image["archive"] for image in plan["build"]["prebuilt"].values()}
    reads: Counter[str] = Counter()

    def count(path: Path, relative: str) -> PackageFile:
        result = package_file_identity(path, relative)
        reads[relative] += 1
        return result

    monkeypatch.setattr(state_store, "package_file_identity", count)

    def render() -> bytes:
        return instance_entry.render_registered_instance_launcher(
            release_root=release.root, python_executable=_REGISTERED_TEST_PYTHON,
        )

    assert render() == expected
    assert image_paths.isdisjoint(reads)
    assert reads["management/python"] == reads["deploy/instance_entry.py"] == 2
    image = release.root / sorted(image_paths)[0]
    raw = image.read_bytes()
    image.write_bytes(b"X" + raw[1:])
    assert render() == expected
    assert image_paths.isdisjoint(reads)
    with pytest.raises(DeploymentControlError) as complete:
        state_store.verify_registered_release(plan, release.root)
    assert complete.value.diagnostics[0].code == "RELEASE_SNAPSHOT_DRIFT"
    image.write_bytes(raw + b"extra")
    with pytest.raises(DeploymentControlError) as size:
        render()
    assert size.value.diagnostics[0].code == "RELEASE_PACKAGE_DRIFT"
    image.write_bytes(raw)
    image.chmod(0o755)
    with pytest.raises(DeploymentControlError) as mode:
        render()
    assert mode.value.diagnostics[0].code == "RELEASE_PACKAGE_DRIFT"
    image.chmod(0o644)
    python = release.root / "management/python"
    python.write_bytes(b"X" + python.read_bytes()[1:])
    with pytest.raises(DeploymentControlError) as management:
        render()
    assert management.value.diagnostics[0].code == "RELEASE_SNAPSHOT_DRIFT"


@pytest.mark.usefixtures("isolated_knowledge_query_host")
def test_registered_launcher_rejects_truncated_generator_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实子进程超出入口字节上限时，截断前缀不能成为可安装材料。"""

    _project_installed_owner(tmp_path, monkeypatch, owner=(0, 0))
    _use_registered_test_python(monkeypatch)
    layout = DeploymentLayout(tmp_path / "instance")
    _registered_release(layout, "release-a", "lyfk-a", template_suffix=b"x" * instance_entry._MAX_ENTRY_BYTES)
    with pytest.raises(ValueError, match="有界隔离"):
        instance_entry.render_registered_instance_launcher(
            release_root=layout.release_layout("release-a").root,
            python_executable=_REGISTERED_TEST_PYTHON,
        )


@pytest.mark.platform_linux
@pytest.mark.skipif(sys.platform != "linux", reason="需要 Linux 文件所有者语义")
def test_entry_metadata_belongs_to_open_file_during_parent_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """父目录临时换名不能用另一份安全入口的权限证明已打开文件。"""

    _project_installed_owner(tmp_path, monkeypatch, owner=(0, 0))
    parent, replacement, retained = (tmp_path / name for name in ("installed", "replacement", "retained"))
    entry = parent / "lyfk"
    _write(entry, b"installed entry\n", 0o4755)
    _write(replacement / entry.name, entry.read_bytes(), 0o755)
    original = entry.stat()

    def consume_with_replaced_parent(
        path: Path, *, max_bytes: int, allow_empty: bool, consumer: Callable[[StableFileReader], bytes],
    ) -> bytes:
        def read_open_file(reader: StableFileReader) -> bytes:
            parent.rename(retained)
            replacement.rename(parent)
            try:
                return consumer(reader)
            finally:
                parent.rename(replacement)
                retained.rename(parent)

        return consume_stable_regular_file(
            path, max_bytes=max_bytes, allow_empty=allow_empty, consumer=read_open_file,
        )

    monkeypatch.setattr(instance_entry, "consume_stable_regular_file", consume_with_replaced_parent)
    with pytest.raises(ValueError, match="root:root 0755"):
        instance_entry._read_entry(entry)
    assert os.path.samestat(original, entry.stat())
    assert entry.stat().st_ctime_ns == original.st_ctime_ns
    assert stat.S_IMODE(entry.stat().st_mode) == 0o4755


@pytest.mark.platform_linux
@pytest.mark.skipif(sys.platform != "linux", reason="需要 Linux 文件所有者语义")
@pytest.mark.parametrize(
    ("owner", "mode"),
    [((10001, 0), 0o755), ((0, 10001), 0o755), ((0, 0), 0o777), ((0, 0), 0o644),
     ((0, 0), 0o4755), ((0, 0), 0o2755), ((0, 0), 0o1755)],
    ids=("foreign-uid", "foreign-gid", "shared-writable", "not-executable", "setuid", "setgid", "sticky"),
)
def test_entry_rejects_untrusted_installation_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    owner: tuple[int, int],
    mode: int,
) -> None:
    """不可信属主或权限在解析入口身份、读取安装证据前拒绝。"""

    layout = DeploymentLayout(tmp_path / "instance-a")
    release = layout.release_layout("release-a")
    host = tmp_path / "host-bin" / "lyfk-a"
    _write(host, instance_entry.render_instance_launcher(
        deployment_root=layout.root,
        release_root=release.root,
        operator_source=release.root / "deploy/deploy.py",
        python_executable=_REGISTERED_TEST_PYTHON,
        command_name="lyfk-a",
    ), mode)
    _project_installed_owner(tmp_path, monkeypatch, owner=owner)
    monkeypatch.setattr(instance_entry, "host_entry_path", lambda name: tmp_path / "host-bin" / name)
    monkeypatch.setattr(instance_entry, "entry_metadata",
                        lambda _content: pytest.fail("不可信入口不得进入身份和安装证据读取"))
    with pytest.raises(ValueError, match="root:root 0755"):
        instance_entry.verify_entry_owner(host)
    assert (
        instance_entry.inspect_entry(DeploymentInstanceIdentity(layout.root), "lyfk-a")["ownership"]
        == "unknown"
    )


@pytest.mark.usefixtures("isolated_knowledge_query_host")
def test_entry_python_and_active_pointer_must_match_registered_installation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """双入口一起伪造解释器仍不能越过安装证据；跨根指针也不能证明归属。"""

    layout, host, original = _installed(tmp_path, monkeypatch)
    forged = original.replace(_REGISTERED_TEST_PYTHON.as_posix().encode(), b"/opt/lyraflock-fake/python")
    host.write_bytes(forged)
    layout.operator_entry("lyfk-a").write_bytes(forged)
    assert (
        instance_entry.inspect_entry(DeploymentInstanceIdentity(layout.root), "lyfk-a")["ownership"]
        == "unknown"
    )
    host.write_bytes(original)
    layout.operator_entry("lyfk-a").write_bytes(original)
    layout.active_release_pointer.write_text((tmp_path / "other/releases/release-a").as_posix() + "\n")
    assert (
        instance_entry.inspect_entry(DeploymentInstanceIdentity(layout.root), "lyfk-a")["ownership"]
        == "unknown"
    )


def test_bound_entry_rejects_cross_root_plan_and_profile(tmp_path: Path) -> None:
    """安装入口固定自身根，不能由参数或 Profile 将处理器重定向。"""

    root = tmp_path / "a"
    other = DeploymentLayout(tmp_path / "b")
    profile = tmp_path / "other.env"
    profile.write_text(f"DEPLOYMENT_ROOT={other.root}\n", encoding="utf-8")
    for arguments in (
        argparse.Namespace(deployment_root=other.root),
        argparse.Namespace(plan=other.plan_file("a" * 32)),
        argparse.Namespace(profile=profile),
    ):
        with pytest.raises(DeploymentControlError) as error:
            require_bound_instance_target(arguments, bound_root=root)
        assert error.value.diagnostics[0].code == "INSTANCE_TARGET_MISMATCH"
    arguments = argparse.Namespace()
    require_bound_instance_target(arguments, bound_root=root)
    assert arguments.deployment_root == root


def test_bound_target_selection_does_not_require_complete_business_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """入口归属只读取实例根；业务字段完整性由对应操作核验，不阻止基础资料查询。"""

    from deploy import operator_control

    root = tmp_path / "instance"
    profile = tmp_path / "partial.env"
    profile.write_text(f"DEPLOYMENT_ROOT={root}\n", encoding="utf-8")
    monkeypatch.setattr(operator_control, "profile_contract", lambda *_args: pytest.fail("目标选择不得加载业务合同"))
    arguments = argparse.Namespace(profile=profile)
    require_bound_instance_target(arguments, bound_root=root)
    assert arguments.deployment_root == root
    profile.write_text("DEPLOYMENT_ROOT=relative\n", encoding="utf-8")
    with pytest.raises(DeploymentControlError) as error:
        require_bound_instance_target(arguments, bound_root=root)
    assert error.value.diagnostics[0].code == "INSTANCE_TARGET_MISMATCH"


@pytest.mark.platform_linux
@pytest.mark.skipif(sys.platform != "linux", reason="入口发布事务使用 POSIX 安装目标和目录持久化，在 Linux 真实执行")
@pytest.mark.usefixtures("isolated_knowledge_query_host")
def test_first_install_never_takes_over_another_registered_release(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """即使同根另一套入口与材料也有完整登记，首装仍不得改写活动指针或回收命令。"""

    layout, old_host, old_content = _installed(tmp_path, monkeypatch)
    old_release = layout.release_layout("release-a")
    release = layout.release_layout("release-b")
    projected = _registered_release(
        layout, release.root.name, "lyfk-renamed", template_suffix=b"# frozen launcher version b\n",
    )
    new_host = instance_entry.host_entry_path("lyfk-renamed")
    policy = replace(projected.policy, systemd=replace(projected.policy.systemd, operator_executable=new_host))
    material = install.build_install_artifacts(
        projected.policy,
        policy_source=release.instance_runtime_policy,
        release_root=release.root,
        python_executable=_REGISTERED_TEST_PYTHON,
    )
    content = material[projected.policy.systemd.operator_executable].content
    assert content.endswith(b"# frozen launcher version b\n")
    artifacts = {
        layout.active_release_pointer: install.InstallArtifact((release.root.as_posix() + "\n").encode(), 0o600),
        layout.operator_entry("lyfk-renamed"): install.InstallArtifact(content, 0o755),
        new_host: install.InstallArtifact(content, 0o755),
    }
    unrelated = tmp_path / "host-bin/lyfk-other"
    unrelated.write_bytes(b"unrelated instance")
    monkeypatch.setattr(install, "host_mutation_lock", nullcontext)
    monkeypatch.setattr(install, "_ensure_install_parent", lambda _path: pytest.fail("占用检查晚于目录创建"))
    monkeypatch.setattr(install, "_run_system_command", lambda *_args, **_kwargs: pytest.fail("不得变更主机"))
    with pytest.raises(EdgeSecurityError, match="已占用"):
        install._install_artifact_transaction(policy, artifacts)
    assert old_host.read_bytes() == layout.operator_entry("lyfk-a").read_bytes() == old_content
    assert not new_host.exists() and not layout.operator_entry("lyfk-renamed").exists()
    assert Path(layout.active_release_pointer.read_text().strip()) == old_release.root
    assert unrelated.read_bytes() == b"unrelated instance"

    layout.active_release_pointer.write_text(release.root.as_posix() + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="活动指针"):
        instance_entry.verify_entry_owner(old_host)
