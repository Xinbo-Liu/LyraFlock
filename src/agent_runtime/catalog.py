"""本地工具的扁平参数目录。复杂或嵌套的 Schema 交给宿主实现 ToolCatalogPort。"""

from collections.abc import Iterable

from agent_runtime.native_model import read_json_object
from agent_runtime.tool_catalog import ToolArgumentIssue, ToolCatalogError, ToolSpec

_TYPES = {str: "string", int: "integer", bool: "boolean", float: "number",
          type(None): "null", list: "array", dict: "object"}
_BOUNDS = {"string": ("minLength", "maxLength"), "integer": ("minimum", "maximum"),
           "number": ("minimum", "maximum"), "boolean": ()}


def _matches(value: object, kind: str) -> bool:
    return _TYPES[type(value)] == kind or (kind == "number" and type(value) is int)


def _check_schema(spec: ToolSpec) -> dict[str, object]:
    """不支持的约束在登记时失败，避免派发时静默忽略。"""
    schema = spec.parameters
    props = schema.get("properties", {})
    required = schema.get("required", [])
    invalid = ToolCatalogError(spec.tool_ref, "unsupported_schema", "仅支持扁平对象及标量参数")
    if (schema.keys() - {"type", "properties", "required", "additionalProperties", "description"}
            or type(schema.get("additionalProperties", True)) is not bool
            or not isinstance(props, dict) or not isinstance(required, list)
            or any(type(key) is not str or key not in props for key in required)
            or len(set(required)) != len(required)):
        raise invalid
    for rule in props.values():
        if not isinstance(rule, dict) or not isinstance(kind := rule.get("type"), str) or kind not in _BOUNDS:
            raise invalid
        if rule.keys() - {"type", "description", "enum", *_BOUNDS[kind]}:
            raise invalid
        if "enum" in rule:
            choices = rule["enum"]
            if not isinstance(choices, list) or not choices or any(not _matches(v, kind) for v in choices):
                raise invalid
        for key in _BOUNDS[kind]:
            if key in rule:
                value = rule[key]
                if type(value) not in (float, int) or (kind == "string" and (type(value) is not int or value < 0)):
                    raise invalid
    return schema


class FlatToolCatalog:
    """只接受显式登记的工具，验证对象字段的类型、枚举和上下界。"""

    def __init__(self, specs: Iterable[ToolSpec]) -> None:
        self._tools: dict[str, tuple[ToolSpec, dict[str, object]]] = {}
        for spec in specs:
            if spec.tool_ref in self._tools:
                raise ToolCatalogError(spec.tool_ref, "duplicate_tool", "工具身份重复")
            self._tools[spec.tool_ref] = spec, _check_schema(spec)

    @property
    def specs(self) -> tuple[ToolSpec, ...]:
        return tuple(spec for spec, _ in self._tools.values())

    def _lookup(self, tool_ref: str) -> tuple[ToolSpec, dict[str, object]]:
        try:
            return self._tools[tool_ref]
        except KeyError:
            raise ToolCatalogError(tool_ref, "unknown_tool", "工具未登记") from None

    def get(self, tool_ref: str) -> ToolSpec:
        return self._lookup(tool_ref)[0]

    async def argument_issues(self, tool_ref: str, arguments_json: str) -> tuple[ToolArgumentIssue, ...]:
        """返回首个可修正的参数错误，避免将参数原值传入诊断。"""
        _, schema = self._lookup(tool_ref)
        args = read_json_object(arguments_json)
        props = schema.get("properties", {})
        required = schema.get("required", [])
        if not isinstance(props, dict) or not isinstance(required, list):
            raise ToolCatalogError(tool_ref, "unsupported_schema", "参数结构非法")
        for key in required:
            if key not in args:
                return (ToolArgumentIssue((key,), "required", "missing", (props[key]["type"],), ()),)
        for key, value in args.items():
            actual = _TYPES[type(value)]
            if key not in props:
                if schema.get("additionalProperties", True):
                    continue
                return (ToolArgumentIssue((), "additionalProperties", actual, (), ()),)
            rule = props[key]
            kind = rule["type"]
            if not _matches(value, kind):
                return (ToolArgumentIssue((key,), "type", actual, (kind,), ()),)
            if "enum" in rule and value not in rule["enum"]:
                return (ToolArgumentIssue((key,), "enum", actual, (kind,), (("enumSize", len(rule["enum"])),)),)
            for bound in _BOUNDS[kind]:
                if bound not in rule:
                    continue
                if not isinstance(value, str | int | float):
                    raise ToolCatalogError(tool_ref, "unsupported_schema", "参数范围非法")
                measured = len(value) if isinstance(value, str) else value
                limit = rule[bound]
                outside = measured < limit if bound.startswith("min") else measured > limit
                if outside:
                    return (ToolArgumentIssue((key,), bound, actual, (kind,), ((bound, limit),)),)
        return ()
