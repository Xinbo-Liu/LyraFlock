"""验证 PostgreSQL init-once 的空目录、离线 bootstrap 与秘密销毁边界。"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from collections.abc import Iterator, Mapping
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import pytest

from agent_contracts.deployment.knowledge_network import KnowledgeNetworkPlanV3
from deploy.knowledge_base.postgres_init_profile_artifact import (
    install_postgres_init_profile_artifacts_v1,
    verify_postgres_init_profile_artifacts_v1,
)
from knowledge_base.adapters.postgres.init_profile import (
    build_postgres_init_profile_bundle_v1,
    postgres_hba_policy_bytes_v1,
)
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointProfileV1,
    KnowledgeServiceEndpointsV1,
)
from tests.unit.deployment._instance_test_support import WORKBENCH_RESOURCES
from tests.unit.knowledge_base._version_test_support import GENERIC_DOCUMENT_VERSION

_REPOSITORY_ROOT = Path(__file__).resolve().parents[4]
_POSTGRES_INIT = _REPOSITORY_ROOT / "deploy" / "knowledge_base" / "postgres" / "kb-postgres-init-once"
_POSTGRES_INIT_SQL = _REPOSITORY_ROOT / "deploy" / "knowledge_base" / "postgres" / "init_roles.sql"
_CANDIDATE_BASELINE = GENERIC_DOCUMENT_VERSION + ":sha256:" + "a" * 64
@pytest.mark.parametrize("change", ["none", "extra", "duplicate", "driver", "readonly", "wrong-bind", "missing"])
def test_postgres_creation_and_access_share_image_volume_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    """真实镜像声明的父卷可创建和重开；额外挂载、错误 PGDATA 或卷属性均被两入口拒绝。"""
    from deploy.knowledge_base import install_linux

    installer = object.__new__(install_linux.LinuxKnowledgeInstaller)
    installer.resources = WORKBENCH_RESOURCES
    installer.run_root = tmp_path
    candidate_path = _REPOSITORY_ROOT / "docs/knowledge_base/contract/candidate-lock.json"
    installer.candidate = json.loads(candidate_path.read_text())
    run_ref = "01940000-0000-7000-8000-000000000001"
    component = "postgresql-control-18.6"
    installer.inputs = install_linux.KnowledgeInstallation(
        instance_resources=WORKBENCH_RESOURCES, source_root=_REPOSITORY_ROOT, isolated_root=tmp_path,
        run_ref=run_ref, source_commit="a" * 40, image_references={component: "sha256:" + "a" * 64},
        project_build_manifest=tmp_path / "manifest.json", embedding_model_root=tmp_path / "model",
        embedding_gpu_uuid="GPU-aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
    )
    image = {"Id": "sha256:" + "a" * 64,
             "Config": {"Env": [], "Entrypoint": ["docker-entrypoint.sh"], "Volumes": {"/var/lib/postgresql": {}}}}
    installer.images = {component: image}
    name = installer.unit(install_linux._persistent_service_unit("postgres")).removesuffix(".service")
    data = tmp_path / "data/lyraflock-kb/postgres"
    arguments = install_linux._postgres_service_arguments(installer.candidate)
    container: dict[str, Any] = {
        "Id": "b" * 64, "Name": "/" + name, "Image": image["Id"],
        "Config": {"Labels": {install_linux._LABEL: run_ref}, "User": "999:999", "Cmd": arguments,
                   "Entrypoint": ["postgres"], "Env": []},
        "HostConfig": {
            "NetworkMode": "data", "Tmpfs": {"/tmp": install_linux._POSTGRES_TMPFS.split(":", 1)[1]},
            "ReadonlyRootfs": True, "CapDrop": ["ALL"], "CapAdd": None, "Privileged": False,
            "Devices": [], "DeviceRequests": [], "SecurityOpt": ["no-new-privileges"],
            "Init": True, "PortBindings": {}, "NanoCpus": 1_000_000_000, "PidsLimit": 256,
            "Memory": 4 * 1024**3, "VolumesFrom": None,
        },
        "NetworkSettings": {"Networks": {"data": {"IPAMConfig": {"IPv4Address": "172.28.241.50"}}}},
        "Mounts": [
            {"Type": "bind", "Source": str(data), "Destination": install_linux._POSTGRES_DATA_TARGET, "RW": True},
            {"Type": "volume", "Destination": "/var/lib/postgresql", "Driver": "local", "RW": True},
        ],
    }
    if change == "extra":
        container["Mounts"].append({"Type": "volume", "Destination": "/extra", "Driver": "local", "RW": True})
    elif change == "duplicate":
        container["Mounts"].append(dict(container["Mounts"][1]))
    elif change == "driver":
        container["Mounts"][1]["Driver"] = "foreign"
    elif change == "readonly":
        container["Mounts"][1]["RW"] = False
    elif change == "wrong-bind":
        container["Mounts"][0]["Source"] = str(tmp_path / "foreign")
    elif change == "missing":
        container["Mounts"].pop()
    container["State"] = {"Running": False, "Status": "created"}
    states = iter([None, container])
    monkeypatch.setattr(install_linux, "_inspect", lambda *_a: next(states))
    monkeypatch.setattr(install_linux, "run_install_command", lambda *_a: container["Id"])
    written: list[Path] = []
    monkeypatch.setattr(install_linux, "write_install_file", lambda path, *_a, **_k: written.append(path))

    def create() -> None:
        """调用服务创建的完整配置核验，保持 PGDATA 与原安装声明一致。"""
        installer.service("postgres", component, user="999:999", cpu="1", memory="4g", pids=256,
                          network="data", address="172.28.241.50",
                          mounts=[(data, install_linux._POSTGRES_DATA_TARGET, False)],
                          options=["--tmpfs", install_linux._POSTGRES_TMPFS, "--entrypoint", "postgres"],
                          arguments=arguments)

    if change == "none":
        create()
        assert installer._require_postgres_access_container(container) == "b" * 64
        assert [path.name for path in written] == [name + ".service"]
    else:
        with pytest.raises(install_linux.KnowledgeInstallationError,
                           match="installation_service_configuration_conflict"):
            create()
        with pytest.raises(install_linux.KnowledgeInstallationError,
                           match="installation_postgres_access_container_identity_invalid"):
            installer._require_postgres_access_container(container)
        assert not written


_POSIX_ONLY = pytest.mark.skipif(
    os.name != "posix" or os.geteuid() != 0,
    reason="PostgreSQL init-once 需要 Linux root 构建的只读镜像文件",
)


def _rendered_hba_policy(profile: KnowledgeServiceEndpointProfileV1) -> str:
    """经唯一闭集端点类型生成指定部署 profile 的 HBA 正文。"""

    return postgres_hba_policy_bytes_v1(KnowledgeServiceEndpointsV1(profile)).decode("ascii")


def _expected_hba_lines(profile: KnowledgeServiceEndpointProfileV1) -> list[str]:
    """独立列出批准的角色与来源，防止生成器和期望同时遗漏或扩大许可。"""

    prefix = "172.30.1" if profile is KnowledgeServiceEndpointProfileV1.PRODUCTION else "172.28.241"
    allowed = [
        f"host knowledge_base kb_control_service {prefix}.20/32 scram-sha-256",
        f"host knowledge_base kb_control_service {prefix}.80/32 scram-sha-256",
        f"host knowledge_base kb_control_service {prefix}.82/32 scram-sha-256",
        f"host knowledge_base kb_import_build_service {prefix}.40/32 scram-sha-256",
        f"host knowledge_base kb_migrator {prefix}.80/32 scram-sha-256",
        f"host knowledge_base kb_query_reader {prefix}.20/32 scram-sha-256",
        f"host knowledge_base kb_query_reader {prefix}.21/32 scram-sha-256",
        f"host knowledge_base kb_query_reader {prefix}.70/32 scram-sha-256",
        f"host replication kb_backup_reader {prefix}.60/32 scram-sha-256",
    ]
    if profile is KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION:
        allowed += [
            f"host knowledge_base kb_control_service {prefix}.1/32 scram-sha-256",
            f"host knowledge_base kb_query_reader {prefix}.1/32 scram-sha-256",
            f"host knowledge_base kb_migrator {prefix}.1/32 scram-sha-256",
        ]
    allowed.extend((
        f"host knowledge_base kb_control_service {prefix}.83/32 scram-sha-256",
        f"host knowledge_base kb_import_build_service {prefix}.41/32 scram-sha-256",
        f"host knowledge_base kb_control_service {prefix}.84/32 scram-sha-256",
        f"host knowledge_base kb_import_build_service {prefix}.42/32 scram-sha-256",
    ))
    return [
        "# PostgreSQL exact database, role and source policy; installed by kb-postgres-init-once.",
        "local postgres,knowledge_base postgres peer",
        "local all all reject",
        *allowed,
        "host knowledge_base all 0.0.0.0/0 reject",
        "host knowledge_base all ::0/0 reject",
        "host replication all 0.0.0.0/0 reject",
        "host replication all ::0/0 reject",
        "host all all 0.0.0.0/0 reject",
        "host all all ::0/0 reject",
    ]


def _write_executable(path: Path, source: str) -> None:
    """写入当前测试私有的假 PostgreSQL 程序并设为仅所有者可执行。"""

    path.write_text(source, encoding="utf-8")
    path.chmod(0o700)


def _fake_postgres_path(tmp_path: Path) -> tuple[Path, Path]:
    """创建只记录参数、不建立网络或真实数据库的三个 PostgreSQL 假程序。"""

    binary_root = tmp_path / "fake-postgres-bin"
    binary_root.mkdir(mode=0o700)
    event_log = tmp_path / "postgres-program-events.log"
    real_stat = shutil.which("stat")
    assert real_stat is not None
    _write_executable(
        binary_root / "stat",
        """#!/bin/sh
