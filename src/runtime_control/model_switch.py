"""业务受理事务和本机部署控制器共用的模型用途锁与停止标记。"""

from hashlib import sha256
from pathlib import Path

from agent_contracts.foundation.strict_json import loads_strict_json
from host_filesystem.model_projection import read_model_projection

MODEL_DRAIN_FILENAME = "model-drain.json"


def admission_lock_key(scope: str) -> int:
    return int.from_bytes(sha256(("model_admission\0" + scope).encode()).digest()[:8], "big", signed=True)


def scope_is_open(plugin_file: str, scope: str) -> bool:
    if not plugin_file:
        return True
    marker = Path(plugin_file).with_name(MODEL_DRAIN_FILENAME)
    # 未接管部署允许没有标记；受管目录检查只在确有文件时执行。
    try:
        marker.lstat()
    except FileNotFoundError:
        return True
    try:
        doc = loads_strict_json(read_model_projection(marker, maximum=32768).decode())
        if (not isinstance(doc, dict) or set(doc) != {"operation", "scopes"} or not isinstance(doc["scopes"], list)
                or not all(isinstance(s, str) for s in doc["scopes"])):
            return False
        return scope not in doc["scopes"]
    except FileNotFoundError:
        return True
    except (ValueError, OSError):
        return False
