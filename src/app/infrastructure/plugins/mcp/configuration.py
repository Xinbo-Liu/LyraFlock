"""把 MCP 部署准入与实例选择合为唯一运行配置，保持秘密和网络副作用在资源阶段。"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from graphlib import CycleError, TopologicalSorter
from typing import Literal
from urllib.parse import quote

from httpx2 import HTTPError
from pydantic import Field

from agent_contracts.foundation.strict_json import canonical_json_bytes, dumps_canonical_json
from agent_contracts.plugins.models import PluginConfiguration, PluginDeploymentBinding
from agent_contracts.plugins.web import WEB_AUTHORIZATION_REF, WEB_PLUGIN_ID, WEB_TOOL_REF
from agent_contracts.runtime.native_model import read_json_object
from app.schemas.mcp_configuration import (
    McpAdmission,
    McpAuthorizationRef,
    McpDeploymentProfile,
    McpHeaderTemplate,
    McpLimits,
    McpModel,
    McpNetworkPolicy,
    McpParameterConstraint,
    McpPluginConfiguration,
    McpPolicyInvalid,
    McpProtocolPolicy,
    McpReference,
    McpResultPolicy,
    McpSchemaDialect,
    McpTarget,
    mcp_scalar_identity,
    parse_credential_template,
)
from safe_upstream import _addressing
from safe_upstream.mcp_http import McpHttpPolicy
from safe_upstream.url_policy import validate_uncredentialed_http_url_parts

MCP_IMPLEMENTATION_REF = "mcp.streamable_http.v1"
_ASCII_REMOTE_NAME = re.compile(r"[A-Za-z0-9_.-]+\Z")
_REFERENCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}\Z")


class McpEffectivePermission(McpModel):
    """已选择工具的权限、稳定本地引用及逐次调用约束。"""

    authorization_ref: McpAuthorizationRef
    required_scopes: list[McpAuthorizationRef] = Field(min_length=1, max_length=32)
    local_ref: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}$")
    description: str | None = Field(default=None, min_length=1, max_length=2048)
    constraints: list[McpParameterConstraint] = Field(default_factory=list, max_length=64)
    required_authorization_refs: list[McpAuthorizationRef] = Field(default_factory=list, max_length=256)


class McpEffectiveProfile(McpModel):
    """运行期只保留选中的目标、认证槽与工具，不复制整份部署上界。"""

    profile_version: Literal[2] = 2
    binding_identity: str
    endpoint: str | None
    target_id: str | None
    query_parameters: dict[str, str] = Field(default_factory=dict)
    network: McpNetworkPolicy
    authentication_subject: str | None
    credential_slots: dict[str, str] = Field(default_factory=dict)
    headers: list[McpHeaderTemplate] = Field(default_factory=list, max_length=8)
    tools: dict[str, McpEffectivePermission] = Field(default_factory=dict, max_length=256)
    protocol: McpProtocolPolicy
    limits: McpLimits
    result: McpResultPolicy
    schema_dialects: list[McpSchemaDialect]
    allow_unicode_names: bool = False
    result_adapter_ref: McpReference = "mcp.raw.v2"

    def network_policy(self) -> McpHttpPolicy:
        """运行资源复用配置准入的传输合同，未配置草稿不能创建连接。"""
        if self.endpoint is None:
            raise ValueError("MCP 连接尚未配置")
        return _network_policy(self.endpoint, self.network, self.query_parameters, self.limits)


def is_mcp_binding(binding: PluginDeploymentBinding) -> bool:
    """按已登记实现识别 MCP 部署；具体字段由部署解析入口严格校验。"""
    return binding.implementation_ref == MCP_IMPLEMENTATION_REF


def _identity(value: str) -> None:
    """主体与业务绑定使用不含空白的非秘密 ASCII 标识。"""
    if any(ord(character) < 33 or ord(character) > 126 for character in value):
        raise ValueError("MCP 主体或业务绑定身份非法")


def _unique(values: list[str], label: str) -> None:
    """拒绝重复准入声明，不以去重改变操作者提交的策略。"""
    if len(set(values)) != len(values):
        raise ValueError(f"MCP {label} 重复")


def _remote_name(name: str, *, allow_unicode: bool) -> None:
    """保留远端名字原始大小写与 Unicode 身份；禁止控制字符与无界字节。"""
    if (not name or len(name.encode("utf-8")) > 512
            or any(unicodedata.category(character).startswith("C") for character in name)
            or not allow_unicode and _ASCII_REMOTE_NAME.fullmatch(name) is None):
        raise ValueError("MCP 远端工具名称非法")


def _query_values(values: dict[str, str]) -> None:
    """查询只承载有限非秘密值，不接受凭据模板、控制字符或歧义参数名称。"""
    for key, value in values.items():
        if (not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,63}", key)
                or key.casefold() in {
                    "token", "access_token", "api_key", "apikey", "password", "secret", "authorization"}
                or len(value.encode("utf-8")) > 1024 or "${" in value
                or any(unicodedata.category(character).startswith("C") for character in value)):
            raise ValueError("MCP 查询参数非法或含凭据形态")


def _target_endpoint(target: McpTarget) -> str:
    """按同一纯地址原语验证声明，IPv6 使用显式方括号。"""
    host = _addressing._normalize_host(target.host)
    _addressing._require_controlled_path(target.path)
    authority = f"[{host}]" if ":" in host else host
    endpoint = f"{target.scheme}://{authority}:{target.port}{target.path}"
    validate_uncredentialed_http_url_parts(endpoint, "mcp_endpoint")
    if quote(target.path, safe="/:@!$&'()*+,;=") != target.path:
        raise ValueError("MCP 部署路径必须保持 HTTP 请求中的原始表示")
    return endpoint


def _validate_target(target: McpTarget, network: McpNetworkPolicy) -> None:
    """静态准入不解析 DNS，运行传输仍需检查每个真实解析地址。"""
    _network_policy(_target_endpoint(target), network, {}, McpLimits())
    for key, definition in target.query_parameters.items():
        _unique(definition.enum, "查询参数枚举")
        for value in definition.enum:
            _query_values({key: value})


def _network_policy(
    endpoint: str, network: McpNetworkPolicy, query: dict[str, str], limits: McpLimits,
) -> McpHttpPolicy:
    """部署验证和资源创建使用同一安全传输构造器，不维护第二套IP或TLS规则。"""
    validated = validate_uncredentialed_http_url_parts(endpoint, "mcp_endpoint")
    host = _addressing._normalize_host(validated.hostname)
    authority = f"[{host}]" if ":" in host else host
    try:
        return McpHttpPolicy(
            endpoint=endpoint, allowed_hosts=(f"{authority}:{_addressing._effective_port(validated.parsed)}",),
            allowed_ip_cidrs=tuple(network.allowed_ip_cidrs), network_mode=network.mode,
            query_parameters=tuple(sorted(query.items())), allow_private_http=network.allow_private_http,
            timeout_seconds=limits.call_timeout_seconds, max_sse_event_bytes=limits.max_sse_event_bytes,
            subscription_window_bytes=limits.subscription_window_bytes,
            subscription_idle_seconds=limits.subscription_idle_seconds,
        )
    except HTTPError:
        raise ValueError("MCP 目标未满足部署网络准入") from None


def _constraints(values: list[McpParameterConstraint]) -> dict[str, McpParameterConstraint]:
    """每个 Pointer 只有一条规则，重复枚举不会掩盖不同 JSON 类型。"""
    indexed = {value.pointer: value for value in values}
    if len(indexed) != len(values):
        raise ValueError("MCP 参数约束字段重复")
    for rule in values:
        if rule.allowed_values is not None:
            identities = [mcp_scalar_identity(value) for value in rule.allowed_values]
            if len(set(identities)) != len(identities):
                raise ValueError("MCP 参数枚举重复")
    return indexed


def parse_mcp_deployment(binding: PluginDeploymentBinding) -> McpDeploymentProfile:
    """严格读取部署上界，认证启动前可调用；不访问策略库、凭据或网络。"""
    profile, _ = _deployment_with_dependencies(binding)
    return profile


def _deployment_with_dependencies(
    binding: PluginDeploymentBinding,
) -> tuple[McpDeploymentProfile, dict[str, set[str]]]:
    """校验部署档案，返回同一份配置中每项权限的全部前置授权。"""
    if binding.implementation_ref != MCP_IMPLEMENTATION_REF:
        raise ValueError("MCP 实现引用不匹配")
    if binding.plugin_id == WEB_PLUGIN_ID:
        raise ValueError("MCP 实例不能使用网页检索的保留身份")
    if len(binding.configuration_json.encode("utf-8")) > 65536:
        raise ValueError("MCP 部署记录超过上限")
    document = read_json_object(binding.configuration_json)
    if type(document.get("profile_version")) is not int or document["profile_version"] != 2:
        raise ValueError("MCP 部署必须明确声明配置版本")
    profile = McpDeploymentProfile.model_validate(document)
    _identity(profile.binding_identity)
    admission = profile.admission
    _unique([target.target_id for target in admission.targets], "目标身份")
    _unique([_target_endpoint(target) for target in admission.targets], "目标地址")
    _unique(list(admission.protocol_versions), "协议版本")
    _unique(list(admission.schema_dialects), "Schema 方言")
    _unique(list(admission.result.allowed_content_types), "结果类型")
    refs = read_json_object(binding.credential_refs_json)
    if any(not isinstance(value, str) or _REFERENCE.fullmatch(value) is None for value in refs.values()):
        raise ValueError("MCP 凭据引用非法")
    target_ids = {target.target_id for target in admission.targets}
    for target in admission.targets:
        _validate_target(target, admission.network)
    for authentication in admission.auth_profiles.values():
        _identity(authentication.authentication_subject)
        _unique(list(authentication.allowed_target_ids), "认证目标")
        if not set(authentication.allowed_target_ids) <= target_ids:
            raise ValueError("MCP 认证档案引用未知目标")
        if not authentication.allow_anonymous and (
                not authentication.credential_slots or not authentication.allowed_headers):
            raise ValueError("MCP 认证档案缺少凭据槽或认证头")
        if not set(authentication.credential_slots.values()) <= set(refs):
            raise ValueError("MCP 认证档案引用未知凭据槽")
    for reference, permission in admission.permissions.items():
        if reference == WEB_AUTHORIZATION_REF:
            raise ValueError("MCP 权限不能使用网页检索的保留权限")
        _unique(permission.required_authorization_refs, "依赖权限")
        if (reference in permission.required_authorization_refs
                or not set(permission.required_authorization_refs) <= admission.permissions.keys()):
            raise ValueError("MCP 依赖权限必须属于同一部署且不能引用自身")
        _unique(permission.remote_tools, "远端工具")
        _unique(permission.testable_tools, "可试调工具")
        if not set(permission.testable_tools) <= set(permission.remote_tools):
            raise ValueError("试调工具须属于当前权限允许的远端工具")
        _unique(list(permission.required_scopes), "Scope")
        _constraints(permission.constraints)
        for remote in permission.remote_tools:
            _remote_name(remote, allow_unicode=admission.allow_unicode_names)
    return profile, _permission_dependencies(admission)


def mcp_admission_projection(binding: PluginDeploymentBinding) -> McpAdmission:
    """管理界面使用运行策略实际匹配的主机表示，避免浏览器 IDNA 规则改变获准目标。"""
    admission = parse_mcp_deployment(binding).admission
    return admission.model_copy(update={"targets": [
        target.model_copy(update={"host": _addressing._normalize_host(target.host)}) for target in admission.targets
    ]})


def mcp_declared_permissions(binding: PluginDeploymentBinding) -> dict[str, tuple[str, ...]]:
    """认证支持集只消费部署权限上界，不依赖数据库、秘密或远端目录。"""
    profile, dependencies = _deployment_with_dependencies(binding)
    return {ref: tuple(_permission_scopes(profile.admission, ref, dependencies[ref]))
            for ref in profile.admission.permissions}


def _permission_dependencies(admission: McpAdmission) -> dict[str, set[str]]:
    """按依赖顺序合并各前置项已解析的授权集合，拒绝循环。"""
    direct = {ref: permission.required_authorization_refs for ref, permission in admission.permissions.items()}
    result: dict[str, set[str]] = {}
    try:
        for ref in TopologicalSorter(direct).static_order():
            required = set(direct[ref])
            for dependency in direct[ref]:
                required.update(result[dependency])
            result[ref] = required
    except CycleError:
        raise ValueError("MCP 依赖权限不能形成循环") from None
    return result


def _permission_scopes(admission: McpAdmission, reference: str, dependencies: set[str]) -> list[str]:
    """合并当前权限及其前置授权要求的 Scope，并按稳定顺序输出。"""
    return sorted({scope for item in (reference, *dependencies)
                   for scope in admission.permissions[item].required_scopes})


def initial_mcp_policy(binding: PluginDeploymentBinding) -> McpPluginConfiguration:
    """首装生成部署允许的停用草稿；运行读取和普通保存不补默认策略。"""
    admission = parse_mcp_deployment(binding).admission
    defaults = McpLimits()
    limits = McpLimits.model_validate({name: min(getattr(defaults, name), getattr(admission.limits, name))
                                      for name in McpLimits.model_fields})
    return McpPluginConfiguration(
        admission_profile_ref=binding.plugin_id,
        protocol=McpProtocolPolicy(preferred_versions=admission.protocol_versions), limits=limits,
        result=McpResultPolicy(
            allowed_content_types=["text"] if "text" in admission.result.allowed_content_types
            else admission.result.allowed_content_types,
            allow_structured_content=admission.result.allow_structured_content,
        ),
    )


def _merge_constraints(
    deployed: list[McpParameterConstraint], selected: list[McpParameterConstraint],
) -> list[McpParameterConstraint]:
    """实例可以新增约束或收窄已有规则，不能撤销部署约束。"""
    effective = _constraints(deployed)
    for pointer, selection in _constraints(selected).items():
        original = effective.get(pointer)
        if original is None:
            effective[pointer] = selection
            continue
        if original.required and not selection.required:
            raise McpPolicyInvalid("tools", "不能取消部署必填约束，请恢复必填设置。")
        if original.allowed_values is not None and selection.allowed_values is not None:
            allowed = {mcp_scalar_identity(value) for value in original.allowed_values}
            if not {mcp_scalar_identity(value) for value in selection.allowed_values} <= allowed:
                raise McpPolicyInvalid("tools", "参数允许值超出部署上界，请只保留批准的值。")
        if ((original.minimum is not None and selection.minimum is not None and selection.minimum < original.minimum)
                or (original.maximum is not None and selection.maximum is not None
                    and selection.maximum > original.maximum)
                or (original.max_length is not None and selection.max_length is not None
                    and selection.max_length > original.max_length)):
            raise McpPolicyInvalid("tools", "参数范围超出部署上界，请收窄范围或长度。")
        document = original.model_dump(mode="json")
        document.update({key: value for key, value in selection.model_dump(mode="json").items() if value is not None})
        effective[pointer] = McpParameterConstraint.model_validate(document)
    return [effective[pointer] for pointer in sorted(effective)]


def _local_ref(plugin_id: str, remote: str, selected: str | None) -> str:
    """保留现有短引用；长名字以有边界的规范输入生成稳定摘要。"""
    if selected == WEB_TOOL_REF:
        raise McpPolicyInvalid("tools", "本地工具名已保留给网页检索，请使用其他名称。")
    if selected is not None:
        return selected
    original = f"plugin.{plugin_id}.{remote}"
    if len(original) <= 64 and _ASCII_REMOTE_NAME.fullmatch(remote):
        return original
    digest = hashlib.sha256(canonical_json_bytes([plugin_id, remote])).hexdigest()
    return "plugin.mcp." + digest[:32]


def compose_mcp_configuration(binding: PluginDeploymentBinding, policy: McpPluginConfiguration) -> PluginConfiguration:
    """校验策略是部署上界内的选择，再产生无秘密的不可变运行配置。"""
    profile, dependencies = _deployment_with_dependencies(binding)
    admission = profile.admission
    if (not set(policy.protocol.preferred_versions) <= set(admission.protocol_versions)
            or not set(policy.protocol.compatibility_rules) <= set(admission.compatibility_rules)):
        raise McpPolicyInvalid("protocol", "协议能力超出部署上界，请按当前准入重新选择。")
    if (not set(policy.result.allowed_content_types) <= set(admission.result.allowed_content_types)
            or policy.result.allow_structured_content and not admission.result.allow_structured_content
            or policy.allow_unicode_names and not admission.allow_unicode_names):
        raise McpPolicyInvalid("result", "结果或名称能力超出部署上界，请按当前准入重新选择。")
    _unique(list(policy.result.allowed_content_types), "结果类型")
    for name in McpLimits.model_fields:
        if getattr(policy.limits, name) > getattr(admission.limits, name):
            raise McpPolicyInvalid(f"limits.{name}", "实例预算超出部署上界，请降低此项预算。")
    if len(policy.tools) > min(policy.limits.max_published_tools, policy.limits.max_discovered_tools):
        raise McpPolicyInvalid("tools", "工具选择超过发现或发布预算，请减少工具或调整预算。")
    target: McpTarget | None = None
    subject: str | None = None
    slots: dict[str, str] = {}
    selected_refs: dict[str, str] = {}
    if policy.connection is not None:
        connection = policy.connection
        validated = validate_uncredentialed_http_url_parts(connection.endpoint, "mcp_endpoint")
        _addressing._require_controlled_path(validated.parsed.path)
        host = _addressing._normalize_host(validated.hostname)
        port = _addressing._effective_port(validated.parsed)
        target = next((candidate for candidate in admission.targets if (
            candidate.scheme, _addressing._normalize_host(candidate.host), candidate.port, candidate.path
        ) == (validated.parsed.scheme, host, port, validated.parsed.path)), None)
        if target is None:
            raise McpPolicyInvalid("connection", "连接目标未获部署准入，请重新选择已批准的目标。")
        _query_values(connection.query_parameters)
        if any(key not in target.query_parameters or value not in target.query_parameters[key].enum
               for key, value in connection.query_parameters.items()):
            raise McpPolicyInvalid("connection.query_parameters", "查询参数超出部署上界，请重新选择批准的值。")
        authentication = admission.auth_profiles.get(connection.auth_profile)
        if authentication is None or target.target_id not in authentication.allowed_target_ids:
            raise McpPolicyInvalid("connection.auth_profile", "认证档案不适用于当前目标，请重新选择。")
        if not connection.headers and not authentication.allow_anonymous:
            raise McpPolicyInvalid("connection.headers", "当前认证档案不允许匿名连接，请应用认证预设或添加凭据占位符。")
        _unique([header.name.lower() for header in connection.headers], "认证头")
        refs = read_json_object(binding.credential_refs_json)
        for header in connection.headers:
            _, slot = parse_credential_template(header.value_template)
            if (header.name.lower() not in {name.lower() for name in authentication.allowed_headers}
                    or slot not in authentication.credential_slots):
                raise McpPolicyInvalid("connection.headers", "认证头或逻辑槽未获批准，请重新应用当前档案的认证配置。")
            key = authentication.credential_slots[slot]
            reference = refs[key]
            if not isinstance(reference, str):
                raise ValueError("MCP 凭据引用必须是字符串")
            slots[slot] = key
            selected_refs[key] = reference
        subject = authentication.authentication_subject
    tools: dict[str, McpEffectivePermission] = {}
    for index, selected in enumerate(policy.tools):
        _remote_name(selected.remote_name, allow_unicode=policy.allow_unicode_names)
        permission = admission.permissions.get(selected.authorization_ref)
        if permission is None or selected.remote_name not in permission.remote_tools:
            raise McpPolicyInvalid("tools", "工具未获本地权限映射准入，请从当前批准目录重新选择。")
        if selected.remote_name in tools:
            raise McpPolicyInvalid("tools", "选择了重复的远端工具，请为同一工具保留一个授权映射。")
        try:
            constraints = _merge_constraints(permission.constraints, selected.constraints)
        except McpPolicyInvalid as error:
            raise McpPolicyInvalid(f"tools[{index}]", str(error)) from error
        required_refs = dependencies[selected.authorization_ref]
        tools[selected.remote_name] = McpEffectivePermission(
            authorization_ref=selected.authorization_ref,
            required_scopes=_permission_scopes(admission, selected.authorization_ref, required_refs),
            local_ref=_local_ref(binding.plugin_id, selected.remote_name, selected.local_ref),
            description=selected.description,
            constraints=constraints,
            required_authorization_refs=sorted(required_refs),
        )
    # 每项已含全部间接依赖，所选权限缺少其中一项时，该工具及其依赖者都会被排除。
    active_refs = {permission.authorization_ref for permission in tools.values()}
    tools = {name: permission for name, permission in tools.items()
             if active_refs.issuperset(permission.required_authorization_refs)}
    if policy.enabled and not tools:
        raise McpPolicyInvalid("tools", "没有满足依赖的已启用工具，请补齐所选工具的依赖。")
    _unique([permission.local_ref for permission in tools.values()], "本地工具引用")
    selected_connection = policy.connection
    effective = McpEffectiveProfile(
        binding_identity=profile.binding_identity,
        endpoint=None if selected_connection is None else selected_connection.endpoint,
        target_id=None if target is None else target.target_id,
        query_parameters={} if selected_connection is None else selected_connection.query_parameters,
        network=admission.network, authentication_subject=subject, credential_slots=slots,
        headers=[] if selected_connection is None else selected_connection.headers,
        tools=tools, protocol=policy.protocol,
        limits=policy.limits, result=policy.result, schema_dialects=admission.schema_dialects,
        allow_unicode_names=policy.allow_unicode_names,
        result_adapter_ref=admission.result_adapter_ref,
    )
    if effective.endpoint is not None:
        effective.network_policy()
    if len(effective.model_dump_json().encode("utf-8")) > 128 * 1024:
        raise ValueError("MCP 运行配置超过上限")
    return PluginConfiguration(binding.plugin_id, binding.implementation_ref, policy.enabled,
        effective.model_dump_json(), dumps_canonical_json(selected_refs), display_name=policy.display_name)


def parse_mcp_effective_profile(configuration: PluginConfiguration) -> McpEffectiveProfile:
    """资源入口严格读取规范配置；启用草稿不能误入凭据读取或网络准备。"""
    if configuration.implementation_ref != MCP_IMPLEMENTATION_REF:
        raise ValueError("MCP 实现引用不匹配")
    if len(configuration.configuration_json.encode("utf-8")) > 128 * 1024:
        raise ValueError("MCP 运行配置超过上限")
    profile = McpEffectiveProfile.model_validate(read_json_object(configuration.configuration_json))
    if configuration.enabled and (
            profile.endpoint is None or not profile.tools or profile.authentication_subject is None):
        raise ValueError("MCP 启用配置不完整")
    refs = read_json_object(configuration.credential_refs_json)
    if set(profile.credential_slots.values()) != set(refs):
        raise ValueError("MCP 运行凭据槽与引用不一致")
    return profile
