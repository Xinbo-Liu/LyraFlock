"""从唯一建库 SQL 与实际 ``pg_proc`` 属性形成相同的函数身份。

声明读取只接受基线使用的函数语法，不解释函数正文。参数默认值只接受常量，观察时也不
执行默认表达式；所有者由 schema 策略独立给定，授权继续由完整目录检查核验。
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from knowledge_base.adapters.postgres.baseline_resources import PostgresBaselineResourceError
from knowledge_base.adapters.postgres.protocol import PostgresCursorPort

_DOLLAR_QUOTE = re.compile(r"\$(?:[A-Za-z_][A-Za-z_0-9]*)?\$")
_TYPE_NAMES = {
    "bigint": "int8", "integer": "int4", "boolean": "bool",
    "timestamptz": "timestamptz", "uuid": "uuid", "bytea": "bytea", "jsonb": "jsonb",
    "text": "text", "oid": "oid", "pg_lsn": "pg_lsn", "trigger": "trigger", "void": "void",
}


@dataclass(frozen=True, slots=True)
class _Token:
    """区分关键字、标点和不再解释的字符串内容。"""

    kind: str
    value: str


def _tokens(sql: str) -> Iterator[_Token]:
    """按 PostgreSQL 引号和嵌套注释边界读取，分号只在普通文本中分隔语句。"""
    index = 0
    while index < len(sql):
        char = sql[index]
        if char.isspace():
            index += 1
        elif sql.startswith("--", index):
            newline = sql.find("\n", index + 2)
            index = len(sql) if newline < 0 else newline + 1
        elif sql.startswith("/*", index):
            depth = 1
            index += 2
            while depth and index < len(sql):
                if sql.startswith("/*", index):
                    depth += 1
                    index += 2
                elif sql.startswith("*/", index):
                    depth -= 1
                    index += 2
                else:
                    index += 1
            if depth:
                raise PostgresBaselineResourceError("PostgreSQL 基线含未闭合块注释")
        elif char in "'\"" or (char in "Ee" and sql[index:index + 2].lower() == "e'"):
            escaped = char in "Ee"
            if escaped:
                index += 1
                char = "'"
            index += 1
            content: list[str] = []
            while index < len(sql):
                current = sql[index]
                index += 1
                if escaped and current == "\\":
                    if index == len(sql):
                        raise PostgresBaselineResourceError("PostgreSQL 基线含未闭合转义字符串")
                    content.extend((current, sql[index]))
                    index += 1
                elif current == char:
                    if index < len(sql) and sql[index] == char:
                        content.append(char)
                        index += 1
                    else:
                        break
                else:
                    content.append(current)
            else:
                raise PostgresBaselineResourceError("PostgreSQL 基线含未闭合引号")
            kind = "escaped_string" if escaped else "string" if char == "'" else "identifier"
            yield _Token(kind, "".join(content))
        elif char == "$" and (match := _DOLLAR_QUOTE.match(sql, index)) is not None:
            start = match.end()
            end = sql.find(match.group(), start)
            if end < 0:
                raise PostgresBaselineResourceError("PostgreSQL 基线含未闭合函数正文")
            yield _Token("body", sql[start:end])
            index = end + len(match.group())
        elif char.isalpha() or char == "_":
            end = index + 1
            while end < len(sql) and (sql[end].isalnum() or sql[end] in "_$"):
                end += 1
            yield _Token("word", sql[index:end].lower())
            index = end
        else:
            symbol = "::" if sql.startswith("::", index) else char
            yield _Token("symbol", symbol)
            index += len(symbol)


@dataclass(slots=True)
class _Declaration:
    """逐项消费声明；未识别内容不能成为被省略的函数属性。"""

    tokens: Sequence[_Token]
    index: int = 0

    def accept(self, value: str) -> bool:
        if self.index < len(self.tokens) and self.tokens[self.index] == _Token(
            "word" if value[0].isalpha() else "symbol", value
        ):
            self.index += 1
            return True
        return False

    def expect(self, value: str) -> None:
        if not self.accept(value):
            raise PostgresBaselineResourceError("PostgreSQL 基线函数声明语法不受支持")

    def take(self, *kinds: str) -> str:
        if self.index == len(self.tokens) or self.tokens[self.index].kind not in kinds:
            raise PostgresBaselineResourceError("PostgreSQL 基线函数声明不完整或语法不受支持")
        value = self.tokens[self.index].value
        self.index += 1
        return value

    def identifier(self) -> str:
        value = self.take("word", "identifier")
        if re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", value) is None:
            raise PostgresBaselineResourceError("PostgreSQL 基线函数标识符不受支持")
        return value

    def type_name(self) -> str:
        name = self.identifier()
        if self.accept("."):
            schema, name = name, self.identifier()
            if schema == "pg_catalog":
                name = _TYPE_NAMES.get(name, name)
        else:
            schema = "pg_catalog"
            if name == "timestamp":
                self.expect("with")
                self.expect("time")
                self.expect("zone")
                name = "timestamptz"
            if name not in _TYPE_NAMES:
                raise PostgresBaselineResourceError("PostgreSQL 基线函数含未登记的参数类型")
            name = _TYPE_NAMES[name]
        if self.accept("["):
            self.expect("]")
            name = "_" + name
        return schema + "." + name

    def default_value(self, argument_type: str) -> object:
        if self.accept("("):
            value = self.default_value(argument_type)
            self.expect(")")
        elif self.accept("null"):
            value = None
        elif self.accept("false"):
            value = False
        elif self.accept("true"):
            value = True
        elif self.accept("array"):
            self.expect("[")
            self.expect("]")
            value = []
            if not argument_type.startswith("pg_catalog._"):
                raise PostgresBaselineResourceError("PostgreSQL 基线函数默认数组类型不一致")
        else:
            literal = self.take("string")
            if not (
                literal == "[]" and argument_type == "pg_catalog.jsonb"
                or literal == "{}" and argument_type.startswith("pg_catalog._")
            ):
                raise PostgresBaselineResourceError("PostgreSQL 基线函数默认值不是受支持的常量")
            value = []
        if isinstance(value, bool) and argument_type != "pg_catalog.bool":
            raise PostgresBaselineResourceError("PostgreSQL 基线函数默认布尔值类型不一致")
        if self.accept("::") and self.type_name() != argument_type:
            raise PostgresBaselineResourceError("PostgreSQL 基线函数默认值转换类型不一致")
        return value


def _function_row(
    name: str, owner: str, security_definer: bool, configuration: Sequence[str], identity: Mapping[str, object],
) -> str:
    """配置按键规范排序；正文、参数和执行属性共用一个规范 JSON 摘要。"""
    settings: dict[str, str] = {}
    for item in configuration:
        key, separator, value = item.partition("=")
        key = key.lower()
        if not key or not separator or key in settings:
            raise PostgresBaselineResourceError("PostgreSQL 函数配置身份无效")
        settings[key] = value
    config = ",".join(f"{key}={value}" for key, value in sorted(settings.items()))
    digest = hashlib.sha256(canonical_json_bytes_v1({
        "attributes": dict(identity), "configuration": settings,
    })).hexdigest()
    return f"{name}|{owner}|{int(security_definer)}|{config}|sha256:{digest}"


def _function_declaration(tokens: Sequence[_Token], schema_owners: Mapping[str, str]) -> str:
    declaration = _Declaration(tokens)
    declaration.expect("create")
    declaration.expect("function")
    schema = declaration.identifier()
    declaration.expect(".")
    name = schema + "." + declaration.identifier()
    if schema not in schema_owners:
        raise PostgresBaselineResourceError("PostgreSQL 基线函数 schema 不属于所有者策略")
    declaration.expect("(")
    arguments: list[list[str]] = []
    defaults: list[object] = []
    if not declaration.accept(")"):
        while True:
            argument_name, argument_type = declaration.identifier(), declaration.type_name()
            arguments.append([argument_name, "i", argument_type])
            if declaration.accept("default"):
                defaults.append(declaration.default_value(argument_type))
            elif defaults:
                raise PostgresBaselineResourceError("PostgreSQL 基线函数默认参数必须连续位于末尾")
            if declaration.accept(")"):
                break
            declaration.expect(",")
    declaration.expect("returns")
    returns_set = False
    if declaration.accept("table"):
        returns_set = True
        declaration.expect("(")
        outputs: list[list[str]] = []
        while True:
            outputs.append([declaration.identifier(), "t", declaration.type_name()])
            if declaration.accept(")"):
                break
            declaration.expect(",")
        return_type = outputs[0][2] if len(outputs) == 1 else "pg_catalog.record"
        arguments.extend(outputs)
    else:
        returns_set = declaration.accept("setof")
        return_type = declaration.type_name()
    identity: dict[str, object] = {
        "language": "", "kind": "f", "strict": False, "leakproof": False,
        "returns_set": returns_set, "volatility": "v", "parallel": "u", "cost": "100",
        "rows": "1000" if returns_set else "0", "arguments": arguments, "returns": return_type,
        "defaults": defaults, "body": "", "binary": None, "sql_body": False,
        "variadic": False, "support": False, "transforms": False,
    }
    security_definer = False
    configuration: list[str] = []
    seen: set[str] = set()
    while declaration.index < len(tokens):
        attribute = declaration.take("word")
        key = "volatility" if attribute in {"immutable", "stable", "volatile"} else attribute
        if key != "set" and key in seen:
            raise PostgresBaselineResourceError("PostgreSQL 基线函数属性重复")
        seen.add(key)
        if attribute == "language":
            language = declaration.identifier()
            if language not in {"sql", "plpgsql"}:
                raise PostgresBaselineResourceError("PostgreSQL 基线函数语言不受支持")
            identity["language"] = language
        elif key == "volatility":
            identity[key] = attribute[0]
        elif attribute == "strict":
            identity["strict"] = True
        elif attribute == "security":
            mode = declaration.take("word")
            if mode not in {"definer", "invoker"}:
                raise PostgresBaselineResourceError("PostgreSQL 基线函数执行身份无效")
            security_definer = mode == "definer"
        elif attribute == "set":
            setting = declaration.identifier().lower()
            declaration.expect("to")
            value = declaration.take("string")
            if setting == "search_path" and not value:
                value = '""'
            configuration.append(f"{setting}={value}")
        elif attribute == "as":
            identity["body"] = declaration.take("body")
        else:
            raise PostgresBaselineResourceError("PostgreSQL 基线函数含未识别属性")
    if not {"language", "as"} <= seen or 'search_path=""' not in configuration:
        raise PostgresBaselineResourceError("PostgreSQL 基线函数必须声明语言、正文及空 search_path")
    return _function_row(name, schema_owners[schema], security_definer, configuration, identity)


def baseline_function_rows(sql: str, schema_owners: Mapping[str, str]) -> tuple[str, ...]:
    """从有序基线提取完整函数身份，拒绝重复名称及未知函数声明形式。"""
    statement: list[_Token] = []
    rows: list[str] = []
    names: set[str] = set()
    for token in _tokens(sql):
        if token != _Token("symbol", ";"):
            statement.append(token)
            continue
        if statement[:1] == [_Token("word", "create")]:
            if statement[1:2] == [_Token("word", "function")]:
                row = _function_declaration(statement, schema_owners)
                name = row.split("|", 1)[0]
                if name in names:
                    raise PostgresBaselineResourceError("PostgreSQL 基线函数名称重复")
                names.add(name)
                rows.append(row)
            elif any(token == _Token("word", "function") for token in statement[1:4]):
                raise PostgresBaselineResourceError("PostgreSQL 基线只接受一次创建的函数声明")
        statement = []
    if statement:
        raise PostgresBaselineResourceError("PostgreSQL 基线最后一条语句未结束")
    return tuple(sorted(rows))


def read_function_rows(cursor: PostgresCursorPort) -> tuple[str, ...]:
    """读取函数原始属性与正文；默认常量只做解析，不调用待验证函数或表达式。"""
    cursor.execute(
        """
        SELECT namespace.nspname || '.' || procedure.proname, owner.rolname,
               procedure.prosecdef, COALESCE(procedure.proconfig, ARRAY[]::text[]),
               pg_catalog.jsonb_build_object(
                   'language', language.lanname, 'kind', procedure.prokind,
                   'strict', procedure.proisstrict, 'leakproof', procedure.proleakproof,
                   'returns_set', procedure.proretset, 'volatility', procedure.provolatile,
                   'parallel', procedure.proparallel, 'cost', procedure.procost::text,
                   'rows', procedure.prorows::text,
                   'arguments', COALESCE((
                       SELECT pg_catalog.jsonb_agg(pg_catalog.jsonb_build_array(
                           COALESCE(procedure.proargnames[argument.ordinality], ''),
                           COALESCE(procedure.proargmodes[argument.ordinality], 'i'),
                           type_namespace.nspname || '.' || argument_type.typname
                       ) ORDER BY argument.ordinality)
                       FROM pg_catalog.unnest(COALESCE(procedure.proallargtypes, procedure.proargtypes::oid[]))
                            WITH ORDINALITY AS argument(type_oid, ordinality)
                       JOIN pg_catalog.pg_type AS argument_type ON argument_type.oid = argument.type_oid
                       JOIN pg_catalog.pg_namespace AS type_namespace ON type_namespace.oid = argument_type.typnamespace
                   ), '[]'::jsonb),
                   'returns', return_namespace.nspname || '.' || return_type.typname,
                   'defaults', pg_catalog.pg_get_expr(procedure.proargdefaults, 0),
                   'body', procedure.prosrc, 'binary', procedure.probin,
                   'sql_body', procedure.prosqlbody IS NOT NULL,
                   'variadic', procedure.provariadic <> 0, 'support', procedure.prosupport <> 0,
                   'transforms', procedure.protrftypes IS NOT NULL
               ), procedure.pronargdefaults
        FROM pg_catalog.pg_proc AS procedure
        JOIN pg_catalog.pg_namespace AS namespace ON namespace.oid = procedure.pronamespace
        JOIN pg_catalog.pg_roles AS owner ON owner.oid = procedure.proowner
        JOIN pg_catalog.pg_language AS language ON language.oid = procedure.prolang
        JOIN pg_catalog.pg_type AS return_type ON return_type.oid = procedure.prorettype
        JOIN pg_catalog.pg_namespace AS return_namespace ON return_namespace.oid = return_type.typnamespace
        WHERE namespace.nspname <> 'information_schema' AND namespace.nspname !~ '^pg_'
        ORDER BY namespace.nspname, procedure.proname, procedure.proargtypes
        """,
        (),
    )
    rows: list[str] = []
    for name, owner, security_definer, configuration, raw_identity, default_count in cursor.fetchall():
        if (
            not isinstance(name, str) or not isinstance(owner, str) or type(security_definer) is not bool
            or not isinstance(configuration, list) or any(not isinstance(item, str) for item in configuration)
            or not isinstance(raw_identity, dict)
        ):
            raise PostgresBaselineResourceError("PostgreSQL 函数目录身份格式无效")
        identity: dict[str, object] = dict(raw_identity)
        arguments = identity["arguments"]
        default_sql = identity["defaults"]
        if not isinstance(arguments, list) or type(default_count) is not int or default_count < 0:
            raise PostgresBaselineResourceError("PostgreSQL 函数默认参数数量无效")
        input_types: list[str] = []
        for argument in arguments:
            if not isinstance(argument, list) or len(argument) != 3 or not all(isinstance(v, str) for v in argument):
                raise PostgresBaselineResourceError("PostgreSQL 函数参数身份格式无效")
            if argument[1] in {"i", "b", "v"}:
                input_types.append(argument[2])
        defaults: list[object] = []
        if default_count:
            if not isinstance(default_sql, str) or default_count > len(input_types):
                raise PostgresBaselineResourceError("PostgreSQL 函数默认参数身份无效")
            declaration = _Declaration(tuple(_tokens(default_sql)))
            for index, argument_type in enumerate(input_types[-default_count:]):
                if index:
                    declaration.expect(",")
                defaults.append(declaration.default_value(argument_type))
            if declaration.index != len(declaration.tokens):
                raise PostgresBaselineResourceError("PostgreSQL 函数默认表达式不受支持")
        elif default_sql is not None:
            raise PostgresBaselineResourceError("PostgreSQL 函数默认参数数量与表达式不一致")
        identity["defaults"] = defaults
        rows.append(_function_row(name, owner, security_definer, configuration, identity))
    return tuple(sorted(rows))
