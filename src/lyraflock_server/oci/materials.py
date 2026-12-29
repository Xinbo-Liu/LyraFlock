"""通过实例私有端口交付已按空间授权的原件和材料。"""

import json
from pathlib import Path

from agent_contracts.deployment.instance_spec import decode_configuration_object
from agent_contracts.deployment.runtime_layout import KNOWLEDGE_CANDIDATE_LOCK_PATH, KNOWLEDGE_CAS_ROOT_PATH
from agent_contracts.observability.failure_location import write_failure_location_v1
from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
from knowledge_base.adapters.filesystem.materials import open_verified_original, read_material_batch
from knowledge_base.domain.build.build_broker import IMPORT_BUILD_WORKER_UID_V1
from knowledge_base.domain.foundation.cas_space import canonical_space_cas_leaf_v1
from lyraflock_server.oci.unix_http import PortRequest, read_json, serve_port


class MaterialsRequest(PortRequest):
    def do_POST(self) -> None:
        fields = {"/batch": {"space_ref", "request"}, "/original": {"space_ref", "digest"}}
        if self.path not in fields:
            self.send_error(404)
            return
        try:
            body = read_json(self, maximum=16384)
            if not isinstance(body, dict) or set(body) != fields[self.path]:
                raise ValueError("workbench_material_request_invalid")
            root = Path(KNOWLEDGE_CAS_ROOT_PATH) / canonical_space_cas_leaf_v1(body["space_ref"])
        except (TypeError, ValueError):
            self.send_error(400)
            return
        started = False
        try:
            if self.path == "/original":
                with open_verified_original(
                    root=root, owner_uid=IMPORT_BUILD_WORKER_UID_V1, digest=body["digest"],
                ) as original:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(original.size_bytes))
                    self.send_header("X-Content-Digest", body["digest"])
                    self.end_headers()
                    started = True
                    for chunk in original.iter_chunks():
                        self.wfile.write(chunk)
                return
            contract = decode_configuration_object(read_trusted_root_regular_v1(
                Path(KNOWLEDGE_CANDIDATE_LOCK_PATH), mode=0o444, maximum_bytes=4 * 1024 * 1024,
            ).decode("utf-8"))
            result = read_material_batch(root=root, owner_uid=IMPORT_BUILD_WORKER_UID_V1, request=body["request"],
                                         candidate=contract, model_path=lambda mount: Path(mount["container_target"]))
            payload = json.dumps(result, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            started = True
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as error:
            write_failure_location_v1(error)
            if not started:
                self.send_error(503)


if __name__ == "__main__":
    raise SystemExit(serve_port("materials", MaterialsRequest, owner_uid=0))
