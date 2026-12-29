"""单次外部 Schema 校验进程；载入本地实现后关闭文件、网络和新进程能力。"""

import sys
from pathlib import Path
from typing import Any

# -I 不采用调用者的 PYTHONPATH；源码和安装包均从当前受信模块位置装载。
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from agent_contracts.foundation.strict_json import canonical_json_bytes, loads_strict_json  # noqa: E402
from agent_contracts.runtime.tool_catalog import ToolParameterValidation  # noqa: E402
from app.application.tools._schema_validation import SchemaFailure, compile_schema, validation_issues  # noqa: E402
from app.application.tools.schema_worker import _BLOCKED, _READY  # noqa: E402
from host_filesystem.compute_isolation import restrict_process  # noqa: E402

_INPUT_MAX_BYTES = 10 * 1024 * 1024
_OUTPUT_MAX_BYTES = 64 * 1024


def main() -> None:
    """只接收一份有界请求，返回有限错误码和字段位置，不返回原始错误。"""
    response: dict[str, object]
    try:
        restrict_process(memory_bytes=256 * 1024 * 1024, cpu_seconds=2)
    except Exception:
        sys.stdout.buffer.write(_BLOCKED)
        sys.stdout.buffer.flush()
        return
    sys.stdout.buffer.write(_READY)
    sys.stdout.buffer.flush()
    try:
        raw = sys.stdin.buffer.read(_INPUT_MAX_BYTES + 1)
        if len(raw) > _INPUT_MAX_BYTES:
            raise SchemaFailure("schema_request_too_large")
        request = loads_strict_json(raw.decode("utf-8"))
        if not isinstance(request, dict) or set(request) != {"schema", "instance", "policy", "require_object"}:
            raise SchemaFailure("schema_request_invalid")
        policy = ToolParameterValidation(**request["policy"])
        if policy.mode != "isolated" or type(request["require_object"]) is not bool:
            raise SchemaFailure("schema_request_invalid")
        validator = compile_schema(request["schema"], policy, require_object=request["require_object"])
        issues = []
        if request["instance"] is not None:
            value: Any = loads_strict_json(request["instance"])
            issues = [issue.document() for issue in validation_issues(validator.schema, validator.iter_errors(value))]
        response = {"issues": issues}
    except SchemaFailure as error:
        response = {"error": str(error)}
    except Exception:
        response = {"error": "schema_invalid"}
    encoded = canonical_json_bytes(response)
    if len(encoded) > _OUTPUT_MAX_BYTES:
        encoded = b'{"error":"schema_response_too_large"}'
    sys.stdout.buffer.write(encoded + b"\n")
    sys.stdout.buffer.flush()


if __name__ == "__main__":
    main()
