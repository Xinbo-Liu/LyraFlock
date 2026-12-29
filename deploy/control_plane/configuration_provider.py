"""在共享推理节点核对机器和容器身份，为指定分片生成只读回执。"""

import datetime
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

PROVIDER_OBSERVATION_SCHEMA = "lyraflockProviderObservation/v2"
HEALTHY_STATES = ("none", "healthy")


def observation_time(value: object) -> datetime.datetime:
    if not isinstance(value, str):
        raise ValueError("provider_timestamp_invalid")
    # Docker 的 UTC 时间可带 9 位小数，节点的 Python 3.8 只支持微秒。
    normalized = re.sub(r"(\.\d{6})\d+(?=Z|[+-])", r"\1", value).replace("Z", "+00:00")
    result = datetime.datetime.fromisoformat(normalized)
    if result.tzinfo is None:
        raise ValueError("provider_timestamp_timezone_missing")
    return result


def validate_observed_role(role: object, owner: "dict[str, Any]", observed_at: datetime.datetime) -> None:
    if (not isinstance(role, dict) or set(role) != {"container_id", "image", "started_at", "health"}
            or owner["kind"] != "external" or role["image"] != owner["image"]
            or not isinstance(role["container_id"], str) or not re.fullmatch("[0-9a-f]{64}", role["container_id"])
            or role["health"] not in HEALTHY_STATES or observation_time(role["started_at"]) > observed_at):
        raise ValueError("provider_role_evidence_invalid")


def verify_provider_node(package: "dict[str, Any]", machine: str) -> "dict[str, Any]":
    node = package["node"]
    raw = json.dumps(node, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    if (package["schema"] != "lyraflockNodePlan/v1" or node["machine_id"] != machine
            or node["scope"] != "inference" or node["projects"] or not node["providers"]
            or package["node_digest"] != "sha256:" + hashlib.sha256(raw).hexdigest()):
        raise ValueError("provider_node_identity_or_digest_invalid")
    from agent_contracts.deployment.docker_engine import DockerEngine
    from scripts.operations.edge_security.engine_control import verify_engine

    registration = DockerEngine.parse(node.get("docker_engine"))
    verify_engine(registration)
    roles = {}
    for ref, owner in node["providers"].items():
        if owner["kind"] != "external" or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", owner["container"]):
            raise ValueError("provider_node_owner_invalid")
        output = (
            subprocess.check_output(
                [
                    "docker",
                    *registration.cli_host_arguments,
                    "inspect",
                    "--type",
                    "container",
                    "--format",
                    '{{.Id}} {{.Image}} {{.State.Running}} {{.State.Paused}} {{.State.Restarting}} '
                    '{{.State.StartedAt}} '
                    '{{with index .State "Health"}}{{.Status}}{{else}}none{{end}}',
                    owner["container"],
                ],
                timeout=10,
            )
            .decode()
            .strip()
            .split()
        )
        if len(output) != 7 or output[1] != owner["image"] or output[2:5] != ["true", "false", "false"]:
            raise ValueError("provider_node_runtime_changed")
        roles[ref] = {"container_id":output[0], "image":output[1], "started_at":output[5], "health":output[6]}
    observed_at = datetime.datetime.now(datetime.timezone.utc)
    for ref, role in roles.items():
        validate_observed_role(role, node["providers"][ref], observed_at)
    return {"schema":PROVIDER_OBSERVATION_SCHEMA,"machine_id":machine,"node":node["node"],
        "configuration_digest":package["configuration_digest"],"node_digest":package["node_digest"],
        "observed_at":observed_at.isoformat(),"roles":roles}


if __name__ == "__main__":
    if "__file__" in globals():
        here = Path(__file__).resolve()
        sys.path[:0] = [str(here.parents[2]), str(here.parents[2] / "src")]
    if len(sys.argv) == 3 and sys.argv[1] == "--emit-script":
        # 将只读程序和本节点分片放进一次标准输入；共享主机只需 python3 和 Docker。
        package = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
        if package["node"]["scope"] != "inference" or package["node"]["projects"]:
            raise ValueError("provider_node_scope_invalid")
        encoded = json.dumps(package, ensure_ascii=True, separators=(",", ":"))
        from deploy.control_plane.node_probe_script import remote_node_script

        print(remote_node_script(Path(__file__), (), encoded))
    elif len(sys.argv) == 1:
        from agent_contracts.deployment.node_identity import local_node_identity

        package = json.load(sys.stdin)
        machine = local_node_identity((package["node"]["machine_id"],))
        print(json.dumps(verify_provider_node(package, machine), sort_keys=True))
    else:
        raise SystemExit("usage: configuration_provider.py [--emit-script node-plan.json]")
