"""工作台智能体的版本合同。使用者只接收可展示的摘要，管理者才读取配置正文。"""

from collections.abc import Sequence
from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import Field, StringConstraints, model_validator

from agent_contracts.runtime.model_configuration import ReasoningMode
from app.schemas.common import StrictSchema, WireSafeRef
from app.schemas.message_knowledge import MessageKnowledgeReference

type CollaborationMode = Literal["paused", "manual", "auto"]
type AgentScope = Literal["platform", "organization", "personal"]
type AgentCapability = Literal["chat", "tools", "knowledge", "vision", "documents"]
type AgentName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=48,
                                                 pattern=r"^[^\x00-\x1f\x7f]+$")]
type AgentKey = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{1,63}$")]
type AgentQuestion = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
type AgentToolRef = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,159}$")]
type AgentVersion = Annotated[int, Field(ge=1, le=2147483647)]


class AgentChoice(StrictSchema):
    """固定用户看到的发布版本，预览版本另行校验管理权，禁止以正文替代版本。"""

    agent_id: AgentKey
    version: AgentVersion
    preview: bool = False


class AgentIdentity(AgentChoice):
    """任务展示身份只来自受理时的不可变版本。"""

    name: AgentName
    icon: int = Field(ge=0, le=5)


class AgentKnowledge(StrictSchema):
    """一个允许的空间及来源上限，空来源集合表示使用者在该空间实际可见的资料。"""

    space_ref: MessageKnowledgeReference
    source_refs: list[MessageKnowledgeReference] = Field(default_factory=list, max_length=50)


class AgentBudget(StrictSchema):
    """每轮执行的上限，服务端再取运行环境允许值和本配置的较小值。"""

    timeout_seconds: int = Field(default=3600, ge=10, le=86400)
    model_calls: int = Field(default=96, ge=1, le=512)
    tool_calls: int = Field(default=192, ge=1, le=1024)
    delegations: int = Field(default=4, ge=0, le=16)


class AgentProfile(StrictSchema):
    """广场可用的引导信息和能力要求，模型按当前实例解析。"""

    name: AgentName
    icon: int = Field(default=0, ge=0, le=5)
    description: str = Field(min_length=1, max_length=180)
    category: AgentName = "通用"
    welcome: str = Field(default="", max_length=500)
    suggestions: list[AgentQuestion] = Field(default_factory=list, max_length=5)
    capabilities: list[AgentCapability] = Field(
        default_factory=lambda: list[AgentCapability](["chat"]), min_length=1, max_length=5,
    )
    preferred_mode: ReasoningMode | None = None
    collaboration: Literal["off", "manual", "auto"] = "manual"


class AgentConfiguration(AgentProfile):
    """智能体附加约束。空白名单禁用，未设置时沿用使用者的权限和本轮选择。"""

    web_access: Literal["off", "review", "auto"] = "off"
    instructions: str = Field(min_length=1, max_length=6000)
    responsibilities: str = Field(default="", max_length=1500)
    style: str = Field(default="", max_length=500)
    knowledge: list[AgentKnowledge] | None = Field(default=None, max_length=24)
    tool_refs: list[AgentToolRef] | None = Field(default=None, max_length=128)
    mcp_ids: list[AgentToolRef] | None = Field(default=None, max_length=32)
    budget: AgentBudget = Field(default_factory=AgentBudget)
    permitted_accounts: list[WireSafeRef] = Field(default_factory=list, max_length=256)

    @model_validator(mode="after")
    def coherent(self) -> Self:
        """拒绝空角色、冲突或有歧义的授权范围，避免执行时任选其中一条。"""
        if not self.description.strip() or not self.instructions.strip():
            raise ValueError("需要简介和角色指令")
        if any("\x00" in v for v in (self.description, self.instructions, self.responsibilities,
                                     self.style, self.welcome, *self.suggestions)):
            raise ValueError("文本包含无效字符")
        groups: tuple[Sequence[str], ...] = (
            self.suggestions, self.capabilities, self.permitted_accounts, self.tool_refs or [],
            self.mcp_ids or [], [item.space_ref for item in self.knowledge or []],
            *(item.source_refs for item in self.knowledge or []),
        )
        for values in groups:
            if len(set(values)) != len(values):
                raise ValueError("不能重复配置相同的条目")
        if "knowledge" in self.capabilities and self.knowledge == []:
            raise ValueError("需要知识检索时不能关闭所有空间")
        if "tools" in self.capabilities and self.tool_refs == []:
            raise ValueError("需要工具时不能关闭所有工具")
        return self

    def profile(self) -> AgentProfile:
        """采用公开字段白名单，不将编辑指令、授权账号或内部资料标识带到广场。"""
        return AgentProfile.model_validate(self.model_dump(include=set(AgentProfile.model_fields)))


