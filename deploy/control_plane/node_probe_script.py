"""将只读节点程序和身份解析器随标准输入发送到共享主机。"""

from pathlib import Path
from typing import Sequence


def remote_node_script(program: Path, arguments: Sequence[str], stdin: str = "") -> str:
    """使用发布内的模块源码，远端仅运行内存中的脚本。"""
    root = program.resolve().parents[2]
    modules = {
        "agent_contracts.deployment.node_identity": root / "src/agent_contracts/deployment/node_identity.py",
        "agent_contracts.deployment.docker_engine": root / "src/agent_contracts/deployment/docker_engine.py",
        "scripts.operations.edge_security._docker_socket_peer":
            root / "scripts/operations/edge_security/_docker_socket_peer.py",
        "scripts.operations.edge_security.engine_control": root / "scripts/operations/edge_security/engine_control.py",
    }
    prelude = "import io, sys, types\n"
    for name, path in modules.items():
        prelude += (f"module = types.ModuleType({name!r})\nsys.modules[module.__name__] = module\n"
                    f"exec({path.read_text(encoding='utf-8')!a}, module.__dict__)\n")
    return (
        prelude + f"sys.argv = {[program.name, *arguments]!a}\n"
        f"sys.stdin = io.StringIO({stdin!a})\n"
        f"exec(compile({program.read_text(encoding='utf-8')!a}, {program.name!a}, 'exec'), "
        "{'__name__': '__main__'})\n"
    )
