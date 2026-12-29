"""正式发布登记真实应用根，维护消费同一记录；换主、配置漂移和 inverse 保持闭合。"""

import json
import os
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from agent_contracts.deployment.container_application import ContainerApplicationRuntimeBindingV4
from agent_contracts.deployment.instance import DEPLOYMENT_INSTANCE_LABEL, DeploymentInstanceIdentity
from deploy.application_postgres import (
    application_postgres_binding_path,
    load_application_postgres_binding,
    managed_initialization_command,
)
from deploy.control_plane import knowledge_application as publication_module
from deploy.control_plane.contracts import CommandRunner, CompletedCommand
from deploy.control_plane.knowledge_application import KnowledgeApplicationPublicationV2
from deploy.control_plane.knowledge_query import bind_frozen_query_paths_v1, bind_query_instance_paths_v1
from knowledge_base.adapters.governance.application_binding import open_application_runtime_binding_v1
from tests.unit.deployment.support import synthetic_knowledge_query_binding
from tests.unit.host_runtime.knowledge_base.governance._application_lifecycle_test_support import _rows
from tests.unit.host_runtime.knowledge_base.governance._application_runtime_binding_test_support import _actual_layout


@contextmanager
def _publication() -> Iterator[tuple[KnowledgeApplicationPublicationV2, list[dict[str, Any]], CommandRunner]]:
    """独立应用位于批准测试根下但不在 run/application，使用真实文件与替身 Docker 读取。"""
    if os.name != "posix" or os.geteuid() != 0:
        pytest.skip("应用发布须验证 Linux root 的真实安装记录和目录描述符")
    with _actual_layout() as (paths, record_path, _state, _lock, _volume):
        assert paths.approved_root is not None
        deployment = paths.approved_root.path / "deployment"
        with open_application_runtime_binding_v1(paths) as bound:
            assert isinstance(bound.installation, ContainerApplicationRuntimeBindingV4)
            record = replace(bound.installation, deployment_root=deployment.as_posix(),
                             release_root=(deployment / "releases/current-test").as_posix())
        record_path.write_bytes(record.canonical_bytes())
        with open_application_runtime_binding_v1(paths) as bound:
            rows = json.loads(json.dumps(_rows(bound, paths)))
        for row in rows:
            row["Config"]["Labels"][DEPLOYMENT_INSTANCE_LABEL] = DeploymentInstanceIdentity(deployment).instance_id
        publication = KnowledgeApplicationPublicationV2(
            paths, deployment, Path(record.application_root),
            Path(record.release_root),
        )

        class Runner:
            """端口只允许读取给定两个完整 ID，无停止、创建或任意宿主命令。"""

            control_environment: dict[str, str] = {}

            def run(self, args: Any, **_kwargs: Any) -> CompletedCommand:
                assert tuple(args[:3]) == ("docker", "container", "inspect")
                row = next(value for value in rows if value["Id"] == args[3])
                return CompletedCommand(tuple(args), 0, json.dumps([row]), "")

        yield publication, rows, Runner()


def _capture(
    publication: KnowledgeApplicationPublicationV2, rows: Sequence[Mapping[str, Any]],
    runner: CommandRunner, release: Path,
) -> ContainerApplicationRuntimeBindingV4:
    """沿实际捕获入口绑定固定镜像身份，不在测试中重写发布字段逻辑。"""
    return publication.capture(
        release, backend_id=rows[0]["Id"], gateway_id=rows[1]["Id"],
        expected_images={role: "sha256:" + "4" * 64 for role in ("backend", "gateway")}, runner=runner,
    )


@pytest.mark.parametrize("multiple_bindings", (False, True), ids=("single_binding", "multiple_bindings"))
@pytest.mark.requires_root
def test_publish_and_inverse_preserve_independent_application_storage(multiple_bindings: bool) -> None:
    """单入口及多入口均可首装、更新和 inverse；原卷、锁及绑定字节保持，镜像标签受实际 ID 约束。"""
    with _publication() as (publication, rows, runner):
        original = publication.read_owned()
        assert original is not None
        if multiple_bindings:
            rows[1]["HostConfig"]["PortBindings"]["8080/tcp"] = [
                {"HostIp": "198.51.100.8", "HostPort": "24402"},
                {"HostIp": "198.51.100.9", "HostPort": "24403"},
            ]
        publication.remove(Path(original.release_root))
        assert publication.read_owned() is None
        rows[0]["Config"]["Image"] = "project:verified-release"
        current = _capture(publication, rows, runner, Path(original.release_root))
        publication.publish(current)
        with open_application_runtime_binding_v1(publication.paths) as before:
            identity = (before.volume_device, before.volume_inode, before.lock_device, before.lock_inode)
        next_release = publication.deployment_root / "releases/next-test"
        with pytest.raises(ValueError, match="release_mismatch"):
            _capture(publication, rows, runner, next_release)
        with pytest.raises(ValueError):
            publication.publish(replace(current, release_root=next_release.as_posix()))
        assert publication.record_path.read_bytes() == current.canonical_bytes()
        with open_application_runtime_binding_v1(publication.paths) as after:
            assert (after.volume_device, after.volume_inode, after.lock_device, after.lock_inode) == identity
            assert after.installation == current
        with pytest.raises(ValueError, match="owner_mismatch"):
            publication.remove(next_release)
        publication.remove(Path(current.release_root))
        assert publication.read_owned() is None and after.volume_path.exists()


