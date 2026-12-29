"""从冻结的 JSON Schema 提取无条件成立的字段约束，供协议表达和参数诊断共用。"""

from collections import defaultdict
from collections.abc import Iterable
from typing import Any
from urllib.parse import unquote

_TYPES = frozenset({"null", "boolean", "integer", "number", "string", "array", "object"})
_LOWER = {"minimum", "exclusiveMinimum", "minLength", "minItems", "minProperties"}
_UPPER = {"maximum", "exclusiveMaximum", "maxLength", "maxItems", "maxProperties"}


class SchemaFields:
    """只读取对象字段、数组项和本地引用；原 Schema 始终负责最终校验。"""

    def __init__(self, root: dict[str, Any] | bool) -> None:
        self.root = root if isinstance(root, dict) else {}
        self._draft7 = "draft-07" in str(self.root.get("$schema", ""))
        self._budget = 8192

    def _target(self, ref: object) -> object:
        if ref == "#":
            return self.root
        if not isinstance(ref, str) or not ref.startswith("#/"):
            return None
        node: Any = self.root
        for token in unquote(ref[2:]).split("/"):
            key = token.replace("~1", "/").replace("~0", "~")
            if isinstance(node, dict):
                node = node.get(key)
            elif isinstance(node, list) and key.isascii() and key.isdecimal() and len(key) < 9 and int(key) < len(node):
                node = node[int(key)]
            else:
                return None
        return node

    def terms(self, nodes: Iterable[object]) -> list[dict[str, Any]]:
        """展开同一位置的交集；每次遍历按节点身份判重，所有字段共用计算上界。"""
        stack = list(nodes)
        seen: set[int] = set()
        result = []
        while stack and self._budget > 0:
            node = stack.pop()
            if not isinstance(node, dict) or id(node) in seen:
                continue
            self._budget -= 1
            seen.add(id(node))
            if "$ref" in node:
                stack.append(self._target(node["$ref"]))
                if self._draft7:
                    continue
            result.append(node)
            if isinstance(node.get("allOf"), list):
                stack.extend(node["allOf"])
        return result

    def _types(self, terms: list[dict[str, Any]], depth: int = 0) -> set[str]:
        possible = set(_TYPES)
        for node in terms:
            declared = node.get("type")
            if isinstance(declared, (list, str)):
                names = {declared} if isinstance(declared, str) else {v for v in declared if isinstance(v, str)}
                if "number" in names:
                    names.add("integer")
                possible &= names
            values = [node["const"]] if "const" in node else node.get("enum")
            if isinstance(values, list):
                names = {
                    (
                        "integer"
                        if type(item) is float and item.is_integer()
                        else {
                            str: "string",
                            int: "integer",
                            float: "number",
                            bool: "boolean",
                            list: "array",
                            dict: "object",
                            type(None): "null",
                        }[type(item)]
                    )
                    for item in values
                }
                possible &= names
            if depth < 12:
                for keyword in ("anyOf", "oneOf"):
                    variants = node.get(keyword)
                    if isinstance(variants, list) and variants and self._budget > 0:
                        alternatives: set[str] = set()
                        for variant in variants:
                            alternatives.update(self._types(self.terms([variant]), depth + 1))
                            if alternatives == _TYPES:
                                break
                        possible &= alternatives
        return possible

    def facts(self, terms: list[dict[str, Any]]) -> tuple[tuple[str, ...], dict[str, int | float]]:
        """合并同一位置必然成立的类型和上下界；不把联合分支的单个限制当作通用规则。"""
        types = self._types(terms)
        if types == _TYPES:
            types = set()
        elif "number" in types:
            types.discard("integer")
        # 数值、字符串和容器的范围关键字不约束 null。仅一个非空分支时其边界恒成立。
        bounded = list(terms)
        for term in terms:
            for keyword in ("anyOf", "oneOf"):
                choices = term.get(keyword)
                if not isinstance(choices, list) or len(choices) != 2:
                    continue
                left, right = choices
                if left == {"type": "null"}:
                    bounded.extend(self.terms([right]))
                elif right == {"type": "null"}:
                    bounded.extend(self.terms([left]))
        bounds: dict[str, int | float] = {}
        for node in bounded:
            for key in (_LOWER | _UPPER) & node.keys():
                value = node[key]
                if type(value) in (int, float):
                    bounds[key] = (max if key in _LOWER else min)(value, bounds.get(key, value))
        return tuple(sorted(types)), bounds

    @staticmethod
    def _children(terms: list[dict[str, Any]]) -> dict[str, list[object]]:
        children: dict[str, list[object]] = defaultdict(list)
        for node in terms:
            fields = node.get("properties")
            if isinstance(fields, dict):
                for key, value in fields.items():
                    children[key].append(value)
        return children

    def at(self, path: tuple[str | int, ...]) -> list[dict[str, Any]]:
        """沿字段名和数组下标展开当地约束，未声明的位置不给出推测。"""
        terms = self.terms([self.root])
        for part in path:
            children: list[object] = []
            for node in terms:
                if isinstance(part, str):
                    fields = node.get("properties")
                    if isinstance(fields, dict) and part in fields:
                        children.append(fields[part])
                else:
                    prefix = node.get("prefixItems", node.get("items"))
                    if isinstance(prefix, list) and 0 <= part < len(prefix):
                        children.append(prefix[part])
                    else:
                        children.append(
                            node.get("additionalItems") if isinstance(node.get("items"), list) else node.get("items")
                        )
            terms = self.terms(children)
        return terms

    def protocol_schema(self) -> dict[str, Any]:
        """给直接读取 properties/items 的解析器提供确定类型，原断言和歧义分支逐字保留。"""

        def project(nodes: list[object], base: dict[str, Any], depth: int) -> dict[str, Any]:
            if depth > 24 or self._budget <= 0:
                return base
            terms = self.terms(nodes)
            result = dict(base)
            types, _ = self.facts(terms)
            if len(types) == 1:
                result["type"] = types[0]
            fields = dict(base["properties"]) if isinstance(base.get("properties"), dict) else {}
            for name, declarations in self._children(terms).items():
                prior = fields.get(name)
                if isinstance(prior, bool):
                    continue
                hint = project(declarations, prior if isinstance(prior, dict) else {}, depth + 1)
                if hint:
                    fields[name] = hint
            if fields:
                result["properties"] = fields
            items = [
                node["items"] for node in terms if isinstance(node.get("items"), dict) and not node.get("prefixItems")
            ]
            tuple_items = any(node.get("prefixItems") or isinstance(node.get("items"), list) for node in terms)
            if items and not tuple_items and not isinstance(base.get("items"), bool):
                hint = project(items, base.get("items", {}), depth + 1)
                if hint:
                    result["items"] = hint
            if fields.keys() - base.get("properties", {}).keys() and (
                "additionalProperties" in base or "unevaluatedProperties" in base
            ):
                # 新增解析提示不能使原本拒绝的字段通过原对象的闭集断言。
                result["allOf"] = [*base.get("allOf", []), base]
            return result

        return project([self.root], self.root, 0)
