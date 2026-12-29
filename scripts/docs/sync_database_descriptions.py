"""从结构所有者的唯一说明资源生成数据库参考文档，不连接现场或维护第二份对象语义。"""

from __future__ import annotations

import argparse
import ast
import posixpath
import re
from collections.abc import Iterator, Sequence
from functools import cache
from pathlib import Path

from agent_contracts.deployment.storage.descriptions import (
    DATABASE_DESCRIPTION_RESOURCES,
    DESCRIPTION_KINDS,
    DescriptionCatalog,
)
from scripts.common.console import print_detail, print_fail, print_pass
from scripts.common.generated_documents import (
    DATABASE_DESCRIPTION_REFERENCE_MARKER,
    DATABASE_DESCRIPTION_REFERENCE_PATHS,
)
from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.common.repository_outputs import read_repository_text_file, write_repository_text_files
from scripts.operations.database_descriptions import load_catalogs, offline_description_coverage

_KINDS = {
    "database": "数据库", "role": "角色", "schema": "命名空间", "table": "表", "column": "字段",
    "view": "视图", "function": "函数", "sequence": "序列", "index": "索引", "constraint": "约束", "trigger": "触发器",
    "policy": "行访问策略", "collection": "集合模板", "vector": "命名向量", "payload": "点元数据",
    "connection_function": "连接函数",
}


# 只摘录项目自身的顶层结构语句。保留约束、表达式与复合键的原始顺序，不拆字段或解释 SQL。
_RELATION = re.compile(
    r"(?:CREATE\s+TABLE|ALTER\s+TABLE(?:\s+ONLY)?|"
    r"CREATE\s+(?:UNIQUE\s+)?(?:INDEX|POLICY|TRIGGER)\b.*?\bON)\s+([\w.]+)",
    re.IGNORECASE | re.DOTALL,
)
_BASELINE_TOKEN = re.compile(
    r"(?P<comment>--[^\r\n]*|/\*.*?\*/)|"
    r"""\b[Ee]'(?:\\.|[^'\\])*'|'(?:''|[^'])*'|"(?:""|[^"])*"|"""
    r"(?P<tag>\$(?:[a-zA-Z_]\w*)?\$).*?(?P=tag)|(?P<end>;)",
    re.DOTALL,
)


def _baseline_statements(sql: str) -> Iterator[str]:
    """按受管分片的外层分号分句，整体跳过引号、函数体和注释中的分号。"""
    start = 0
    for token in _BASELINE_TOKEN.finditer(sql):
        if token.lastgroup == "end":
            yield sql[start:token.end()]
            start = token.end()
        elif token.lastgroup == "comment" and not sql[start:token.start()].strip():
            start = token.end()


def _table_definitions(catalog: DescriptionCatalog) -> dict[str, list[str]]:
    """把安装清单的静态建表、约束、索引和访问规则按根表集中展示。

    应用安装包已按语句分隔。知识库按顶层语句归类，允许缩进和分号后的行尾注释。
    表名按当前字典的身份格式核对，缺失或悬空时提示检查说明资源与提取范围。
    该摘录不执行 SQL，不代替现场目录的字段、授权和指纹核验。
    """
    domain = DATABASE_DESCRIPTION_RESOURCES[catalog.store].application_domain
    if domain is not None:
        from scripts.operations.application_schema import application_schema_bundle

        statements = application_schema_bundle(domain).ddl
    elif catalog.store == "postgres":
        from knowledge_base.adapters.postgres.baseline_resources import postgres_baseline_resources_v1

        statements = tuple(
            statement for part in postgres_baseline_resources_v1()
            for statement in _baseline_statements(part.read_text(encoding="utf-8"))
        )
    else:
        return {}

    result: dict[str, list[str]] = {item.identity: [] for item in catalog.select(kind="table")}
    created: set[str] = set()
    for statement in statements:
        sql = statement.strip()
        match = _RELATION.match(sql)
        if match is None:
            continue
        table = match.group(1)
        if domain is not None:
            table = table.removeprefix(domain + ".")
        if table not in result:
            raise ValueError(f"{catalog.store} 的 {table} 缺少表说明，请核对安装定义与说明资源")
        if re.match(r"CREATE\s+TABLE\b", sql, re.IGNORECASE):
            created.add(table)
        result[table].append(sql.removesuffix(";") + ";")
    if missing := result.keys() - created:
        raise ValueError(f"{catalog.store} 未找到建表定义 {sorted(missing)}，请核对安装清单和摘录范围")
    return result