@pytest.mark.parametrize("defect", (
    "foreign_instance", "changed_image", "foreign_application", "old_record", "old_maintenance_consumer",
))
@pytest.mark.requires_root
def test_publication_rejects_foreign_resources_before_writing(defect: str) -> None:
    """异主、错误镜像和旧版本均在副作用前拒绝；无应用记录也须核维护消费者，失败保留原字节。"""
    with _publication() as (publication, rows, runner):
        before = publication.record_path.read_bytes()
        current = publication.read_owned()
        assert current is not None
        if defect == "foreign_instance":
            rows[0]["Config"]["Labels"][DEPLOYMENT_INSTANCE_LABEL] = "f" * 16
        elif defect == "changed_image":
            rows[0]["Image"] = "sha256:" + "f" * 64
        elif defect == "foreign_application":
            publication = replace(publication, application_root=publication.application_root.with_name("other"))
        elif defect == "old_record":
            fields = {**current.to_object(), "schema_version": 3, "gateway_host_port": 24402}
            from agent_contracts.knowledge.primitives import canonical_json_bytes_v1

            before = canonical_json_bytes_v1(fields)
            publication.record_path.write_bytes(before)
        elif defect == "old_maintenance_consumer":
            publication.remove(Path(current.release_root))
            assert publication.read_owned() is None
            binding_path = application_postgres_binding_path(publication.application_root)
            registered = json.loads(binding_path.read_bytes())
            candidate_path = Path(registered["code_root"]) / "docs/knowledge_base/contract/candidate-lock.json"
            candidate = json.loads(candidate_path.read_bytes())
            candidate["fixed_policies"]["deployment"]["environment_paths"]["isolated_test"][
                "application_runtime_binding"]["schema_version"] = 3
            candidate_path.write_text(json.dumps(candidate), encoding="utf-8")
            with pytest.raises(ValueError, match="application_runtime_contract_invalid"):
                load_application_postgres_binding(binding_path)
            request = publication.application_root / ".local_control/application-postgres-install.json"
            request.write_text(json.dumps({"format": "lyraflockApplicationPostgresInstall/v2",
                "instance_root": str(publication.application_root), "application": registered}), encoding="utf-8")
            request.chmod(0o600)
            with pytest.raises(ValueError, match="application_runtime_contract_invalid"):
                managed_initialization_command(publication.application_root,
                    expected_instance=registered["instance_id"], expected_generation=registered["storage_generation"])
            assert not publication.record_path.exists()
            return
        with pytest.raises(ValueError):
            publication.read_owned()
            _capture(publication, rows, runner, Path(current.release_root))
        assert publication.record_path.read_bytes() == before


@pytest.mark.requires_root
def test_diagnostics_require_published_binding_without_repair(monkeypatch: pytest.MonkeyPatch) -> None:
    """诊断消费同一真实记录和存储，错误 ID 或缺失记录不会被查询操作修复。"""
    with _publication() as (publication, rows, runner):
        original = publication.read_owned()
        assert original is not None
        release = Path(original.release_root)
        record = _capture(publication, rows, runner, release)
        publication.publish(record)
        monkeypatch.setattr(publication_module, "load_release_query_binding", lambda _release: {})
        monkeypatch.setattr(publication_module, "bind_query_instance_paths_v1",
                            lambda _binding: nullcontext(publication.paths))
        def verify(backend_id: str) -> None:
            publication_module.verify_published_knowledge_application_v2(
                release, deployment_root=publication.deployment_root, application_root=publication.application_root,
                backend_id=backend_id, gateway_id=record.gateway_container_id,
            )
        verify(record.backend_container_id)
        for missing in (False, True):
            if missing:
                publication.remove(release)
            with pytest.raises(ValueError, match="knowledge_application_binding_invalid"):
                verify(record.backend_container_id if missing else "f" * 64)
        assert not publication.record_path.exists()


@pytest.mark.requires_root
def test_maintenance_identity_survives_query_artifact_restore_but_not_root_replacement() -> None:
    """制品未就绪时仍能取得原维护实例；查询继续拒绝缺件，目录身份漂移仍拒绝两条路径。"""
    with _publication() as (publication, _rows_value, _runner):
        paths = publication.paths
        assert paths.approved_root is not None and paths.run_directory is not None
        binding = synthetic_knowledge_query_binding(paths.instance_resources)
        binding["deployment_identity"] = paths.input_identity()
        binding["root_directories"] = {}
        for name, descriptor in (("approved", paths.approved_root.directory.descriptor),
                                 ("run", paths.run_directory.descriptor)):
            observed = os.fstat(descriptor)
            binding["root_directories"][name] = {
                "device": observed.st_dev, "inode": observed.st_ino, "mode": observed.st_mode,
                "uid": observed.st_uid, "gid": observed.st_gid,
            }
        with bind_query_instance_paths_v1(binding) as maintenance:
            assert maintenance.input_identity() == paths.input_identity()
        with pytest.raises(FileNotFoundError), bind_frozen_query_paths_v1(binding):
            raise AssertionError("缺少完整查询制品时不得准入")
        binding["root_directories"]["run"]["inode"] += 1
        with pytest.raises(ValueError, match="knowledge_query_instance_changed"), bind_query_instance_paths_v1(binding):
            raise AssertionError("目录身份变化不得取得维护能力")
