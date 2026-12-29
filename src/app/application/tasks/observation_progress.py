"""观察的稳定事实身份；调用引用、分页回执和失败不构成新业务进展。"""

import json
from hashlib import sha256

from pydantic import JsonValue


def observation_digest(value: object) -> str:
    """只规范化 JSON 结构；正文空白、大小写和 Unicode 原义均保留。"""
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _reference_value(value: JsonValue, identities: dict[str, str], observation_ref: str | None) -> JsonValue:
    """只替换真实观察引用及其局部编号，不凭业务字典的字段名称猜测元数据。"""
    if isinstance(value, dict):
        return {key: _reference_value(member, identities, observation_ref) for key, member in value.items()}
    if isinstance(value, list):
        return [_reference_value(member, identities, observation_ref) for member in value]
    if isinstance(value, str):
        if value in identities:
            return identities[value]
        if observation_ref and value.startswith(observation_ref + ":"):
            return "$observation:" + value[len(observation_ref) + 1:]
    return value


def _progress_value(record: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """按观察合同消去调用身份，保留原文、来源版本及任意嵌套业务字段的真实变化。"""
    value = dict(record)
    reference = value.pop("observation_ref", None)
    observation_ref = reference if isinstance(reference, str) else None
    identities = {observation_ref: "$observation"} if observation_ref else {}
    # 这些是观察信封的定位/授权字段，不是 data 中碰巧同名的业务事实。
    for field in ("view", "reread_of", "source_bindings", "unavailable_identity"):
        value.pop(field, None)
    for component, field in (("citations", "citation_id"), ("reading_coverage", "reading_ref"),
                              ("calculations", "calculation_ref")):
        items = value.get(component, [])
        assert isinstance(items, list)
        normalized: list[JsonValue] = []
        for item in items:
            assert isinstance(item, dict)
            fact = dict(item)
            identity = fact.pop(field)
            assert isinstance(identity, str)
            if component == "calculations":
                fact["citation_ids"] = _reference_value(fact.get("citation_ids", []), identities, observation_ref)
            identities[identity] = component + ":" + observation_digest(fact)
            normalized.append(fact)
        value[component] = normalized
    payload = value.get("result_payload")
    result_ref = payload.get("result_ref") if isinstance(payload, dict) else None
    if isinstance(payload, dict):
        # 完整业务值原样比较，只移除结果信封自己的定位引用。
        value["result_payload"] = {key: member for key, member in payload.items() if key != "result_ref"}
    if isinstance(result_ref, str):
        sources = value.get("source_refs", [])
        assert isinstance(sources, list)
        value["source_refs"] = ["$result" if source == result_ref else source for source in sources]
    data = value.get("data", {})
    assert isinstance(data, dict)
    data = dict(data)
    if isinstance(result_ref, str) and data.get("result_ref") == result_ref:
        data["result_ref"] = "$result"
    if value.get("tool_ref") == "attachment.read":
        # 请求偏移与续读参数只定位材料；新证据由实际引用、内容及阅读范围判断。
        data.pop("offset", None)
        data.pop("next_read", None)
    # 阅读视图只有引用字段标识本次调用，原文、单元格地址和材料标识均按原值比较。
    tool = value.get("tool_ref")
    view = {"attachment.read": "auxiliary_passages", "knowledge.search": "evidence_views",
            "knowledge.read": "units"}.get(tool) if isinstance(tool, str) else None
    items = data.pop(view) if view and isinstance(data.get(view), list) else None
    normalized_data = _reference_value(data, identities, observation_ref)
    assert isinstance(normalized_data, dict)
    if view and isinstance(items, list):
        normalized_data[view] = [
            item | {"citation_id": _reference_value(item["citation_id"], identities, observation_ref)}
            if isinstance(item, dict) and "citation_id" in item else item for item in items
        ]
    value["data"] = normalized_data
    artifacts = value.get("artifacts", [])
    assert isinstance(artifacts, list)
    normalized_artifacts: list[JsonValue] = []
    for item in artifacts:
        assert isinstance(item, dict)
        artifact = dict(item)
        artifact.pop("card_ref", None)
        if isinstance(result_ref, str) and artifact.get("result_ref") == result_ref:
            artifact["result_ref"] = "$result"
        normalized_artifacts.append(artifact)
    value["artifacts"] = normalized_artifacts
    return value


def observation_progress_key(record: dict[str, JsonValue]) -> str | None:
    """按实际观察比较新事实；空观察、控制确认、上下文回读及失败不构成业务进展。"""
    if (record.get("status") != "success" or record.get("reread_of")
            or record.get("tool_ref") in {
                "task.observe", "task.list_tools", "task.prepare_answer", "task.prepare_document",
                "agent.read_context", "agent.delegate"}):
        return None
    if record.get("tool_ref") in {"agent.read", "agent.wait"}:
        text = record.get("text")
        if not isinstance(text, str):
            return None
        try:
            receipt = json.loads(text)
        except json.JSONDecodeError:
            # 纯文本反馈和超长结果收据均不含可比较的完整子任务结果。
            return None
        result = receipt.get("result") if isinstance(receipt, dict) else None
        if (not isinstance(result, dict) or receipt.get("status") != "completed"
                or not isinstance(result.get("outputs"), list)):
            return None
        # read/wait 是同一结果的采用方式；子任务引用和调度状态不属于完整答案的业务值。
        record = record | {"tool_ref": "agent.read", "text": "", "data": result}
    value = _progress_value(record)
    # 只检查观察外层是否有内容；结构化空结果仍由所在字段表达事实。
    if not any(member.strip() if isinstance(member, str) else member
               for name, member in value.items() if name not in {"tool_ref", "status"}):
        return None
    return observation_digest(value)