set -eu
if [ "$#" -ge 3 ] && [ "$1" = "-f" ] && [ "$2" = "-c" ] && [ "$3" = "%T" ]; then
    if [ "${4:-}" = "/tmp" ]; then
        printf '%s\n' "${KB_FAKE_TMP_FILESYSTEM:-tmpfs}"
    else
        printf 'tmpfs\n'
    fi
    exit 0
fi
exec """
        + real_stat
        + ' "$@"\n',
    )
    _write_executable(
        binary_root / "initdb",
        """#!/bin/sh
set -eu
pgdata=
pwfile=
for argument in "$@"; do
    case "$argument" in
        --pgdata=*) pgdata=${argument#--pgdata=} ;;
        --pwfile=*) pwfile=${argument#--pwfile=} ;;
    esac
done
[ -n "$pgdata" ] && [ -n "$pwfile" ] && [ -s "$pwfile" ]
[ "$(stat -c '%a' "$pwfile")" = "400" ]
: >"$pgdata/PG_VERSION"
cat >"$pgdata/pg_hba.conf" <<'DEFAULT_PG_HBA_EOF'
local all all peer
host all all 0.0.0.0/0 scram-sha-256
host replication all 0.0.0.0/0 scram-sha-256
DEFAULT_PG_HBA_EOF
chmod 0600 "$pgdata/pg_hba.conf"
printf 'initdb:%s\n' "$*" >>"$KB_FAKE_POSTGRES_EVENT_LOG"
""",
    )
    _write_executable(
        binary_root / "pg_ctl",
        """#!/bin/sh
set -eu
[ -d "$KB_POSTGRES_SOCKET_DIR" ]
[ "$(stat -c '%a' "$KB_POSTGRES_SOCKET_DIR")" = "700" ]
[ -f "$KB_POSTGRES_INIT_LOG" ]
[ "$(stat -c '%a' "$KB_POSTGRES_INIT_LOG")" = "600" ]
printf 'pg_ctl:%s\n' "$*" >>"$KB_FAKE_POSTGRES_EVENT_LOG"
case " $* " in
    *" start "*)
        : >"$PGDATA/.fake-running"
        ;;
    *" stop "*)
        if [ "${KB_FAKE_STOP_EXIT:-0}" -ne 0 ]; then
            exit "$KB_FAKE_STOP_EXIT"
        fi
        rm -f -- "$PGDATA/.fake-running"
        ;;
    *" status "*)
        if [ -e "$PGDATA/.fake-running" ]; then
            exit 0
        fi
        exit 3
        ;;
