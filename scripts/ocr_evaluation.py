"""仓外固定样本 OCR 评测入口；串行调用正式插件，按预先标注范围报告原始计数。"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import time
import unicodedata
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter

from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.plugins.models import (
    PLUGIN_BINARY_INPUT_MAX_BYTES,
    PluginBinaryResource,
    PluginCallContext,
    PluginConfiguration,
)
from agent_contracts.plugins.ocr import OcrDocument, ocr_text
from agent_contracts.runtime.native_model import read_json_object
from app.application.plugins.manager import PluginManager, PluginUnavailable
from internal_plugins.ocr.configuration import OcrModelDeployment
from internal_plugins.ocr.models import NativeOcrParameters, OcrExecutionSelection
from internal_plugins.ocr.provider import IMPLEMENTATION_REF, OcrProvider

_MANIFEST_FILENAME = "manifest.json"


def normalized(value: str) -> str:
    """只去布局空白并统一 Unicode 组合形式，不修正数字、标点或大小写。"""
    return "".join(unicodedata.normalize("NFC", value).split())


def edit_distance(expected: str, actual: str) -> int:
    """排除共同前后缀后精确计算编辑距离；两行动态规划的内存随较短剩余文本增长。"""
    if expected == actual:
        return 0
    start = 0
    expected_end, actual_end = len(expected), len(actual)
    common_limit = min(expected_end, actual_end)
    while start < common_limit and expected[start] == actual[start]:
        start += 1
    while expected_end > start and actual_end > start and expected[expected_end - 1] == actual[actual_end - 1]:
        expected_end -= 1
        actual_end -= 1
    expected, actual = expected[start:expected_end], actual[start:actual_end]
    if not expected:
        return len(actual)
    if not actual:
        return len(expected)
    if len(expected) < len(actual):
        expected, actual = actual, expected
    previous = list(range(len(actual) + 1))
    for row, left in enumerate(expected, 1):
        current = [row]
        for column, right in enumerate(actual, 1):
            current.append(min(current[-1] + 1, previous[column] + 1,
                               previous[column - 1] + (left != right)))
        previous = current
    return previous[-1]


def score_sample(annotation: dict[str, Any], document: OcrDocument | None) -> dict[str, Any]:
    """失败按空输出参与计数；真实表格只评分显式标注行，不外推整表结构准确率。"""
    if annotation["mode"] == "full_page_text":
        expected = normalized(annotation["text"])
        actual = normalized(ocr_text(document)) if document else ""
        return {"mode": "full_page_text", "characters": len(expected),
                "character_errors": edit_distance(expected, actual),
                "unexpected_characters_on_blank": len(actual) if not expected else 0}
    tables = [block.table for block in document.blocks if block.table] if document else []
    counters = dict(characters=0, character_errors=0, cells=0, exact_cells=0, numeric_cells=0,
                    exact_numeric_cells=0, missing_cells=0, extra_cells=0)

    def compare(expected: str, actual: str | None) -> None:
        gold, observed = normalized(expected), normalized(actual or "")
        counters["characters"] += len(gold)
        counters["character_errors"] += edit_distance(gold, observed)
        counters["cells"] += 1
        counters["exact_cells"] += int(actual is not None and gold == observed)
        counters["missing_cells"] += int(actual is None)
        if re.fullmatch(r"(?:RMB|HK\$|¥)?(?:[-+]?[0-9][0-9,]*(?:\.[0-9]+)?%?|\([0-9][0-9,]*(?:\.[0-9]+)?\))", gold):
            counters["numeric_cells"] += 1
            counters["exact_numeric_cells"] += int(actual is not None and gold == observed)

    if annotation["mode"] == "complete_table":
        gold_cells = {(cell["row"], cell["column"]): cell for cell in annotation["cells"]}
        # 自制图只包含一张表；多表不能择优匹配而隐藏多识别。
        actual_cells = {(cell.row, cell.column): cell for cell in tables[0].cells} if len(tables) == 1 else {}
        structure_matches = 0
        for position, gold in gold_cells.items():
            actual_cell = actual_cells.get(position)
            compare(gold["text"], actual_cell.text if actual_cell else None)
            structure_matches += int(actual_cell is not None and
                (actual_cell.rowspan, actual_cell.colspan) == (gold["rowspan"], gold["colspan"]))
        counters["extra_cells"] = (len(actual_cells.keys() - gold_cells.keys()) if len(tables) == 1
                                   else sum(len(table.cells) for table in tables))
        return {"mode": "complete_table", **counters, "table_count": len(tables),
                "structure_cells": len(gold_cells), "structure_matches": structure_matches,
                "dimensions_match": len(tables) == 1 and
                (tables[0].rows, tables[0].columns) == (annotation["rows"], annotation["columns"])}
    if annotation["mode"] != "selected_table_rows":
        raise ValueError("ocr_evaluation_annotation_mode_invalid")
    observed_rows: list[dict[int, str]] = []
    for table in tables:
        rows: dict[int, dict[int, str]] = {}
        for cell in table.cells:
            rows.setdefault(cell.row, {})[cell.column] = cell.text
        observed_rows.extend(rows.values())
    missing_rows = ambiguous_rows = matching_widths = 0
    anchor_column = annotation.get("anchor_column", 0)
    for expected_row in annotation["rows"]:
        anchor = normalized(expected_row[anchor_column])
        matches = [row for row in observed_rows if anchor_column in row
                   and normalized(row[anchor_column]) == anchor]
        missing_rows += int(not matches)
        ambiguous_rows += int(len(matches) > 1)
        actual_row = matches[0] if len(matches) == 1 else {}
        matching_widths += int(actual_row.keys() == set(range(len(expected_row))))
        for index, expected in enumerate(expected_row):
            compare(expected, actual_row.get(index))
        extra = [text for column, text in actual_row.items() if column >= len(expected_row)]
        counters["extra_cells"] += len(extra)
        counters["character_errors"] += sum(len(normalized(cell)) for cell in extra)
    return {"mode": "selected_table_rows", **counters, "annotated_rows": len(annotation["rows"]),
            "missing_rows": missing_rows, "ambiguous_rows": ambiguous_rows,
            "matching_row_widths": matching_widths}


def parse_manifest(content: bytes) -> dict[str, Any]:
    """解析冻结清单并拒绝重复或不安全的样本标识；计分不读取原图。"""
    value: dict[str, Any] = read_json_object(content.decode("utf-8"))
    identities: set[str] = set()
    for sample in value["samples"]:
        reference = sample["id"]
        if (not re.fullmatch(r"[a-z0-9-]{1,100}", reference) or reference in identities
                or reference + ".json" == _MANIFEST_FILENAME):
            raise ValueError("ocr_evaluation_sample_identity_invalid")
        identities.add(reference)
    if not identities:
        raise ValueError("ocr_evaluation_samples_empty")
    return value


async def run_samples(args: argparse.Namespace, manifest_content: bytes) -> None:
    """逐图核验实际提交的字节并保存独立回执；普通验证不会调用此 GPU 入口。"""
    manifest = parse_manifest(manifest_content)
    identity = manifest["identity"]
    model = OcrModelDeployment(model_ref="native", title="专用 OCR", adapter="unlimited",
        model_id="Unlimited-OCR-2", model_revision=identity["model_revision"],
        runtime_revision=identity["runtime_revision"], preprocessing_revision=identity["preprocessing_revision"],
        endpoint=args.endpoint, allowed_hosts=tuple(args.allowed_host), allowed_ip_cidrs=tuple(args.allowed_cidr),
        credential_key="service_token")
    selection = OcrExecutionSelection(configuration_revision=None, model=model.identity(), mode="off",
        parameters=NativeOcrParameters.model_validate(read_json_object(identity["parameters_json"])))
    configuration = PluginConfiguration("ocr", IMPLEMENTATION_REF, True,
        dumps_canonical_json({"models": [model.model_dump(mode="json")]}),
        '{"service_token":"evaluation_token"}')
    manager = PluginManager((OcrProvider(lambda _reference: args.token_file.read_text().strip()),))
    try:
        await manager.start((configuration,))
        contributions = manager.snapshot()
        if len(contributions) != 1:
            raise ValueError("ocr_evaluation_plugin_unavailable")
        args.output.mkdir(parents=True, exist_ok=False)
        (args.output / _MANIFEST_FILENAME).write_bytes(manifest_content)

        async def authorize() -> bool:
            return True  # 操作者显式提供的仓外评测图，不借用工作台主体或历史资料。

        for sample in manifest["samples"]:
            started = time.monotonic()
            image = (args.manifest.parent / sample["file"]).resolve()
            if not image.is_relative_to(args.manifest.parent.resolve()):
                raise ValueError("ocr_evaluation_image_invalid")
            with image.open("rb") as source:
                content = source.read(PLUGIN_BINARY_INPUT_MAX_BYTES + 1)
            if not content or len(content) > PLUGIN_BINARY_INPUT_MAX_BYTES:
                raise ValueError("ocr_evaluation_image_invalid")
            if hashlib.sha256(content).hexdigest() != sample["image_sha256"]:
                raise ValueError("ocr_evaluation_image_changed")
            context = PluginCallContext(sample["id"], "ocr_eval_" + sample["id"], started + 600,
                (PluginBinaryResource("image", sample["media_type"], content),))
            try:
                result = await manager.invoke(contributions[0], dumps_canonical_json({
                    "resource_ref": "image", "selection": selection.model_dump(mode="json")}), context,
                                              authorize=authorize)
                receipt = {"id": sample["id"], "status": result.status, "warnings": result.warnings,
                           "document": json.loads(result.value_json) if result.value_json else None}
            except (PluginUnavailable, TimeoutError) as error:
                receipt = {"id": sample["id"], "status": "failed", "document": None,
                           "warnings": [error.code if isinstance(error, PluginUnavailable) else "deadline_exceeded"]}
            receipt["wall_seconds"] = time.monotonic() - started
            (args.output / (sample["id"] + ".json")).write_text(
                json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")
            print(json.dumps({key: receipt[key] for key in ("id", "status", "warnings", "wall_seconds")}), flush=True)
    finally:
        await manager.aclose()


def report(manifest: dict[str, Any], results: Path) -> dict[str, Any]:
    """保留逐图原始计数和失败，按来源及标注方式汇总，避免混合分母产生误导。"""
    groups: dict[str, dict[str, Any]] = {}
    samples = []
    adapter = TypeAdapter(OcrDocument)
    for sample in manifest["samples"]:
        path = results / (sample["id"] + ".json")
        if path.exists():
            receipt: dict[str, Any] = read_json_object(path.read_text(encoding="utf-8"))
            if receipt.get("id") != sample["id"]:
                raise ValueError("ocr_evaluation_result_sample_changed")
        else:
            receipt = {"status": "missing_result", "document": None, "warnings": [], "wall_seconds": None}
        try:
            document = adapter.validate_python(receipt["document"]) if receipt["document"] is not None else None
        except ValueError:
            raise ValueError("ocr_evaluation_result_invalid") from None
        if (receipt["status"] in {"success", "degraded"}) != (document is not None):
            raise ValueError("ocr_evaluation_result_invalid")
        if document is not None and any(getattr(document, field) != value
                                       for field, value in manifest["identity"].items()):
            raise ValueError("ocr_evaluation_result_identity_changed")
        metrics = score_sample(sample["annotation"], document)
        key = sample["source"] + ":" + metrics["mode"]
        group = groups.setdefault(key, {"samples": 0, "failed": 0, "degraded": 0, "truncated": 0})
        group["samples"] += 1
        group["failed"] += int(receipt["status"] not in {"success", "degraded"})
        group["degraded"] += int(receipt["status"] == "degraded")
        group["truncated"] += int("output_truncated" in receipt["warnings"])
        for field, count in metrics.items():
            if type(count) is int:
                group[field] = group.get(field, 0) + count
        samples.append({"id": sample["id"], "status": receipt["status"], "warnings": receipt["warnings"],
                        "wall_seconds": receipt["wall_seconds"], "metrics": metrics})
    for group in groups.values():
        for metric, numerator, denominator in (("cer", "character_errors", "characters"),
                ("cell_exact_rate", "exact_cells", "cells"),
                ("numeric_cell_exact_rate", "exact_numeric_cells", "numeric_cells"),
                ("structure_cell_match_rate", "structure_matches", "structure_cells")):
            if denominator in group:
                group[metric] = group[numerator] / group[denominator] if group[denominator] else None
    return {"annotation_method": manifest["annotation_method"], "identity": manifest["identity"],
            "scope": "Annotated regions; whitespace/NFC normalization; no numeric correction or accuracy threshold",
            "groups": groups, "samples": samples}


def main() -> None:
    """推理与计分分开执行；完整输入、输出和报告必须由操作者放在仓外。"""
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="operation", required=True)
    for operation in ("run", "score"):
        command = sub.add_parser(operation)
        command.add_argument("--manifest", type=Path, required=True)
        command.add_argument("--output", type=Path, required=True)
        if operation == "run":
            command.add_argument("--endpoint", required=True)
            command.add_argument("--token-file", type=Path, required=True)
            command.add_argument("--allowed-host", action="append", required=True)
            command.add_argument("--allowed-cidr", action="append", default=[])
        else:
            command.add_argument("--results", type=Path, required=True)
    args = parser.parse_args()
    manifest_content = args.manifest.read_bytes()
    if args.operation == "run":
        asyncio.run(run_samples(args, manifest_content))
    else:
        manifest = parse_manifest(manifest_content)
        if (args.results / _MANIFEST_FILENAME).read_bytes() != manifest_content:
            raise ValueError("ocr_evaluation_manifest_changed")
        args.output.write_text(json.dumps(report(manifest, args.results), ensure_ascii=False, indent=2),
                               encoding="utf-8")


if __name__ == "__main__":
    main()
