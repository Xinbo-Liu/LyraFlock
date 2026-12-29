"""为 GitHub 托管运行器创建仅属于本轮的真实 PostgreSQL 测试集群。"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import secrets
import shutil
import subprocess
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

from agent_contracts.deployment.postgres_roles import application_role_contracts
from scripts.operations.runtime.application_postgres import plan_application_roles
from tests.postgres_resources import TEST_CLUSTER_ADMIN, PostgresTestScope, cluster_identity_grant
from tests.postgres_resources import run_postgres_docker as _docker


def _private_json(path: Path, value: object) -> None:
    """排他创建仅当前用户可读取的测试绑定，绝不回显凭据。"""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, sort_keys=True)


def locked_postgres_image(repository: Path) -> str:
    """从两份原锁核对同一平台 manifest，再使用锁定的原始镜像仓库。"""
    supply = json.loads((repository / "release/supply-chain.lock.json").read_text(encoding="utf-8"))
    candidate = json.loads(
        (repository / "docs/knowledge_base/contract/candidate-lock.json").read_text(encoding="utf-8")
    )
    locked = supply["container_images"]["application_postgres"].rsplit("@", 1)[-1]
    if not isinstance(locked, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", locked) is None:
        raise ValueError("应用 PostgreSQL 镜像摘要非法")
    matches = [
        row["artifact"]
        for row in candidate["components"].values()
        if row.get("champion_role_code") == "control_database"
        and row.get("artifact", {}).get("linux_amd64_manifest_digest") == locked
    ]
    if len(matches) != 1:
        raise ValueError("应用 PostgreSQL 与候选原锁的平台镜像不一致")
    reference = matches[0]["reference"]
    if not isinstance(reference, str) or re.fullmatch(r"postgres:[A-Za-z0-9_.-]+", reference) is None:
        raise ValueError("测试 PostgreSQL 原始镜像仓库非法")
    return reference.split(":", 1)[0] + "@" + locked


def _client_network(value: object) -> tuple[str, str]:
    """仅接受 Docker 本轮私有 IPv4 网段，限制复制连接的来源范围。"""
    if not isinstance(value, dict) or len(value) != 1:
        raise ValueError("CI PostgreSQL 网络身份不唯一")
    network = next(iter(value.values()))
    if not isinstance(network, dict):
        raise ValueError("CI PostgreSQL 网络信息非法")
    prefix = network.get("IPPrefixLen")
    if type(prefix) is not int or not 16 <= prefix <= 30:
        raise ValueError("CI PostgreSQL 网络掩码非法")
    host = ipaddress.IPv4Address(network.get("IPAddress"))
    subnet = ipaddress.IPv4Network(f"{host}/{prefix}", strict=False)
    if not subnet.is_private:
        raise ValueError("CI PostgreSQL 网络必须为私有地址")
    return str(host), str(subnet)


def _root_and_identity(root: Path) -> tuple[Path, str, str]:
    """只接受托管运行器本轮的新目录和明确的数字运行身份。"""
    run_id, attempt = os.environ.get("GITHUB_RUN_ID", ""), os.environ.get("GITHUB_RUN_ATTEMPT", "")
    if (
        os.name != "posix"
        or os.environ.get("GITHUB_ACTIONS") != "true"
        or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"
        or re.fullmatch(r"[1-9][0-9]*", run_id) is None
        or re.fullmatch(r"[1-9][0-9]*", attempt) is None
    ):
        raise ValueError("CI PostgreSQL 只能在明确的 GitHub 托管运行中创建")
    parent = Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)
    expected = parent / f"lyraflock-test-postgres-{run_id}-{attempt}"
    if not root.is_absolute() or root != expected or root.parent.resolve(strict=True) != parent:
        raise ValueError("CI PostgreSQL 测试根与本轮运行不符")
    return root, run_id, attempt


def _remove_resources(docker: str, container_ids: list[str], network_id: str) -> None:
    """独立回收已取得的本轮资源，全部尝试后再报告首次清理失败。"""
    failure: Exception | None = None
    operations = [(identifier, ["rm", "--force", "--volumes"]) for identifier in reversed(container_ids)]
    operations.append((network_id, ["network", "rm"]))
    for reference, arguments in operations:
        if re.fullmatch(r"[0-9a-f]{64}", reference) is None:
            continue
        try:
            _docker(docker, *arguments, reference)
        except Exception as error:
            if failure is None:
                failure = error
    if failure is not None:
        raise failure


def _start_resource(
    root: Path, *, scope: PostgresTestScope, docker: str, image: str, network_id: str,
    run_id: str, attempt: str, created: list[str],
) -> dict[str, Any]:
    """准备一种用途的独立服务；先登记容器 ID，再核验就绪和最小测试授权。"""
    root.mkdir(mode=0o700)
    pgdata, secrets_root = root / "pgdata", root / "secrets"
    secrets_root.mkdir(mode=0o700)
    password_file = secrets_root / "bootstrap-password"
    descriptor = os.open(password_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="ascii") as stream:
        stream.write(secrets.token_urlsafe(48))

    data_directory = "/var/lib/postgresql/data"
    uid, gid = os.getuid(), os.getgid()
    if scope == "exclusive_cluster":
        pgdata.mkdir(mode=0o700)
        storage = ("--mount", f"type=bind,src={pgdata},dst={data_directory}")
    else:
        storage = ("--tmpfs", f"{data_directory}:rw,nosuid,nodev,noexec,uid={uid},gid={gid},mode=0700,size=1g")
    alias = "postgres-" + scope.replace("_", "-")
    container_id = _docker(
        docker, "run", "--detach", "--name", f"lyraflock-ci-pg-{run_id}-{attempt}-{scope}",
        "--network", network_id, "--network-alias", alias,
        "--publish", "127.0.0.1::5432", "--user", f"{uid}:{gid}",
        "--memory", "2g", "--cpus", "2", "--pids-limit", "256",
        *storage,
        "--mount", f"type=bind,src={password_file},dst=/run/secrets/cluster-password,readonly",
        "--env", f"PGDATA={data_directory}", "--env", f"POSTGRES_USER={TEST_CLUSTER_ADMIN}",
        "--env", "POSTGRES_DB=postgres", "--env", "POSTGRES_PASSWORD_FILE=/run/secrets/cluster-password",
        "--env", "POSTGRES_INITDB_ARGS=--data-checksums --auth-host=scram-sha-256",
        image, "postgres", "-c", "max_connections=64", "-c", "shared_buffers=256MB",
        "-c", "checkpoint_timeout=30s",
        "-c", "wal_recycle=off", "-c", "wal_init_zero=on", "-c", "log_statement=none",
    )
    if not re.fullmatch(r"[0-9a-f]{64}", network_id) or not re.fullmatch(r"[0-9a-f]{64}", container_id):
        raise ValueError("CI PostgreSQL Docker 资源身份非法")
    created.append(container_id)
    deadline = time.monotonic() + 60
    while True:
        # 镜像初始化期间的临时进程只监听 Unix socket；必须等正式服务的 TCP 端口就绪。
        ready = subprocess.run(
            (docker, "exec", container_id, "pg_isready", "-h", "127.0.0.1", "-p", "5432",
             "-U", TEST_CLUSTER_ADMIN, "-d", "postgres"),
            capture_output=True, timeout=3, check=False,
        )
        if ready.returncode == 0:
            break
        if time.monotonic() >= deadline:
            raise RuntimeError("CI PostgreSQL 在限定时间内未就绪")
        time.sleep(0.5)
    port_output = _docker(docker, "port", container_id, "5432/tcp")
    match = re.fullmatch(r"127\.0\.0\.1:([1-9][0-9]*)", port_output)
    if match is None or not 1 <= int(match[1]) <= 65535:
        raise ValueError("CI PostgreSQL 本机端口身份非法")
    networks = json.loads(
        _docker(docker, "inspect", "--format", "{{json .NetworkSettings.Networks}}", container_id)
    )
    client_hostaddr, client_subnet = _client_network(networks)

    plan = plan_application_roles(
        deployment_kind="workbench", instance_id=f"pg-test-ci-{run_id}-main",
        database_id=f"database_ci_{run_id}_{scope}_test", storage_generation="generation_postgres_test",
        database_name=f"application_{scope}_test", host="localhost", hostaddr="127.0.0.1",
        port=int(match[1]), sslmode="disable",
    )
    statements = list(plan.cluster_statements)
    if scope == "exclusive_cluster":
        statements.append(f"GRANT pg_checkpoint TO {plan.roles['migration']}")
    else:
        # 数据库级资源不授予物理测试权限；周期检查点由服务自身完成。
        statements.extend(f"REVOKE pg_checkpoint FROM {plan.roles[key]}"
                          for key, (_domain, purpose) in application_role_contracts("workbench").items()
                          if purpose == "maintenance")
        statements.append(f"ALTER ROLE {plan.roles['backup']} NOREPLICATION")
    _docker(docker, "exec", "-i", container_id, "psql", "-X", "-v", "ON_ERROR_STOP=1",
            "-U", TEST_CLUSTER_ADMIN, "-d", "postgres", sql=";\n".join(statements) + ";\n")
    grants = [cluster_identity_grant(plan.roles["migration"])]
    if scope == "exclusive_cluster":
        maintenance = ",".join(plan.roles[key] for key, (_domain, purpose)
                               in application_role_contracts("workbench").items()
                          if purpose == "maintenance")
        grants.append(f"GRANT EXECUTE ON FUNCTION pg_catalog.pg_switch_wal() TO {maintenance}")
    _docker(docker, "exec", "-i", container_id, "psql", "-X", "-v", "ON_ERROR_STOP=1",
            "-U", TEST_CLUSTER_ADMIN, "-d", plan.database_name,
            sql=";\n".join(grants) + ";\n")
    if scope == "exclusive_cluster":
        # 只有物理集群向本轮短寿命备份客户端开放复制连接。
        with (pgdata / "pg_hba.conf").open("a", encoding="ascii") as hba:
            hba.write(f"\nhost replication {plan.roles['backup']} {client_subnet} scram-sha-256\n")
            hba.flush()
            os.fsync(hba.fileno())
        reloaded = _docker(
            docker, "exec", container_id, "psql", "-X", "-A", "-t", "-v", "ON_ERROR_STOP=1",
            "-U", TEST_CLUSTER_ADMIN, "-d", "postgres", "-c", "SELECT pg_reload_conf()",
        )
        if reloaded != "t":
            raise RuntimeError("CI PostgreSQL 复制访问规则未重新加载")
    paths = {}
    for key, profile in plan.profiles.items():
        path = secrets_root / f"{key}.json"
        _private_json(path, {"format": "lyraflock-application-postgres-v1", **asdict(profile)})
        paths["admin" if key == "migration" else key] = str(path)
    system_identifier = _docker(
        docker, "exec", container_id, "psql", "-X", "-A", "-t", "-v", "ON_ERROR_STOP=1",
        "-U", TEST_CLUSTER_ADMIN, "-d", "postgres", "-c",
        "SELECT system_identifier::text FROM pg_catalog.pg_control_system()",
    )
    if re.fullmatch(r"[1-9][0-9]{0,19}", system_identifier) is None:
        raise ValueError("CI PostgreSQL 集群标识非法")
    binding: dict[str, Any] = {
        "profiles": paths, "system_identifier": system_identifier,
    }
    if scope == "exclusive_cluster":
        tools_file = root / "backup-tools.json"
        _private_json(tools_file, {
            "schema": "lyraflockPostgresBackupTestTools/v1", "docker_executable": docker, "image": image,
            "network": f"lyraflock-ci-pg-{run_id}-{attempt}", "client_host": alias,
            "client_hostaddr": client_hostaddr, "client_port": 5432,
            "container_prefix": f"cipg-{run_id}-{attempt}-", "container_user": f"{os.getuid()}:{os.getgid()}",
        })
        binding.update(pgdata_volume=str(pgdata), backup_tools_file=str(tools_file))
    else:
        binding["template_container"] = container_id
    return binding


def start(root: Path, repository: Path) -> None:
    """分别准备数据库级和物理集群级资源；失败只回收已登记的本轮完整 ID。"""
    root, run_id, attempt = _root_and_identity(root)
    docker = shutil.which("docker")
    if docker is None or os.getuid() == 0:
        raise ValueError("CI PostgreSQL 需要非 root 运行用户和 Docker")
    root.mkdir(mode=0o700)
    image = locked_postgres_image(repository)
    network_id = ""
    created: list[str] = []
    try:
        _docker(docker, "pull", image, timeout=300)
        network_id = _docker(docker, "network", "create", f"lyraflock-ci-pg-{run_id}-{attempt}")
        if re.fullmatch(r"[0-9a-f]{64}", network_id) is None:
            raise ValueError("CI PostgreSQL 网络身份非法")
        resources = {}
        scopes: tuple[PostgresTestScope, ...] = ("database", "exclusive_cluster")
        for scope in scopes:
            resources[scope] = {"main": _start_resource(
                root / scope, scope=scope, docker=docker, image=image, network_id=network_id,
                run_id=run_id, attempt=attempt, created=created,
            )}
        _private_json(root / "test-bindings.json", {"format": "lyraflock-postgres-tests-v2", "resources": resources})
        _private_json(root / "resources.json", {"containers": created, "network": network_id})
    except BaseException as error:
        try:
            _remove_resources(docker, created, network_id)
        except Exception:
            error.add_note("CI PostgreSQL 的本轮资源未完全回收。")
        raise


def stop(root: Path) -> None:
    """按本轮清单回收容器及其匿名卷，再移除测试网络。"""
    root, _, _ = _root_and_identity(root)
    docker = shutil.which("docker")
    if docker is None:
        raise ValueError("CI PostgreSQL 清理需要 Docker")
    resources = json.loads((root / "resources.json").read_text(encoding="utf-8"))
    if (set(resources) != {"containers", "network"} or not isinstance(resources["containers"], list)
            or len(resources["containers"]) != 2 or len(set(resources["containers"])) != 2 or any(
        not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None
        for value in (*resources["containers"], resources["network"])
    )):
        raise ValueError("CI PostgreSQL 资源清单非法")
    _remove_resources(docker, resources["containers"], resources["network"])


def main() -> None:
    """按显式操作创建或回收本轮隔离 PostgreSQL。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("start", "stop"))
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()
    if args.operation == "start":
        start(args.root, Path(__file__).resolve().parents[1])
    else:
        stop(args.root)


if __name__ == "__main__":
    main()
