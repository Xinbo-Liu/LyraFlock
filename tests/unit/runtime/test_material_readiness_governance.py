"""材料准入最小运行契约与严格策略加载回归测试。"""

import json
import math
import os
import subprocess
import sys
from pathlib import Path
from typing import Never

import pytest
from pydantic import ValidationError

from agent_contracts.foundation import strict_json
from agent_contracts.foundation.strict_json import StrictJsonError, loads_strict_json
from app.infrastructure.json_files import load_strict_json_file
from app.policies import MATERIAL_READINESS_POLICY_RESOURCE
from app.policies.material_readiness import load_default_material_readiness_registry
from app.schemas.material_readiness import (
    MaterialDomain,
    MaterialReadinessItem,
    MaterialReadinessRegistry,
)


def _blocked_item(domain: MaterialDomain) -> MaterialReadinessItem:
    """构造一个明确阻断的当前运行域条目。

    参数:
        domain（MaterialDomain）表示模型服务或 Recognition 服务材料域。

    返回:
        MaterialReadinessItem: 具有明确阻断原因的条目。
    """

    return MaterialReadinessItem(
        domain=domain,
        real_integration_allowed=False,
        block_reason_code=f"{domain.value.upper()}_TEST_BLOCKED",
    )


def test_policy_contains_only_complete_current_runtime_domains() -> None:
    """默认策略登记现有集成域，并明确区分准入决定与阻断原因。"""

    registry = load_default_material_readiness_registry()
    items_by_domain = {item.domain: item for item in registry.items}

    assert set(items_by_domain) == set(MaterialDomain) == {
        MaterialDomain.MODEL_SERVICE,
    }
    model_item = items_by_domain[MaterialDomain.MODEL_SERVICE]
    assert model_item.real_integration_allowed
    assert model_item.block_reason_code is None
    assert all(set(item.model_dump()) == {"domain", "real_integration_allowed", "block_reason_code"}
               for item in registry.items)
    assert MaterialReadinessItem(
        domain=MaterialDomain.MODEL_SERVICE, real_integration_allowed=True,
    ).block_reason_code is None


def test_registry_rejects_duplicate_material_domains() -> None:
    """登记不能包含重复材料域，避免准入决定有歧义。"""

    model_item = _blocked_item(MaterialDomain.MODEL_SERVICE)

    with pytest.raises(ValidationError, match="材料域不得重复登记"):
        MaterialReadinessRegistry(items=(model_item, model_item))


@pytest.mark.parametrize(
    ("payload", "expected_failure"),
    [
        (
            {
                "domain": MaterialDomain.MODEL_SERVICE,
                "real_integration_allowed": True,
                "block_reason_code": "MODEL_BLOCKED",
            },
            "放行不得同时声明阻断原因",
        ),
        (
            {
                "domain": MaterialDomain.MODEL_SERVICE,
                "real_integration_allowed": False,
                "unknown_field": "unexpected",
                "block_reason_code": "MODEL_BLOCKED",
            },
            "Extra inputs are not permitted",
        ),
        (
            {
                "domain": MaterialDomain.MODEL_SERVICE,
                "real_integration_allowed": False,
            },
            "阻断必须声明原因码",
        ),
    ],
)
def test_item_rejects_conflicting_admission_decision(
    payload: dict[str, object],
    expected_failure: str,
) -> None:
    """准入决策、阻断原因和输入字段必须符合严格合同。

    参数:
        payload（dict[str, object]）表示待校验的最小材料项字段。
        expected_failure（str）表示预期稳定校验摘要。
    """

    with pytest.raises(ValidationError, match=expected_failure):
        MaterialReadinessItem.model_validate(payload)


@pytest.mark.parametrize(
    "payload",
    [
        '{"items":[],"items":[]}',
        (
            '{"items":['
            '{"domain":"model_service","domain":"recognition_service",'
            '"real_integration_allowed":false,"block_reason_code":"BLOCKED"}]}'
        ),
        '{"items":[],"weight":NaN}',
    ],
)
def test_policy_loader_rejects_duplicate_keys_and_nonstandard_numbers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    payload: str,
) -> None:
    """材料策略在 Schema 之前必须拒绝任意层重复 key 和非标准 JSON 数值。"""

    monkeypatch.setattr("app.policies.material_readiness.resources.files", lambda _anchor: tmp_path)
    policy_path = tmp_path / MATERIAL_READINESS_POLICY_RESOURCE
    policy_path.write_text(payload, encoding="utf-8")

    with pytest.raises(StrictJsonError):
        load_default_material_readiness_registry()