esac
""",
    )
    _write_executable(
        binary_root / "psql",
        """#!/bin/sh
set -eu
printf 'psql:%s\n' "$*" >>"$KB_FAKE_POSTGRES_EVENT_LOG"
if [ "${KB_FAKE_MUTATE_INIT_SQL:-0}" = "1" ]; then
    chmod 0600 "$KB_POSTGRES_INIT_SQL"
fi
if [ "${KB_FAKE_MUTATE_HBA:-0}" = "1" ]; then
    printf '# changed during initialization\n' >>"$PGDATA/pg_hba.conf"
fi
exit "${KB_FAKE_PSQL_EXIT:-0}"
""",
    )
    return binary_root, event_log


@pytest.fixture
def postgres_process_root() -> Iterator[Path]:
    """初始化器日志的 /tmp 边界在夹具中明确提供，不假定 pytest 证据根位于 /tmp。"""
    with TemporaryDirectory(prefix="lyraflock-postgres-init-", dir="/tmp") as temporary:
        yield Path(temporary)


def _bootstrap_process_inputs(tmp_path: Path, *, psql_exit: int = 0) -> tuple[dict[str, str], Path, Path, Path]:
    """建立 init-once 所需的空 PGDATA、五份 0400 合成凭据和假程序环境。"""

    pgdata = tmp_path / "pgdata"
    pgdata.mkdir(mode=0o700)
    secret_root = tmp_path / "secrets"
    secret_root.mkdir(mode=0o700)
    role_by_secret = {
        "postgres_backup_reader_credentials": "kb_backup_reader",
        "postgres_control_service_credentials": "kb_control_service",
        "postgres_import_build_service_credentials": "kb_import_build_service",
        "postgres_migrator_credentials": "kb_migrator",
        "postgres_query_reader_credentials": "kb_query_reader",
    }
    for secret_name, role in role_by_secret.items():
        secret = secret_root / secret_name
        secret.write_text(
            json.dumps(
                {
                    "connect_timeout": 5,
                    "dbname": "knowledge_base",
                    "host": "kb-postgres",
                    "password": f"synthetic-{role}-" + "x" * 48,
                    "port": 5432,
                    "sslmode": "disable",
                    "user": role,
                },
                separators=(",", ":"),
            ),
            encoding="utf-8",
        )
        secret.chmod(0o400)
    binary_root, event_log = _fake_postgres_path(tmp_path)
    operation_secret_root = tmp_path / "operation-secrets"
    operation_secret_root.mkdir(mode=0o700)
    init_sql = tmp_path / "init_roles.sql"
    shutil.copyfile(_POSTGRES_INIT_SQL, init_sql)
    init_sql.chmod(0o444)
    socket_dir = tmp_path / "postgres-socket"
    init_log = tmp_path / "postgres-init.log"
    program_root = tmp_path / "postgres-init-program"
    program_root.mkdir(mode=0o755)
    init_entrypoint = program_root / "kb-postgres-init-once"
    shutil.copyfile(_POSTGRES_INIT, init_entrypoint)
    init_entrypoint.chmod(0o444)
    install_postgres_init_profile_artifacts_v1(
        program_root / "endpoint-profiles",
        candidate_baseline=_CANDIDATE_BASELINE,
    )
    environment = {
        "PATH": str(binary_root) + os.pathsep + os.defpath,
        "PGDATA": str(pgdata),
        "KB_POSTGRES_SECRET_ROOT": str(secret_root),
        "KB_POSTGRES_OPERATION_SECRET_ROOT": str(operation_secret_root),
        "KB_POSTGRES_SOCKET_DIR": str(socket_dir),
        "KB_POSTGRES_INIT_LOG": str(init_log),
        "KB_POSTGRES_INIT_SQL": str(init_sql),
        "KB_FAKE_POSTGRES_EVENT_LOG": str(event_log),
        "KB_FAKE_PSQL_EXIT": str(psql_exit),
        "KB_TEST_POSTGRES_INIT_ENTRYPOINT": str(init_entrypoint),
    }
    return environment, pgdata, secret_root, event_log


def _run_postgres_init(
    environment: Mapping[str, str],
    *,
    profile: KnowledgeServiceEndpointProfileV1 = KnowledgeServiceEndpointProfileV1.PRODUCTION,
) -> subprocess.CompletedProcess[str]:
    """以真实 POSIX shell 执行入口，且不继承调用进程的 Secret 环境。"""

    process_environment = dict(environment)
    entrypoint = process_environment.pop("KB_TEST_POSTGRES_INIT_ENTRYPOINT")
    shell = shutil.which("sh", path=process_environment["PATH"])
    assert shell is not None
    return subprocess.run(
        (shell, entrypoint, profile.value),
        env=process_environment,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )


@pytest.mark.parametrize("profile", (
    KnowledgeServiceEndpointProfileV1.PRODUCTION, KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION,
))
def test_hba_policy_exactly_generates_active_role_source_pairs(
    profile: KnowledgeServiceEndpointProfileV1,
) -> None:
    """每个部署 profile 只生成自身 /32 闭集，不并列开放两套网络。"""

    policy = _rendered_hba_policy(profile)
    assert policy.splitlines() == _expected_hba_lines(profile)
    other_prefix = "172.28.241." if profile is KnowledgeServiceEndpointProfileV1.PRODUCTION else "172.30.1."
    assert other_prefix not in policy


@pytest.mark.parametrize("profile", (
    KnowledgeServiceEndpointProfileV1.PRODUCTION, KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION,
))
def test_postgres_init_bundle_binds_profile_candidate_and_hba(
    profile: KnowledgeServiceEndpointProfileV1,
) -> None:
    """同一端点对象生成 HBA 与固定五行身份，不能由 init 脚本再维护地址。"""

    endpoints = KnowledgeServiceEndpointsV1(profile)
    bundle = build_postgres_init_profile_bundle_v1(
        endpoints,
        candidate_baseline=_CANDIDATE_BASELINE,
    )

    assert bundle.hba_bytes == postgres_hba_policy_bytes_v1(endpoints)
    assert bundle.identity_bytes.decode("ascii").splitlines() == [
        "format=lyraflock-kb-postgres-init-profile-v1",
        f"profile={profile.value}",
        f"candidate_baseline={_CANDIDATE_BASELINE}",
        f"endpoint_profile_sha256={bundle.endpoint_profile_sha256}",
        f"pg_hba_sha256={bundle.hba_sha256}",
    ]


def test_runtime_hba_and_init_identity_follow_installation_network_plan() -> None:
    """两个 beta 实例从不同完整计划生成 HBA，旧网段不能进入新访问规则。"""
    original = KnowledgeServiceEndpointsV1(KnowledgeNetworkPlanV3(
        "172.29.11.0/24", "172.29.12.0/24", "172.29.13.0/24", 25435,
    ), "beta-data", "beta-embedding")
    changed = KnowledgeServiceEndpointsV1(KnowledgeNetworkPlanV3(
        "172.29.21.0/24", "172.29.22.0/24", "172.29.23.0/24", 25436,
    ), "workbench-data", "workbench-embedding")
    before = build_postgres_init_profile_bundle_v1(original, candidate_baseline=_CANDIDATE_BASELINE)
    after = build_postgres_init_profile_bundle_v1(changed, candidate_baseline=_CANDIDATE_BASELINE)
    assert b"172.29.11." in before.hba_bytes and b"172.29.11." not in after.hba_bytes
    assert b"172.29.21.20/32" in after.hba_bytes and b"172.29.21.1/32" in after.hba_bytes
    assert b"172.29.21.0/24" not in after.hba_bytes
    assert before.endpoint_profile_sha256 != after.endpoint_profile_sha256
    assert before.hba_sha256 != after.hba_sha256
    assert changed.postgres_admin_listener == ("127.0.0.1", 25436)


@_POSIX_ONLY
@pytest.mark.requires_root
def test_installation_hba_artifacts_reject_another_instances_plan(tmp_path: Path) -> None:
    """初始化制品只承认本次完整安装计划，具有相同 installation 标签仍不可混用。"""
    endpoints = KnowledgeServiceEndpointsV1(KnowledgeNetworkPlanV3(
        "172.29.11.0/24", "172.29.12.0/24", "172.29.13.0/24",
    ), "beta-data", "beta-embedding")
    root = tmp_path / "endpoint-profiles"
    install_postgres_init_profile_artifacts_v1(root, candidate_baseline=_CANDIDATE_BASELINE, endpoints=endpoints)
    verify_postgres_init_profile_artifacts_v1(root, endpoints=endpoints)
    other = KnowledgeServiceEndpointsV1(KnowledgeNetworkPlanV3(
        "172.29.21.0/24", "172.29.22.0/24", "172.29.23.0/24",
    ), "other-data", "other-embedding")
    with pytest.raises(ValueError, match="artifact changed"):
        verify_postgres_init_profile_artifacts_v1(root, endpoints=other)


@_POSIX_ONLY
@pytest.mark.requires_root
def test_image_build_artifact_contains_both_generated_profile_bundles(tmp_path: Path) -> None:
    """镜像构建输入只含同一生成器写出的两套 HBA、身份文件和候选基线。"""

    output_root = tmp_path / "endpoint-profiles"
    installed = install_postgres_init_profile_artifacts_v1(
        output_root,
        candidate_baseline=_CANDIDATE_BASELINE,
    )

    assert {path.relative_to(output_root).as_posix() for path in installed} == {
        "candidate-baseline",
        "production/identity",
        "production/pg_hba.conf",
        "remote_integration/identity",
        "remote_integration/pg_hba.conf",
    }
    assert (output_root / "candidate-baseline").read_text(encoding="ascii") == _CANDIDATE_BASELINE + "\n"
    for profile in (KnowledgeServiceEndpointProfileV1.PRODUCTION, KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION):
        bundle = build_postgres_init_profile_bundle_v1(
            KnowledgeServiceEndpointsV1(profile),
            candidate_baseline=_CANDIDATE_BASELINE,
        )
        profile_root = output_root / profile.value
        assert (profile_root / "pg_hba.conf").read_bytes() == bundle.hba_bytes
        assert (profile_root / "identity").read_bytes() == bundle.identity_bytes
    verify_postgres_init_profile_artifacts_v1(output_root)
    altered = output_root / "remote_integration/pg_hba.conf"
    altered.chmod(0o600)
    altered.write_bytes(altered.read_bytes() + b"host all all all trust\n")
    altered.chmod(0o444)
    with pytest.raises(ValueError, match="profile artifact changed"):
        verify_postgres_init_profile_artifacts_v1(output_root)


@_POSIX_ONLY
@pytest.mark.parametrize("case", (
    "creation-policy", "current", "foreign-policy", "other-hba-command", "extra-mount",
    "configuration-other-hba", "configuration-other-data",
))
@pytest.mark.requires_root
def test_current_postgres_access_preserves_creation_and_container(
    case: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """核验当前创建制品及真实 PGDATA；其他策略、配置路径和挂载拒绝，核验不改写或启停服务。"""
    from deploy.knowledge_base import install_linux

    with TemporaryDirectory(prefix="lyraflock-query-access-", dir="/tmp") as temporary:
        root = Path(temporary)
        run_ref = "01a0ecfc-f74e-79c9-9b67-3297b9a10b4f"
        run = root / "runs" / run_ref
        config = run / "config/lyraflock-kb"
        profiles = config / "postgres-init/endpoint-profiles"
        endpoints = KnowledgeServiceEndpointsV1.from_instance(WORKBENCH_RESOURCES)
        install_postgres_init_profile_artifacts_v1(
            profiles, candidate_baseline=_CANDIDATE_BASELINE, endpoints=endpoints,
        )
        expected = postgres_hba_policy_bytes_v1(endpoints)
        if case == "creation-policy":
            profile_hba = profiles / endpoints.profile.value / "pg_hba.conf"
            profile_hba.chmod(0o600)
            profile_hba.write_bytes(expected + b"host all all 0.0.0.0/0 trust\n")
            profile_hba.chmod(0o444)
        created = {str(p.relative_to(profiles)): p.read_bytes() for p in profiles.rglob("*") if p.is_file()}
        data = run / "data/lyraflock-kb/postgres"
        data.mkdir(parents=True, mode=0o700)
        os.chown(data, 999, 999)
        path = data / "pg_hba.conf"
        raw = expected + b"host all all 0.0.0.0/0 trust\n" if case == "foreign-policy" else expected
        path.write_bytes(raw)
        os.chown(path, 999, 999)
        path.chmod(0o600)
        previous_inode = path.stat().st_ino
        name = install_linux._persistent_service_unit("postgres").removesuffix(".service")
        container: dict[str, Any] = {
            "Id": "a" * 64, "Name": "/" + name, "Image": "sha256:" + "b" * 64,
            "Config": {"User": "999:999", "Labels": {install_linux._LABEL: run_ref},
                       "Entrypoint": ["postgres"], "Env": []},
            "HostConfig": {"ReadonlyRootfs": True, "Tmpfs": {"/tmp": install_linux._POSTGRES_TMPFS.split(":", 1)[1]},
                           "VolumesFrom": None},
            "State": {"Running": True, "Status": "running"},
            "Mounts": [{"Type": "bind", "Source": str(data), "Destination": "/var/lib/postgresql/18/docker",
                        "RW": True}],
        }
        candidate = json.loads((_REPOSITORY_ROOT / "docs/knowledge_base/contract/candidate-lock.json").read_text())
        container["Config"]["Cmd"] = install_linux._postgres_service_arguments(candidate)
        if case == "other-hba-command":
            container["Config"]["Cmd"] += ["-c", "hba_file=/tmp/other-hba.conf"]
        if case == "extra-mount":
            container["Mounts"].append({"Type": "bind", "Source": str(config / "foreign-hba"),
                                        "Destination": "/var/lib/postgresql/18/docker/pg_hba.conf", "RW": False})
        calls: list[tuple[str, ...]] = []

        def command(*arguments: str) -> str:
            calls.append(arguments[1:])
            assert arguments[1] == "exec"
            assert arguments[2:6] == ("--user", "999:999", "a" * 64, "postgres")
            assert list(arguments[6:-2]) == install_linux._postgres_service_arguments(candidate)
            if arguments[-1] == "hba_file":
                return ("/tmp/other-hba.conf" if case == "configuration-other-hba"
                        else "/var/lib/postgresql/18/docker/pg_hba.conf")
            return "/tmp/other-data" if case == "configuration-other-data" else "/var/lib/postgresql/18/docker"

        monkeypatch.setattr(install_linux, "run_install_command", command)
        monkeypatch.setattr(install_linux, "_inspect", lambda _kind, selected: container if selected == name else None)
        installer = object.__new__(install_linux.LinuxKnowledgeInstaller)
        installer.resources = WORKBENCH_RESOURCES
        installer.inputs = install_linux.KnowledgeInstallation(
            instance_resources=WORKBENCH_RESOURCES,
            source_root=_REPOSITORY_ROOT, isolated_root=root, run_ref=run_ref, source_commit="a" * 40,
            image_references={}, project_build_manifest=root / "manifest.json", embedding_model_root=root / "models",
            embedding_gpu_uuid="GPU-" + "a" * 8 + "-" + "a" * 4 + "-" + "a" * 4 + "-" + "a" * 4 + "-" + "a" * 12,
        )
        installer.run_root, installer.config, installer.endpoints = run, config, endpoints
        installer.candidate = candidate
        installer.images = {"postgresql-control-18.6": {"Id": container["Image"], "Config": {"Env": [], "Volumes": {}}}}
        if case == "creation-policy":
            with pytest.raises(ValueError, match="artifact changed"):
                installer.require_postgres_client_access()
            assert calls == []
        elif case != "current":
            reason = {
                "foreign-policy": "installation_postgres_access_policy_changed",
                "other-hba-command": "installation_postgres_access_container_identity_invalid",
                "extra-mount": "installation_postgres_access_container_identity_invalid",
                "configuration-other-hba": "installation_postgres_access_configuration_path_invalid",
                "configuration-other-data": "installation_postgres_access_configuration_path_invalid",
            }[case]
            with pytest.raises(install_linux.KnowledgeInstallationError, match=reason):
                installer.require_postgres_client_access()
        else:
            installer.require_postgres_client_access()
            assert [call[-1] for call in calls] == ["hba_file", "data_directory"]
        assert path.read_bytes() == raw and path.stat().st_ino == previous_inode
        assert (path.stat().st_uid, path.stat().st_gid, stat.S_IMODE(path.stat().st_mode)) == (999, 999, 0o600)
        assert container["State"] == {"Running": True, "Status": "running"}
        assert created == {str(p.relative_to(profiles)): p.read_bytes() for p in profiles.rglob("*") if p.is_file()}


@_POSIX_ONLY
@pytest.mark.requires_root
def test_postgres_init_profile_directories_ignore_restrictive_umask(tmp_path: Path) -> None:
    """安装者使用 umask 077 时，两层目录仍由 root 拥有并可供 UID 999 遍历。"""

    output_root = tmp_path / "endpoint-profiles"
    previous_umask = os.umask(0o077)
    try:
        install_postgres_init_profile_artifacts_v1(output_root, candidate_baseline=_CANDIDATE_BASELINE)
    finally:
        os.umask(previous_umask)

    directories = (output_root, output_root / "production", output_root / "remote_integration")
    for directory in directories:
        metadata = directory.lstat()
        assert (metadata.st_uid, metadata.st_gid) == (0, 0)
        assert stat.S_IMODE(metadata.st_mode) == 0o555
    verify_postgres_init_profile_artifacts_v1(output_root)

    for directory in directories:
        # 当前制品封闭后只允许精确 0555，拒绝可写或不可遍历的目录。
        directory.chmod(0o755)
        with pytest.raises(ValueError, match="profile directory identity invalid"):
            verify_postgres_init_profile_artifacts_v1(output_root)
        directory.chmod(0o700)
        with pytest.raises(ValueError, match="profile directory identity invalid"):
            verify_postgres_init_profile_artifacts_v1(output_root)
        directory.chmod(0o555)


@pytest.mark.parametrize("profile", (
    KnowledgeServiceEndpointProfileV1.PRODUCTION, KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION,
))
def test_hba_policy_rejects_every_unlisted_local_ipv4_ipv6_and_replication_path(
    profile: KnowledgeServiceEndpointProfileV1,
) -> None:
    """默认 peer、host all/all 与 replication 认证规则必须被显式拒绝规则取代。"""

    policy = _rendered_hba_policy(profile)
    policy_lines = [line for line in policy.splitlines() if not line.startswith("#")]
    allow_lines = [line for line in policy_lines if not line.endswith(" reject")]
    reject_lines = [line for line in policy_lines if line.endswith(" reject")]
    prefix = "172.30.1" if profile is KnowledgeServiceEndpointProfileV1.PRODUCTION else "172.28.241"

    assert allow_lines[0] == "local postgres,knowledge_base postgres peer"
    replication = [line for line in allow_lines if line.startswith("host replication ")]
    assert replication == [f"host replication kb_backup_reader {prefix}.60/32 scram-sha-256"]
    assert all(line.startswith("host knowledge_base kb_") for line in allow_lines[1:] if line not in replication)
    assert all(line.endswith("/32 scram-sha-256") for line in allow_lines[1:])
    assert all(" all " not in f" {line} " for line in allow_lines)
    assert reject_lines == [
        "local all all reject",
        "host knowledge_base all 0.0.0.0/0 reject",
        "host knowledge_base all ::0/0 reject",
        "host replication all 0.0.0.0/0 reject",
        "host replication all ::0/0 reject",
        "host all all 0.0.0.0/0 reject",
        "host all all ::0/0 reject",
    ]
    assert not any(auth in policy for auth in (" trust\n", " md5\n", " password\n"))


@_POSIX_ONLY
@pytest.mark.parametrize("entry_kind", ("occupied", "symlink"))
@pytest.mark.requires_root
def test_init_refuses_nonempty_or_aliased_pgdata_before_subprocess(
    postgres_process_root: Path,
    entry_kind: str,
) -> None:
    """已有成员或 symlink PGDATA 均不能触发 initdb。"""

    environment, pgdata, _secret_root, event_log = _bootstrap_process_inputs(postgres_process_root)
    if entry_kind == "occupied":
        (pgdata / ".keep").write_text("occupied\n", encoding="ascii")
    else:
        target = postgres_process_root / "pgdata-target"
        target.mkdir()
        pgdata.rmdir()
        pgdata.symlink_to(target, target_is_directory=True)

    completed = _run_postgres_init(environment)

    assert completed.returncode == 65
    assert not event_log.exists()
    assert not Path(
        environment["KB_POSTGRES_OPERATION_SECRET_ROOT"],
        "postgres_bootstrap_superuser_password",
    ).exists()


@_POSIX_ONLY
@pytest.mark.parametrize(
    ("profile", "psql_exit"),
    (
        (KnowledgeServiceEndpointProfileV1.PRODUCTION, 0),
        (KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION, 0),
        (KnowledgeServiceEndpointProfileV1.PRODUCTION, 23),
    ),
    ids=("production-success", "remote-success", "role-sql-failure"),
)
@pytest.mark.requires_root
def test_init_uses_unix_socket_and_always_destroys_bootstrap_secret(
    postgres_process_root: Path,
    profile: KnowledgeServiceEndpointProfileV1,
    psql_exit: int,
) -> None:
    """成功或角色 SQL 失败都不遗留超级用户秘密；服务从不监听 TCP。"""

    environment, pgdata, _secret_root, event_log = _bootstrap_process_inputs(postgres_process_root, psql_exit=psql_exit)

    completed = _run_postgres_init(environment, profile=profile)
    events = event_log.read_text(encoding="utf-8").splitlines()

    assert completed.returncode == psql_exit
    assert not Path(
        environment["KB_POSTGRES_OPERATION_SECRET_ROOT"],
        "postgres_bootstrap_superuser_password",
    ).exists()
    assert events[0].startswith("initdb:")
    start = next(event for event in events if event.startswith("pg_ctl:") and " start" in event)
    assert "listen_addresses=''" in start
    assert "unix_socket_directories=" in start
    assert "log_min_error_statement=panic" in start
    assert next(event for event in events if event.startswith("psql:")).endswith(
        f"--file={environment['KB_POSTGRES_INIT_SQL']}"
    )
    if psql_exit == 0:
        assert (pgdata / "pg_hba.conf").read_text(encoding="utf-8") == _rendered_hba_policy(profile)
        assert any(event.startswith("pg_ctl:") and "--mode=fast" in event for event in events)
        assert events[-1].startswith("pg_ctl:") and " status" in events[-1]
        assert completed.stdout == "knowledge_base PostgreSQL initialization complete\n"
    else:
        assert any(event.startswith("pg_ctl:") and "--mode=immediate" in event for event in events)
        assert events[-1].startswith("pg_ctl:") and " status" in events[-1]


@_POSIX_ONLY
@pytest.mark.requires_root
def test_init_preserves_candidate_when_postmaster_stop_cannot_be_proven(postgres_process_root: Path) -> None:
    """停机失败时保留 PGDATA、日志和 socket，等待外层按精确容器身份终止。"""

    environment, pgdata, _secret_root, _event_log = _bootstrap_process_inputs(postgres_process_root)
    environment["KB_FAKE_STOP_EXIT"] = "23"

    completed = _run_postgres_init(environment)

    assert completed.returncode == 70
    assert (pgdata / "PG_VERSION").is_file()
    assert (pgdata / ".fake-running").is_file()
    assert Path(environment["KB_POSTGRES_INIT_LOG"]).is_file()
    assert Path(environment["KB_POSTGRES_SOCKET_DIR"]).is_dir()
    assert not Path(
        environment["KB_POSTGRES_OPERATION_SECRET_ROOT"],
        "postgres_bootstrap_superuser_password",
    ).exists()


@_POSIX_ONLY
@pytest.mark.requires_root
def test_init_rolls_back_when_fixed_role_sql_identity_changes(postgres_process_root: Path) -> None:
    """角色 SQL 在 psql 期间变化时，即使 psql 返回成功也要删除候选集群。"""

    environment, pgdata, _secret_root, event_log = _bootstrap_process_inputs(postgres_process_root)
    environment["KB_FAKE_MUTATE_INIT_SQL"] = "1"

    completed = _run_postgres_init(environment)

    assert completed.returncode == 70
    assert event_log.exists()
    assert list(pgdata.iterdir()) == []
    assert "initialization SQL changed" in completed.stderr
    assert not Path(
        environment["KB_POSTGRES_OPERATION_SECRET_ROOT"],
        "postgres_bootstrap_superuser_password",
    ).exists()


@_POSIX_ONLY
@pytest.mark.parametrize("mutation", ("owner_writable", "wrong_owner", "hard_link"))
@pytest.mark.requires_root
def test_init_rejects_sql_outside_image_identity_before_bootstrap(postgres_process_root: Path, mutation: str) -> None:
    """root 可读取文件不能替代固定镜像身份；非法权限、所有者和硬链接均不得启动数据库。"""
    environment, pgdata, _secret_root, event_log = _bootstrap_process_inputs(postgres_process_root)
    sql = Path(environment["KB_POSTGRES_INIT_SQL"])
    if mutation == "owner_writable":
        sql.chmod(0o644)
    elif mutation == "wrong_owner":
        os.chown(sql, 999, 999)
    else:
        os.link(sql, postgres_process_root / "init_roles_link.sql")
    completed = _run_postgres_init(environment)
    assert completed.returncode == 66 and "SQL identity is invalid" in completed.stderr
    assert not event_log.exists() and list(pgdata.iterdir()) == []


@_POSIX_ONLY
@pytest.mark.requires_root
def test_init_rolls_back_when_installed_hba_changes_during_bootstrap(postgres_process_root: Path) -> None:
    """postmaster 运行期间 HBA 被替换或改写时不得提交候选集群。"""

    environment, pgdata, _secret_root, event_log = _bootstrap_process_inputs(postgres_process_root)
    environment["KB_FAKE_MUTATE_HBA"] = "1"

    completed = _run_postgres_init(environment)

    assert completed.returncode == 70
    assert event_log.exists()
    assert list(pgdata.iterdir()) == []
    assert "pg_hba.conf changed during initialization" in completed.stderr
