"""将节点计划登记的引擎绑定到同一次部署的 Docker 命令。"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from pathlib import Path

from agent_contracts.deployment.docker_engine import DockerEngine
from deploy.control_plane.contracts import CommandExecutionPolicy, CommandRunner, CompletedCommand
from scripts.operations.edge_security import engine_control


@dataclass(frozen=True)
class EngineRunner:
    """复用原执行器的超时、诊断及系统命令，仅为 Docker 指明已核实的本地端点。"""

    runner: CommandRunner
    engine: DockerEngine

    @property
    def control_environment(self) -> Mapping[str, str]:
        return self.runner.control_environment

    def limit_command_timeout(self, budget: Callable[[], int]) -> AbstractContextManager[None]:
        limit = getattr(self.runner, "limit_command_timeout", None)
        return limit(budget) if callable(limit) else nullcontext()

    def run(self, args: Sequence[str], *, cwd: Path | None = None, env: Mapping[str, str] | None = None,
            check: bool = True, execution_policy: CommandExecutionPolicy | None = None) -> CompletedCommand:
        if args and args[0] == "docker":
            args = engine_control.docker_command(self.engine, args[1:])
        return self.runner.run(args, cwd=cwd, env=env, check=check, execution_policy=execution_policy)


def bind_engine(runner: CommandRunner, registration: object) -> EngineRunner:
    """在 Compose 预检、容器变更与回收之前核对本代声明。"""
    engine = DockerEngine.parse(registration)
    if isinstance(runner, EngineRunner):
        if runner.engine != engine:
            raise ValueError("docker_engine_registration_changed")
        runner = runner.runner
    engine_control.verify_engine(engine, lambda args: runner.run(args).stdout)
    return EngineRunner(runner, engine)
