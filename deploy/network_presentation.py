"""网络查询的纯人工视图；完整展示公开参数和定位，不做文件或进程查询。"""

import json
import unicodedata
from collections.abc import Mapping


def _text(value: object) -> str:
    """转义终端控制字符而不截断完整地址、字段或路径。"""
    raw = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True)
    return "".join(character if unicodedata.category(character) not in {"Cc", "Cf", "Cs"}
                   else f"\\u{ord(character):04x}" for character in raw)


def present_network(document: Mapping[str, object]) -> list[str]:
    """按组件展示配置、来源及独立运行证据，未知不渲染成通过。"""
    lines = ["实例网络配置（未测试连通性）", "实例：" + _text(document.get("instance")),
             "采集时间：" + _text(document.get("sampled_at"))]
    components = document.get("components", [])
    if not isinstance(components, list):
        return lines
    for item in components:
        if not isinstance(item, dict):
            continue
        lines.extend(("", f"[{_text(item.get('ref'))}] 方向={_text(item.get('direction'))} "
                      f"配置状态={_text(item.get('state'))}",
                      "  运行核对：" + _text(item.get("verification"))))
        for key, value in item.get("values", {}).items():
            lines.append(f"  {_text(key)}：{_text(value)}")
        for key, source in item.get("sources", {}).items():
            lines.append(f"  来源 {_text(key)}：{_text(source)}")
        if item.get("evidence"):
            lines.append("  证据：" + _text(item["evidence"]))
        if item.get("reason"):
            lines.append("  原因：" + _text(item["reason"]))
    if document.get("issues"):
        lines.append("未完成或需核对：" + _text(document["issues"]))
    return lines


def present_network_locations(_document: Mapping[str, object], context: Mapping[str, object]) -> list[str]:
    """路径来自同一次查询的人工定位旁路，不猜测或再次解析实例。"""
    locations = context.get("locations", {})
    if not isinstance(locations, Mapping):
        return []
    return ["", "配置位置：", *(f"  {_text(key)}：{_text(value)}" for key, value in locations.items())]