def test_policy_loader_rejects_invalid_utf8_and_oversized_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """材料策略包资源的编码与 16 KiB 大小上限必须在实际加载入口失败关闭。"""

    monkeypatch.setattr("app.policies.material_readiness.resources.files", lambda _anchor: tmp_path)
    policy_path = tmp_path / MATERIAL_READINESS_POLICY_RESOURCE
    policy_path.write_bytes(b"\xff")
    with pytest.raises(StrictJsonError, match="UTF-8"):
        load_default_material_readiness_registry()

    policy_path.write_bytes(b" " * (16 * 1024 + 1))
    with pytest.raises(StrictJsonError, match="大小上限"):
        load_default_material_readiness_registry()


@pytest.mark.parametrize("payload", ("1e400", "-1e400", '{"value":[1e400]}', '{"value":[-1e400]}'))
def test_strict_json_rejects_exponent_overflow_at_any_depth(payload: str) -> None:
    """标准数值 token 转为无穷大时，根值与嵌套值都在同一解码入口拒绝。"""

    with pytest.raises(StrictJsonError, match="非有限数值"):
        loads_strict_json(payload)


@pytest.mark.parametrize("payload", ("1.25", "1e308", "1e-400", "-0.0"))
def test_strict_json_preserves_standard_finite_float_conversion(payload: str) -> None:
    """有限边界、下溢和负零保留标准浮点转换，不引入第二套数值精度规则。"""

    result = loads_strict_json(payload)
    assert type(result) is float
    assert result == float(payload)
    assert math.copysign(1.0, result) == math.copysign(1.0, float(payload))


def test_strict_json_file_uses_the_same_finite_number_boundary(tmp_path: Path) -> None:
    """文件读取必须继承文本入口的数值拒绝规则，不能形成另一条宽松解析路径。"""

    payload = b'{"threshold":1e400}'
    source = tmp_path / "policy.json"
    source.write_bytes(payload)
    with pytest.raises(StrictJsonError, match="非有限数值"):
        load_strict_json_file(source, max_bytes=len(payload))


def test_strict_json_normalizes_parser_capacity_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """解析器耗尽自身递归容量时仍返回唯一异常类型，不依赖解释器的具体深度限额。"""

    def exhausted_parser(*_args: object, **_kwargs: object) -> Never:
        """模拟标准解析器到达结构容量边界，不创建不受限的深层对象。"""

        raise RecursionError("parser-capacity-detail")

    monkeypatch.setattr(json, "loads", exhausted_parser)
    with pytest.raises(StrictJsonError, match="文本无法解析") as captured:
        strict_json.loads_strict_json("{}")
    assert isinstance(captured.value.__cause__, RecursionError)
    assert "parser-capacity-detail" not in str(captured.value)


@pytest.mark.skipif(sys.platform != "linux", reason="真实 FIFO 与文件描述符检查需要 Linux")
def test_strict_json_rejects_fifo_replacement_before_blocking_open(tmp_path: Path) -> None:
    """普通文件在检查与打开之间变为 FIFO 时必须拒绝，不能等待写端或泄漏句柄。"""

    target = tmp_path / "policy.json"
    target.write_bytes(b"{}")
    completed = subprocess.run(
        [
            sys.executable,
            "-S",
            "-c",
            "import os, sys\n"
            "assert sys.flags.no_site\n"
            "from pathlib import Path\n"
            "from app.infrastructure import json_files\n"
            "from agent_contracts.foundation.strict_json import StrictJsonError\n"
            "target = Path(sys.argv[1])\n"
            "original_open = os.open\n"
            "def replace_on_open(path, flags, *args, **kwargs):\n"
            "    if Path(path) == target:\n"
            "        target.unlink()\n"
            "        os.mkfifo(target, mode=0o600)\n"
            "    return original_open(path, flags, *args, **kwargs)\n"
            "before = set(os.listdir('/proc/self/fd'))\n"
            "json_files.os.open = replace_on_open\n"
            "try:\n"
            "    json_files.load_strict_json_file(target, max_bytes=32)\n"
            "except StrictJsonError as error:\n"
            "    assert '读取期间发生变化' in str(error)\n"
            "    assert str(target) not in str(error)\n"
            "else:\n"
            "    raise AssertionError('FIFO replacement was accepted')\n"
            "finally:\n"
            "    os.open = original_open\n"
            "assert set(os.listdir('/proc/self/fd')) == before\n",
            str(target),
        ],
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
