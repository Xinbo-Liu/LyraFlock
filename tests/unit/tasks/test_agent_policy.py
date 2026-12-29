"""智能体对资料、使用者偏好和执行资源只能施加上限。"""

import pytest
from pydantic import ValidationError

from agent_runtime.configuration import RuntimeConfiguration
from agent_runtime.state import RuntimeLimits
from app.application.agents.directory import AgentError
from app.application.agents.policy import AgentPolicy, agent_policy
from app.domain.message_knowledge import MessageKnowledgeMode
from app.schemas.agents import AgentChoice, AgentConfiguration, AgentUsage
from app.schemas.message_knowledge import ConversationMessageKnowledge

_BASE = {"name": "资料核对", "description": "核对版本", "instructions": "请确认当前版本"}
_CHOICE = AgentChoice(agent_id="test_agent", version=1)
_SPACE = "019540a3-13ab-76ef-ba53-ea8ffc832971"
_OTHER = "019540a3-13ab-76ef-ba53-ea8ffc832972"
_SOURCE = "019540a3-13ab-76ef-ba53-ea8ffc832973"


def _configuration(**options: object) -> AgentConfiguration:
    """用与 HTTP 入口相同的严格合同解码选件。"""
    return AgentConfiguration.model_validate({**_BASE, **options})


def test_bind_and_restrict_multiple_spaces() -> None:
    """未指定时使用首个绑定，显式空间严格求交，不能扩大用户的选件。"""
    config = _configuration(knowledge=[{"space_ref": _SPACE, "source_refs": [_SOURCE]}, {"space_ref": _OTHER}])
    policy = AgentPolicy.bind(_CHOICE, config)
    assert policy.restrict_knowledge(None) == ConversationMessageKnowledge(space_ref=_SPACE, source_refs=[_SOURCE])
    alternate = ConversationMessageKnowledge(space_ref=_OTHER)
    assert policy.restrict_knowledge(alternate) == alternate
    disabled = ConversationMessageKnowledge(mode=MessageKnowledgeMode.DISABLED)
    assert policy.restrict_knowledge(disabled) == disabled
    for value in (ConversationMessageKnowledge(space_ref=_SPACE, source_refs=[_OTHER]),
                  ConversationMessageKnowledge(space_ref=_SOURCE)):
        with pytest.raises(AgentError, match="agent_knowledge_denied"):
            policy.restrict_knowledge(value)
    restricted = AgentPolicy.bind(_CHOICE, _configuration(knowledge=[]))
    assert restricted.restrict_knowledge(None) == disabled
    with pytest.raises(AgentError, match="agent_knowledge_denied"):
        restricted.restrict_knowledge(alternate)


def test_tool_scope_does_not_expose_services_or_account_ids() -> None:
    """未知服务、编辑正文及指定使用账号从输入框提示与展示身份中剔除。"""
    config = _configuration(knowledge=[], tool_refs=["calc.add"], mcp_ids=["allowed", "unlisted"],
                            permitted_accounts=["account_example"])
    limits = AgentUsage.from_configuration(config, frozenset({"allowed", "other"}))
    assert limits.allowed_mcp == ["allowed"] and not limits.allow_attachments and limits.knowledge == "disabled"
    policy = AgentPolicy.bind(_CHOICE, config)
    assert not policy.allows_tool("attachment.read")
    assert policy.allows_tool("calc.add") and policy.allows_tool("extension.fn", "allowed")
    assert not policy.allows_tool("calc.add", "other")
    assert "account_example" not in policy.model_dump_json()
    assert "instructions" not in policy.identity.model_dump()
    assert agent_policy({"agent": policy.model_dump(mode="json")}) == policy
    assert agent_policy({}) is None
    with pytest.raises(ValidationError):
        agent_policy({"agent": {}})


def test_task_enforces_lower_runtime_limits() -> None:
    """任务超时、委派和调用次数分别受运行环境和角色上限约束。"""
    config = _configuration(budget={"model_calls": 51, "tool_calls": 2, "timeout_seconds": 60, "delegations": 0})
    policy = AgentPolicy.bind(_CHOICE, config)
    host = RuntimeConfiguration(timeout_seconds=55, limits=RuntimeLimits(model_calls=10))
    result = policy.limit(host)
    assert result.timeout_seconds == 55
    assert result.limits.model_calls == 10 and result.limits.tool_calls == 2 and result.limits.delegations == 0
    assert policy.limit(RuntimeConfiguration()).timeout_seconds == 60
    assert host.limits.tool_calls > 2


@pytest.mark.parametrize(("capability", "required"), [
    ("knowledge", "knowledge.search"), ("tools", "calc.add"),
    ("documents", "attachment.read"), ("vision", "attachment.read"),
])
def test_capability_matching_uses_registered_features(capability: str, required: str) -> None:
    """通过已装配操作判定能力，不检查任何厂商名称或模型标识。"""
    policy = AgentPolicy.bind(_CHOICE, _configuration(capabilities=[capability]))
    with pytest.raises(AgentError, match="unavailable"):
        policy.require_capabilities(set(), set())
    policy.require_capabilities({required}, {required})


@pytest.mark.parametrize("options", [
    {"capabilities": ["knowledge"], "knowledge": []}, {"capabilities": ["tools"], "tool_refs": []},
    {"capabilities": ["tools", "tools"]}, {"instructions": " "}, {"mcp_ids": ["a", "a"]},
    {"knowledge": [{"space_ref": _SPACE}, {"space_ref": _SPACE}]}, {"budget": {"model_calls": 0}},
])
def test_reject_ambiguous_role_configuration(options: dict[str, object]) -> None:
    """冲突和重复项在写入配置前被拒绝。"""
    with pytest.raises(ValidationError):
        _configuration(**options)
