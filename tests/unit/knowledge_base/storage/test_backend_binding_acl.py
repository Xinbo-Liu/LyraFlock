"""在真实 Linux UID 下核原记录首次发布与刷新 ACL；不生成模型运行通过结论。"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from tests.unit.deployment._instance_test_support import WORKBENCH_RESOURCES

pytestmark = pytest.mark.requires_root


@pytest.mark.skipif(sys.platform != "linux" or getattr(os, "geteuid", lambda: -1)() != 0,
                    reason="需要真实 Linux root、POSIX ACL 和固定非 root UID")
@pytest.mark.parametrize("application_uid", (10001, 10041))
def test_refreshed_root_record_remains_readable_only_by_registered_backend_uid(
    monkeypatch: pytest.MonkeyPatch, application_uid: int,
) -> None:
    """首次发布及刷新核对实例探针，只授登记 UID 读取；探针变化不能覆盖既有记录。"""
    from knowledge_base.adapters.execution.deployment_paths import bind_isolated_deployment_paths_v1
    from knowledge_base.adapters.filesystem.backend_binding_files import (
        _backend_acl_bytes_v1,
        require_backend_binding_acl_v1,
    )
    from knowledge_base.adapters.governance import binding_probe_linux as publisher
    from knowledge_base.adapters.governance.binding_probe_contract import BindingProbeFailure

    monkeypatch.setattr(publisher, "_ENTRYPOINT", Path("/etc/lyraflock-kb/test-binding-provider"))
    with tempfile.TemporaryDirectory(prefix="lyraflock-kb-record-acl-", dir="/tmp") as temporary:
        root = Path(temporary)
        root.chmod(0o750)
        os.setxattr(root, "system.posix_acl_access", _backend_acl_bytes_v1(0o750, 1, application_uid=application_uid))
        run_ref = "01a07ab7-4ae4-799a-bec1-01adcee7f062"
        (root / "runs" / run_ref).mkdir(parents=True)
        with bind_isolated_deployment_paths_v1(
            approved_test_root=root, run_ref=run_ref,
            instance_resources=WORKBENCH_RESOURCES,
        ) as paths:
            records = paths.host_path(Path("/var/lib/lyraflock-kb/binding-validation-records"))
            configuration = paths.host_path(Path("/etc/lyraflock-kb/application-reader.json"))
            provider = paths.host_path(publisher._ENTRYPOINT)
        configuration.parent.mkdir(parents=True)
        provider.parent.mkdir(parents=True, exist_ok=True)
        provider.write_bytes(b"installed instance provider")
        provider.chmod(0o750)
        provider_digest = "sha256:" + hashlib.sha256(provider.read_bytes()).hexdigest()
        configuration.write_bytes(canonical_json_bytes_v1({"schema_version": 2,
            "network_plan": WORKBENCH_RESOURCES.network_plan.to_json_object(), "application_uid": application_uid}))
        configuration.chmod(0o444)
        records.mkdir(parents=True)
        for directory in (records, *records.parents):
            if directory == root:
                break
            directory.chmod(0o750)
            os.setxattr(directory, "system.posix_acl_access",
                        _backend_acl_bytes_v1(0o750, 1, application_uid=application_uid))
        binding_id = "knowledge-project-service-image-digest"
        target = records / f"{binding_id}.json"
        inodes: list[int] = []
        with bind_isolated_deployment_paths_v1(
            approved_test_root=root, run_ref=run_ref,
            instance_resources=WORKBENCH_RESOURCES,
        ) as paths:
            for revision in (1, 2):
                payload = canonical_json_bytes_v1({"binding_id": binding_id, "revision": revision})
                publication = publisher._publish_validation_record_v1(
                    binding_id=binding_id, payload=payload,
                    expected_provider_entrypoint_sha256=provider_digest, deployment_paths=paths,
                )
                inodes.append(publication.inode)
                reader, writer = os.pipe()
                child = os.fork()
                if child == 0:
                    try:
                        os.close(reader)
                        os.setgroups([])
                        os.setgid(application_uid)
                        os.setuid(application_uid)
                        with target.open("rb") as stream:
                            require_backend_binding_acl_v1(stream.fileno(), access=4, application_uid=application_uid)
                            actual = stream.read(len(payload) + 1)
                        try:
                            writable = os.open(target, os.O_WRONLY | os.O_NOFOLLOW)
                        except PermissionError:
                            pass
                        else:
                            os.close(writable)
                            raise AssertionError("backend must not write record")
                        os.write(writer, ("sha256:" + hashlib.sha256(actual).hexdigest()).encode("ascii"))
                    except BaseException as error:
                        os.write(writer, f"{type(error).__name__}: {error}".encode()[:1024])
                        os._exit(1)
                    os._exit(0)
                os.close(writer)
                actual_digest = os.read(reader, 1024).decode("utf-8", errors="replace")
                os.close(reader)
                assert os.waitpid(child, 0)[1] == 0, actual_digest
                assert actual_digest == publication.payload_sha256
                assert target.read_bytes() == payload
            provider.write_bytes(b"changed instance provider")
            with pytest.raises(BindingProbeFailure, match="provider.*变化"):
                publisher._publish_validation_record_v1(
                    binding_id=binding_id,
                    payload=canonical_json_bytes_v1({"binding_id": binding_id, "revision": 3}),
                    expected_provider_entrypoint_sha256=provider_digest, deployment_paths=paths,
                )
            assert target.read_bytes() == payload
            assert not tuple(records.glob("*.pending"))
        assert inodes[0] != inodes[1]


@pytest.mark.skipif(sys.platform != "linux" or getattr(os, "geteuid", lambda: -1)() != 0,
                    reason="需要真实 Linux root、POSIX ACL 与独立 backend UID")
def test_query_probe_publication_rebinds_actual_probe_for_backend_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """新 probe 发布后，真实 backend UID 只读到与它摘要绑定的新查询身份。"""
    from agent_contracts.deployment.runtime_layout import KNOWLEDGE_BINDING_RECORD_ROOT_PATH
    from deploy.knowledge_base import install_query
    from deploy.knowledge_base.binding_probe_artifact import (
        _assemble_binding_probe_install_artifact_v1,
    )
    from knowledge_base.adapters.execution.deployment_paths import bind_isolated_deployment_paths_v1
    from knowledge_base.adapters.filesystem import backend_binding_files
    from knowledge_base.adapters.filesystem.backend_binding_files import probe_binding_artifact_identity_v1
    from knowledge_base.adapters.filesystem.query_verification import query_deployment_identity_bytes_v1

    application_uid = 10001
    # 发布端对落盘字节取摘要，读者从归档入口与构建身份中识别本次制品。
    launcher_digest = "sha256:" + hashlib.sha256(b"launcher").hexdigest()
    old_probe = _assemble_binding_probe_install_artifact_v1(
        (), source_commit="a" * 40, launcher_digest=launcher_digest,
    ).content
    current_probe = _assemble_binding_probe_install_artifact_v1(
        (), source_commit="c" * 40, launcher_digest=launcher_digest,
    ).content

    run_ref = "01900000-0000-7000-8000-000000000001"
    with tempfile.TemporaryDirectory(prefix="lyraflock-query-probe-acl-", dir="/run") as temporary:
        root = Path(temporary)
        root.chmod(0o755)
        run_root = root / "runs" / run_ref
        records = Path(WORKBENCH_RESOURCES.isolated_host_path(KNOWLEDGE_BINDING_RECORD_ROOT_PATH, run_root))
        assert records.is_relative_to(run_root)
        records.mkdir(mode=0o750, parents=True)
        # 读者需要沿测试树遍历到挂载；父进程的 umask 也可以是 077。
        for parent in records.parents:
            if parent == root:
                break
            parent.chmod(0o711)
        (run_root / "sentinel").write_bytes(b"fixture")
        probe_path = root / "libexec/kb-binding-probe"
        probe_path.parent.mkdir(mode=0o750)
        probe_path.write_bytes(old_probe)
        probe_path.chmod(0o750)
        monkeypatch.setattr(install_query, "KNOWLEDGE_BINDING_PROBE_PATH", probe_path)
        with bind_isolated_deployment_paths_v1(
            approved_test_root=root, run_ref=run_ref,
            instance_resources=WORKBENCH_RESOURCES,
        ) as paths:
            sibling = records / "binding.json"
            sibling.write_bytes(b"{}")
            old_identity = install_query.publish_query_binding_probe_identity_v1(
                paths, application_uid=application_uid, replace_existing=False,
            )
            identity_path = records / "query-deployment-identity.json"
            assert old_identity == query_deployment_identity_bytes_v1(
                paths, provider_entrypoint_sha256="sha256:" + hashlib.sha256(old_probe).hexdigest(),
            )
            sibling_ctime = sibling.stat().st_ctime_ns
            probe_path.write_bytes(current_probe)

            published = install_query.publish_query_binding_probe_identity_v1(
                paths,
                application_uid=application_uid,
                replace_existing=True,
            )
            assert published != old_identity
            assert sibling.stat().st_ctime_ns == sibling_ctime

            monkeypatch.setattr(
                backend_binding_files, "_read_application_reader_v1", lambda *_args: (application_uid, None),
            )
            selected_probe, _ = backend_binding_files.read_backend_binding_file_v1(
                probe_path, mode=0o750, maximum=16_777_216, acl_access=4,
            )
            selected_identity, _ = backend_binding_files.read_backend_binding_file_v1(
                identity_path, mode=0o440, maximum=8192, acl_access=4,
            )
            decoded_identity = json.loads(selected_identity)
            assert selected_probe == current_probe
            assert selected_identity == published
            assert decoded_identity["provider_entrypoint_sha256"] == (
                "sha256:" + hashlib.sha256(selected_probe).hexdigest()
            )
            identity = probe_binding_artifact_identity_v1(selected_probe)
            assert identity.source_commit == "c" * 40

            reader, writer = os.pipe()
            child = os.fork()
            if child == 0:
                try:
                    os.close(reader)
                    os.setgroups([])
                    os.setgid(application_uid)
                    os.setuid(application_uid)
                    for target, expected in ((probe_path, selected_probe), (identity_path, selected_identity),
                                             (sibling, b"{}")):
                        with target.open("rb") as stream:
                            backend_binding_files.require_backend_binding_acl_v1(
                                stream.fileno(), access=4, application_uid=application_uid,
                            )
                            actual = stream.read(len(expected) + 1)
                        if actual != expected:
                            raise AssertionError("backend reader saw a different publication")
                    os.write(writer, b"allowed")
                except BaseException as error:
                    os.write(writer, f"{type(error).__name__}: {error}".encode()[:1024])
                    os._exit(1)
                os._exit(0)
            os.close(writer)
            result = os.read(reader, 1024)
            os.close(reader)
            assert os.waitpid(child, 0)[1] == 0, result.decode("utf-8", errors="replace")
            assert result == b"allowed"


@pytest.mark.skipif(sys.platform != "linux" or getattr(os, "geteuid", lambda: -1)() != 0,
                    reason="需要真实 Linux root 所有的祖先目录与 FIFO")
@pytest.mark.parametrize("file_kind", ("regular", "fifo"))
def test_backend_binding_reader_finishes_without_a_fifo_writer(file_kind: str) -> None:
    """固定记录读取只接受普通文件；FIFO 在类型检查前不得阻塞，失败时关闭全部目录句柄。"""

    import pwd

    root_home = pwd.getpwuid(os.geteuid()).pw_dir
    with tempfile.TemporaryDirectory(prefix="lyraflock-kb-binding-reader-", dir=root_home) as temporary:
        target = Path(temporary) / "binding.json"
        if file_kind == "fifo":
            os.mkfifo(target, mode=0o440)
        else:
            target.write_bytes(b"{}")
            target.chmod(0o440)
        completed = subprocess.run(
            [
                sys.executable,
                "-S",
                "-c",
                "import os, sys\n"
                "assert sys.flags.no_site\n"
                "from pathlib import Path\n"
                "from knowledge_base.adapters.filesystem.backend_binding_files "
                "import read_backend_binding_file_v1\n"
                "before = set(os.listdir('/proc/self/fd'))\n"
                "try:\n"
                "    payload, _ = read_backend_binding_file_v1(Path(sys.argv[1]), mode=0o440, maximum=32)\n"
                "except ValueError as error:\n"
                "    assert sys.argv[2] == 'fifo' and str(error) == 'query verification file invalid'\n"
                "else:\n"
                "    assert sys.argv[2] == 'regular' and payload == b'{}'\n"
                "assert set(os.listdir('/proc/self/fd')) == before\n",
                str(target),
                file_kind,
            ],
            env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr
