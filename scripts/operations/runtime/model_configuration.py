"""为受管命令启动实例模型管理。"""

import argparse
import asyncio
import base64
from pathlib import Path

from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.runtime.model_configuration import MODEL_CONFIGURATION_ACTIONS
from lyraflock_server.model_configuration import manage_model_configuration


def main() -> int:
    """内部模块只接受已拆分参数和有界生成配置，不接收数据库连接串或任意脚本。"""
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("action", choices=MODEL_CONFIGURATION_ACTIONS)
    parser.add_argument("--runtime-root", type=Path, required=True)
    parser.add_argument("--payload", default="e30=")
    args = parser.parse_args()
    payload = base64.b64decode(args.payload, validate=True).decode("utf-8")
    document = asyncio.run(manage_model_configuration(args.action, args.runtime_root, payload))
    print(dumps_canonical_json(document))
    return int(str(document["exit_code"]))


if __name__ == "__main__":
    raise SystemExit(main())
