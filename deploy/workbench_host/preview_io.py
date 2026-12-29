"""宿主资料读取入口按安装绑定定位空间和材料。"""

import json
import os
import signal
import sys
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO

from agent_contracts.deployment.runtime_layout import KNOWLEDGE_CANDIDATE_LOCK_PATH, KNOWLEDGE_CAS_ROOT_PATH
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.knowledge.primitives import require_uuidv7_v1
from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
from knowledge_base.adapters.filesystem.materials import open_verified_original, read_material_batch
from knowledge_base.domain.foundation.cas_space import canonical_space_cas_leaf_v1


def stream_cas_original(
    *, root: Path, owner_uid: int, items: object, output: BinaryIO, verified: Callable[[], object] | None = None
) -> None:
    """按宿主管道协议发送已核验的元数据及原件。"""
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict) or set(items[0]) != {"digest"}:
        raise ValueError("original_object_invalid")
    digest = items[0]["digest"]
    with open_verified_original(root=root, owner_uid=owner_uid, digest=digest) as opened:
        output.write((json.dumps({"size_bytes": opened.size_bytes, "digest": digest}) + "\n").encode())
        output.flush()
        # 原件已核验；慢速下载的管道背压不占用元数据处理时限，调用方负责空闲超时和断连取消。
        if verified is not None:
            verified()
        for part in opened.iter_chunks():
            output.write(part)
        output.flush()


def main(*, installation_file: Path) -> int:
    """只接受固定空间 UUID 与有界请求；普通读取限八秒，原件核验后解除计时并流式交付。"""
    import pwd

    from app.composition.workbench.installation import knowledge_host, load_bound_installation
    from knowledge_base.adapters.execution.deployment_paths import bind_isolated_deployment_paths_v1

    if sys.platform != "linux" or os.geteuid() != 0 or len(sys.argv) != 2:
        return 2

    def expired(_signal: int, _frame: object) -> None:
        raise TimeoutError("source_preview_deadline_exhausted")

    signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, 8)
    try:
        installation = load_bound_installation(installation_file)
        if os.environ.get("SUDO_UID") is not None and os.environ["SUDO_UID"] != str(
            pwd.getpwnam(installation.application_instance_resources.service("backend")[1]).pw_uid
        ):
            return 2
        require_uuidv7_v1(sys.argv[1], field_name="space_ref")
        with bind_isolated_deployment_paths_v1(**knowledge_host(installation)) as paths:
            candidate = loads_strict_json(read_trusted_root_regular_v1(
                paths.host_path(Path(KNOWLEDGE_CANDIDATE_LOCK_PATH)), mode=0o444, maximum_bytes=4 * 1024 * 1024,
                approved_root=paths.approved_root,
            ).decode("utf-8"))
            if not isinstance(candidate, dict):
                return 2
            owner: object = candidate
            for field in ("fixed_policies", "deployment", "services", "kb-import-build-worker", "uid"):
                if not isinstance(owner, dict):
                    return 2
                owner = owner[field]
            if type(owner) is not int or not 1 <= owner <= 65535:
                return 2
            raw = sys.stdin.buffer.read(4097)
            if len(raw) > 4096:
                return 2
            payload = json.loads(raw)
            if not isinstance(payload, dict) or set(payload) != {"purpose", "items"}:
                return 2
            root = paths.host_path(Path(KNOWLEDGE_CAS_ROOT_PATH)) / canonical_space_cas_leaf_v1(sys.argv[1])
            if payload["purpose"] == "original":
                stream_cas_original(
                    root=root,
                    owner_uid=owner,
                    items=payload["items"],
                    output=sys.stdout.buffer,
                    verified=lambda: signal.setitimer(signal.ITIMER_REAL, 0),
                )
                return 0
            result = read_material_batch(root=root, owner_uid=owner, request=payload, candidate=candidate,
                                         model_path=lambda mount: paths.host_path(Path(mount["host_source"])))
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (OSError, ValueError, RuntimeError, TypeError, KeyError):
        print("source_preview_content_unavailable", file=sys.stderr)
        return 1
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
