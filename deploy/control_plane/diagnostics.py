"""构造控制面错误，合并可公开的定位信息并投影脱敏诊断文档。"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from deploy.control_plane.contracts import (
    DIAGNOSTICS_SCHEMA,
    DeploymentControlError,
    Diagnostic,
)
from scripts.operations.edge_security.runtime import (
    EdgeSecurityError,
)


def control_error(
    code: str,
    key: str,
    reason: str,
    remediation: str,
    *,
    human_locations: Sequence[str] = (),
) -> DeploymentControlError:
    """构造只携带单个稳定诊断的控制错误。

    参数:
        code（str）表示供自动化识别的稳定错误码。
        key（str）表示不泄漏值的错误归属键。
        reason（str）表示面向操作者的失败原因。
        remediation（str）表示不绕过控制器的修复建议。
        human_locations（Sequence[str]）表示只交给 Human Presenter 的真实定位位置。

    返回:
        DeploymentControlError: 可由公开入口统一序列化的控制错误。
    """

    return DeploymentControlError(
        Diagnostic(code, key, reason, remediation),
        human_locations=human_locations,
    )


def diagnostic_locations(
    *sources: BaseException | Path,
) -> tuple[str, ...]:
    """合并低层诊断已确认的定位信息与调用方直接相关的安全路径。"""

    locations: list[str] = []
    for source in sources:
        if isinstance(source, DeploymentControlError):
            locations.extend(source.human_locations)
        elif isinstance(source, EdgeSecurityError):
            locations.extend(source.diagnostic_paths)
        elif isinstance(source, Path):
            locations.append(source.as_posix())
    return tuple(dict.fromkeys(locations))


def diagnostics_document(error: DeploymentControlError) -> dict[str, object]:
    """把控制错误投影为统一脱敏诊断文档。

    参数:
        error（DeploymentControlError）表示包含一个或多个稳定诊断的失败。

    返回:
        dict[str, object]: ``lyraflockDeploymentDiagnostics/v1`` Schema 的失败文档。
    """

    return {
        "schema": DIAGNOSTICS_SCHEMA,
        "status": "failed",
        "issues": [item.as_dict() for item in error.diagnostics],
    }
