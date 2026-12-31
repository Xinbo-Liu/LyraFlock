"""分支状态与调度存储边界。组快照不保存用户登录凭据或上游正文。"""

from typing import Protocol

from pydantic import Field

from app.application.agents.directory import AgentError
from app.application.auth.task_identity_models import TaskWorkbenchExecutionGrant
from app.application.tasks.models import TaskOwner
from app.schemas.collaboration import (
    CollaborationNode,
    CollaborationPage,
    CollaborationStep,
    CollaborationView,
    ResultVersion,
)
from app.schemas.collaboration_message import BranchAddress, BranchStage
from app.schemas.common import StrictSchema


def bind_version(versions: dict[str, ResultVersion], version: ResultVersion) -> None:
    """显式选择、直接前驱和继承来源指向同一任务时，必须采用同一轮次和修订。"""
    if versions.setdefault(version.task_ref, version) != version:
        raise AgentError("collaboration_input_changed")


class GroupRecord(StrictSchema):
    """调度所需状态随用户可见的图一起比较版本写入。"""

    view: CollaborationView
    grant: TaskWorkbenchExecutionGrant
    stopping: list[str] = Field(default_factory=list)
    retries: dict[str, int] = Field(default_factory=dict)
    failures: int = 0

    def node(self, key: str) -> CollaborationNode:
        """图验证保证键唯一。"""
        return next(node for node in self.view.nodes if node.key == key)

    def step(self, key: str) -> CollaborationStep:
        """取得固定的用户计划，不能采用模型自行提交的运行参数。"""
        return next(step for step in self.view.plan.steps if step.key == key)

    def is_delivery(self, key: str) -> bool:
        """末步由依赖关系决定，步骤名、角色和在列表中的位置均不决定交付权。"""
        return not any(key in other.needs for other in self.view.plan.steps)

    def requires_missing(self, missing: list[str] | set[str]) -> bool:
        """按原计划判断直接和继承的缺项，显示标签可能相同或被截短。"""
        return any(self.step(key).required for key in missing)

    def limited_delivery(self, node: CollaborationNode) -> bool:
        """已确认缺少必需输入的末步允许结束整组，受限的原任务仍不可当成完整结果。"""
        return (node.state == "failed" and node.reason == "evidence_incomplete"
                and self.requires_missing(node.missing) and self.is_delivery(node.key))

    def ancestors(self, key: str) -> set[str]:
        """按受理的无环计划追溯所有前驱。跳过尚无回执的中间步骤也保留其依赖。"""
        keys: set[str] = set()
        for parent in self.step(key).needs:
            keys.add(parent)
            keys.update(self.ancestors(parent))
        return keys

    def missing_inputs(self, key: str) -> set[str]:
        """合并本次回执与已确定的缺项，等待执行或补答不代表缺失。"""
        missing = set(self.node(key).missing)
        for parent in self.ancestors(key):
            node = self.node(parent)
            missing.update(node.missing)
            if node.state in {"failed", "cancelled", "skipped"}:
                missing.add(parent)
        return missing

    def branch(self, key: str) -> BranchAddress:
        """只接纳显式选择的完成轮次。可以缺省的输入必须已做出放弃决定。"""
        step = self.step(key)
        versions = {source.task_ref: source for source in step.sources}
        missing = self.missing_inputs(key)
        for parent in step.needs:
            node = self.node(parent)
            if node.state == "skipped":
                continue
            version = node.result_version()
            if version is None:
                raise ValueError("前置步骤尚未完成")
            bind_version(versions, version)
        labels = [f"步骤 {i} · {item.agent.name[:38]}" for i, item in enumerate(self.view.nodes, 1)
                  if item.key in missing]
        # 手动分工由每步的指令定义。避免让没有依赖的工作看到同组其他任务的隐含要求。
        objective = self.view.plan.goal if self.view.plan.mode == "auto" and not missing else None
        stage: BranchStage = "manual"
        if self.view.plan.mode == "auto":
            stage = "delivery" if self.is_delivery(key) else "intermediate"
        return BranchAddress(group_ref=self.view.group_ref, objective=objective, missing_labels=labels, stage=stage,
                             key=key, attempt=self.node(key).attempt,
                             required_missing=self.requires_missing(missing),
                             sources=list(versions.values()), missing=sorted(missing))


class GroupRepository(Protocol):
    """读写边界以账号分区和会话限定。领取后立刻提交，模型、文件或权限访问不持有数据库锁。"""

    async def find(self, owner: TaskOwner, conversation: str, operation: str,
                   digest: str) -> GroupRecord | None:
        """按原操作安全重放。"""

    async def create(self, record: GroupRecord, operation: str, digest: str) -> GroupRecord:
        """原子创建或重放已有图。"""

    async def page(self, owner: TaskOwner, conversation: str, before: str | None) -> CollaborationPage:
        """按创建时间倒序读取一个窗口。"""

    async def get(self, owner: TaskOwner, conversation: str, group: str) -> GroupRecord:
        """读取同一归属的图。"""

    async def claim(self, claim: str) -> GroupRecord | None:
        """多进程跳过已锁定的图，过期租约可以接管。"""

    async def save(self, record: GroupRecord, *, claim: str | None = None, delay: float | None = 0,
                   changed: bool = True) -> bool:
        """实现用户决策与调度领取消费的版本竞争。返回假由调用方重新读取。"""