class AgentCreate(StrictSchema):
    """只允许平台管理员为其他组织建档，归属账号由当前登录决定。"""

    scope: AgentScope
    organization_ref: WireSafeRef | None = None
    configuration: AgentConfiguration
    operation_id: str = Field(pattern=r"^agent_[a-f0-9]{32}$")


class AgentChange(StrictSchema):
    """修订号用于双窗口冲突检测，恢复会追加新草稿。"""

    action: Literal["save", "publish", "disable", "restore"]
    expected_revision: AgentVersion
    configuration: AgentConfiguration | None = None
    source_version: AgentVersion | None = None

    @model_validator(mode="after")
    def arguments_match(self) -> Self:
        """每个动作只接收对应字段，发布必须引用当前服务器草稿。"""
        if (self.action == "save") != (self.configuration is not None):
            raise ValueError("仅保存草稿需要提交配置")
        if (self.action == "restore") != (self.source_version is not None):
            raise ValueError("仅恢复草稿需要原版本")
        return self


class AgentUsage(StrictSchema):
    """输入区提示不含知识空间、来源及账号标识，外部服务只保留使用者可见的部分。"""

    web_access: Literal["off", "review", "auto"] = "off"
    allow_attachments: bool
    knowledge: Literal["inherit", "restricted", "disabled"]
    allowed_mcp: list[str] | None

    @classmethod
    def from_configuration(cls, config: AgentConfiguration, services: frozenset[str]) -> Self:
        """管理者预览和正常使用分别由对应版本投影。"""
        return cls(
            web_access=config.web_access,
            allow_attachments=config.tool_refs is None or "attachment.read" in config.tool_refs,
            knowledge="inherit" if config.knowledge is None else "restricted" if config.knowledge else "disabled",
            allowed_mcp=None if config.mcp_ids is None else sorted(services.intersection(config.mcp_ids)),
        )


class AgentCard(StrictSchema):
    """单一归属的智能体条目。管理者的草稿和实际可选的公开版本分开呈现。"""

    agent_id: AgentKey
    scope: AgentScope
    organization_ref: str | None
    owner_ref: str | None
    revision: AgentVersion
    version: AgentVersion
    published_version: AgentVersion | None
    enabled: bool
    can_manage: bool
    can_use: bool
    favorite: bool
    last_used_at: datetime | None
    profile: AgentProfile
    published_profile: AgentProfile | None
    published_usage: AgentUsage | None = None
    preview_usage: AgentUsage | None = None


class AgentCatalog(StrictSchema):
    """按当前账号、组织和部署能力过滤后的广场和管理入口。"""

    items: list[AgentCard]
    scopes: list[AgentScope]
    tool_refs: list[str]
    collaboration_enabled: bool = False
    collaboration_mode: CollaborationMode = "paused"


class AgentVersionEntry(StrictSchema):
    """历史记录按版本降序排列，读取时不使用客户端传入的历史内容。"""

    version: AgentVersion
    created_at: datetime
    author_ref: str
    name: AgentName
    published: bool


class AgentAuditEntry(StrictSchema):
    """只记录操作者、动作和版本，不复制编辑正文。"""

    revision: AgentVersion
    version: AgentVersion
    actor_ref: str
    action: str
    created_at: datetime


class AgentEditor(StrictSchema):
    """有管理权的用户可以检查任一历史版本并以它创建新草稿。"""

    card: AgentCard
    selected_version: AgentVersion
    configuration: AgentConfiguration
    versions: list[AgentVersionEntry]
    events: list[AgentAuditEntry]


class AgentFavorite(StrictSchema):
    """传入目标值，使重复点击和重传收敛。"""

    favorite: bool


class ConversationAgent(StrictSchema):
    """选择修订独立于每个任务的控制版本；通用助手使用空选择。"""

    revision: int = Field(ge=0, le=2147483647)
    choice: AgentChoice | None
    unavailable: bool = False


class ConversationAgentChange(StrictSchema):
    """切换仅影响下一条消息，不终止已受理任务。"""

    expected_revision: int = Field(ge=0, le=2147483647)
    choice: AgentChoice | None