def _source_anchor(filename: str, symbol: str) -> str:
    """Python 符号定位到当前定义行，其他资源沿用来源声明的片段。"""
    if not symbol or not filename.endswith(".py"):
        return "#" + symbol if symbol else ""
    module = ast.parse((REPOSITORY_ROOT / filename).read_text(encoding="utf-8"))
    for node in module.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            matched = node.name == symbol
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else (node.target,)
            matched = any(isinstance(target, ast.Name) and target.id == symbol for target in targets)
        else:
            matched = False
        if matched:
            return f"#L{node.lineno}"
    raise ValueError(f"说明来源的 Python 符号不存在：{filename}#{symbol}")


def render_reference(catalog: DescriptionCatalog, target: Path) -> str:
    """保留完整身份、中文语义和可点击实现来源，自动对象通过所属语义查询。"""
    @cache
    def source_link(source: str) -> str:
        filename, _, symbol = source.partition("#")
        relative = posixpath.relpath(filename, target.parent.as_posix())
        label = posixpath.basename(filename) + (" · " + symbol if symbol else "")
        return f"[{label}]({relative}{_source_anchor(filename, symbol)})"

    lines = [
        DATABASE_DESCRIPTION_REFERENCE_MARKER, "",
        f"# {DATABASE_DESCRIPTION_RESOURCES[catalog.store].title}对象说明", "",
        f"使用 `show --store {catalog.store} <完整身份>` 查询下列对象。连接实例的参数和权限见",
        "[现场检查和同步](README.md#现场检查和同步)。", "",
        f"说明摘要：`{catalog.digest}`。已登记对象：{len(catalog.objects)}。", "",
    ]
    definitions = _table_definitions(catalog)
    if definitions:
        lines.extend((
            "展开表下的安装定义可查看字段类型、可空性、默认值、约束和索引。"
            "未限定名称使用本域命名空间。摘录仅用于查阅，不能单独执行。", "",
        ))
    for kind in DESCRIPTION_KINDS:
        selected = catalog.select(kind=kind)
        if not selected:
            continue
        lines.extend((f"## {_KINDS[kind]}", ""))
        for item in selected:
            lines.extend((
                f"### `{item.identity}`", "", item.description, "",
                "定义与读写实现：" + "；".join(map(source_link, item.sources)) + "。", "",
            ))
            if kind == "table":
                lines.extend((
                    "<details>", "<summary>查看安装定义与关联约束</summary>", "",
                    "```sql", *definitions[item.identity], "```", "", "</details>", "",
                ))
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    """生成或核对已登记的存储参考文档，复用已有安全批量输出边界。"""
    parser = argparse.ArgumentParser(description="同步数据库对象中文参考文档")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true", help="更新生成参考文档")
    mode.add_argument("--check", action="store_true", help="只读检查生成差异")
    arguments = parser.parse_args(argv)
    try:
        catalogs, unavailable = load_catalogs()
        if unavailable:
            raise ValueError("生成完整参考需要仓库开发导入根，准备方式见 docs/database_descriptions/README.md")
        for catalog in catalogs:
            if offline_description_coverage(catalog)["coverage_status"] == "incomplete":
                raise ValueError(f"{catalog.store} 说明资源覆盖不完整")
        catalogs_by_store = {catalog.store: catalog for catalog in catalogs}
        if catalogs_by_store.keys() != DATABASE_DESCRIPTION_RESOURCES.keys():
            raise ValueError("说明生成输出与登记闭集不一致")
        outputs = tuple(
            (path, render_reference(catalogs_by_store[path.stem], path))
            for path in sorted(DATABASE_DESCRIPTION_REFERENCE_PATHS)
        )
        current = {path: read_repository_text_file(REPOSITORY_ROOT, path) for path, _ in outputs}
        changed = tuple((path, text) for path, text in outputs if current[path] != text)
        if arguments.write and changed:
            write_repository_text_files(
                REPOSITORY_ROOT, changed,
                expected_current_bytes={
                    path: text.encode("utf-8") if (text := current[path]) is not None else None
                    for path, _ in changed
                },
            )
        elif changed:
            print_fail("数据库说明参考文档有差异")
            print_detail("请核对说明资源与安装定义后运行 python -B -m scripts.docs.sync_database_descriptions --write")
            for path, _ in changed:
                print_detail(path.as_posix())
            return 1
    except (OSError, ValueError) as error:
        print_fail("数据库说明输入或输出")
        print_detail(str(error))
        return 1
    print_pass("数据库说明参考文档已同步" if arguments.write else "数据库说明参考文档无差异")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
