"""已绑定实例内的只读网络投影；不启动应用、连接上游或写入运行目录。"""

from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import stat
import time
from pathlib import Path
from typing import Any

from agent_contracts.foundation.strict_json import dumps_canonical_json, loads_strict_json
from agent_contracts.plugins.management import PluginControlError, plugin_status_by_id
from agent_contracts.runtime.network import (
    NETWORK_PROJECTION_SCHEMA,
    NETWORK_QUERY_BUDGET_SECONDS,
    unavailable_runtime_components,
)
from app.composition.network import NetworkConfigurationProjection
from app.settings.config import load_runtime_settings_snapshot
from host_filesystem.file_identity import read_exact_regular_file_v1, same_file_snapshot_v1


def public_certificate_summary(raw: bytes) -> dict[str, object]:
    """只解析公开 PEM 的身份与有效期；不验证私钥、信任链或远端握手。"""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes

    if not raw or len(raw) > 64 * 1024:
        raise ValueError("network_certificate_size_invalid")
    certificates = x509.load_pem_x509_certificates(raw)
    summaries = []
    for certificate in certificates:
        try:
            alternatives = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
            sans = [str(name.value) for name in alternatives]
        except x509.ExtensionNotFound:
            sans = []
        summaries.append({"issuer": certificate.issuer.rfc4514_string(), "san": sans,
            "sha256": certificate.fingerprint(hashes.SHA256()).hex(),
            "not_before": certificate.not_valid_before_utc.isoformat(),
            "not_after": certificate.not_valid_after_utc.isoformat()})
    if not summaries:
        raise ValueError("network_certificate_empty")
    return {"state": "parsed", "certificates": summaries, "verification": "file_only"}


def _certificate_file(path: str) -> dict[str, object]:
    """稳定读取有界普通文件中的公开证书；缺失或不可读不阻断其他网络信息。"""
    try:
        certificate = Path(path)
        metadata = certificate.lstat()
        raw = read_exact_regular_file_v1(certificate, owner_uid=metadata.st_uid, owner_gid=metadata.st_gid,
            mode=stat.S_IMODE(metadata.st_mode), maximum_bytes=64 * 1024)
        return public_certificate_summary(raw)
    except (OSError, ValueError):
        return {"state": "unknown", "reason": "certificate_unavailable_or_invalid"}


async def _plugin_status(projection: NetworkConfigurationProjection, seconds: float) -> dict[str, Any]:
    """在剩余预算内通过 Linux 私有控制通道读取插件状态。"""
    from scripts.operations.runtime.plugin_management import bound_plugin_client, query_plugin_client

    client = bound_plugin_client(projection.root, settings=projection.settings)
    async with asyncio.timeout(seconds):
        return await query_plugin_client(client, "status")


def project_network(root: Path, *, budget_seconds: float = NETWORK_QUERY_BUDGET_SECONDS,
                    public_certificates: dict[str, str] | None = None,
                    deadline_monotonic: float | None = None) -> dict[str, Any]:
    """在同一配置快照上汇总事实；组件失败保留部分结果和稳定原因。"""
    deadline = time.monotonic() + budget_seconds
    if deadline_monotonic is not None:
        deadline = min(deadline, deadline_monotonic)
    components: list[dict[str, Any]] = []
    document: dict[str, Any] = {"schema": NETWORK_PROJECTION_SCHEMA, "components": components,
                               "locations": {}, "issues": []}
    try:
        projection = NetworkConfigurationProjection(load_runtime_settings_snapshot(application_root=root), root)
    except (OSError, ValueError):
        document["issues"].append("runtime_configuration_invalid_or_unavailable")
        components.extend(unavailable_runtime_components("runtime_configuration_invalid_or_unavailable"))
        return document
    document["locations"] = projection.locations
    document["identity"] = {"app_version": projection.settings.app_version,
                            "build_commit": projection.settings.build_commit}
    for name, refs, action in (("application", ("application",), projection.application),
                              ("models", ("model",), projection.models),
                              ("databases", ("postgres",), projection.databases),
                              ("plugins", ("plugins",), projection.plugins)):
        reason = None
        if time.monotonic() >= deadline:
            reason = name + "_budget_exhausted"
        else:
            try:
                components.extend(action())
            except (OSError, ValueError):
                reason = name + "_configuration_unavailable"
        if reason is not None:
            document["issues"].append(reason)
            components.extend(unavailable_runtime_components(reason, existing=components, references=refs))
    certificates: dict[str, dict[str, object]] = {}

    def certificate(path: str) -> dict[str, object]:
        """同一公开材料只读一次；用尽预算保留位置并明确未采集。"""
        if path not in certificates:
            certificates[path] = (_certificate_file(path) if time.monotonic() < deadline else
                                  {"state": "unknown", "reason": "collection_budget_exhausted"})
        return certificates[path]

    for item in components:
        ca = item["values"].get("ca_file")
        if isinstance(ca, dict) and ca.get("location_ref") in projection.locations:
            item["values"]["ca_certificate"] = certificate(projection.locations[ca["location_ref"]])
    for name, pem in (public_certificates or {}).items():
        try:
            if time.monotonic() >= deadline:
                raise TimeoutError
            summary = public_certificate_summary(pem.encode("ascii"))
        except TimeoutError:
            summary = {"state": "unknown", "reason": "collection_budget_exhausted"}
        except (ValueError, UnicodeError):
            summary = {"state": "unknown", "reason": "certificate_invalid"}
        document.setdefault("public_certificates", {})[name] = summary
    plugins = [item for item in components if item["ref"].startswith("plugin.")]
    remaining = deadline - time.monotonic()
    if plugins and remaining > 0:
        try:
            status = asyncio.run(_plugin_status(projection, remaining))
            if status.get("exit_code") != 0:
                raise PluginControlError("plugin_runtime_unavailable")
            states = plugin_status_by_id(status.get("result"))
            for item in plugins:
                runtime = states.get(item["values"]["plugin_id"])
                if runtime is None:
                    item["verification"] = "not_registered_in_runtime"
                    continue
                revision = runtime["desired_revision"]
                item["evidence"] = {key: runtime.get(key) for key in
                                    ("state", "desired_revision", "active_revision", "management_pending")}
                item["verification"] = ("runtime_revision_matches" if runtime["state"] == "ready"
                    and runtime["active_revision"] == revision and not runtime["management_pending"]
                    else "runtime_revision_differs_or_inactive")
        except (OSError, ValueError, TimeoutError, PluginControlError):
            document["issues"].append("plugin_runtime_unavailable")
            for item in plugins:
                item["verification"] = "runtime_unavailable"
    elif plugins:
        document["issues"].append("plugin_runtime_budget_exhausted")
        for item in plugins:
            item["verification"] = "not_collected"
    if plugins and projection.plugin_file_snapshot is not None:
        try:
            stable = same_file_snapshot_v1(projection.plugin_file_snapshot,
                Path(projection.settings.plugin_configuration_file).stat(follow_symlinks=False))
        except OSError:
            stable = False
        if not stable:
            for item in plugins:
                item["verification"] = "configuration_changed_during_query"
            document["issues"].append("plugin_configuration_changed_during_query")
    return document


def main() -> int:
    """内部入口只接收运行根、剩余预算及公开 PEM；原始配置和凭据不经参数传递。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime-root", type=Path, required=True)
    parser.add_argument("--budget-seconds", type=float, default=NETWORK_QUERY_BUDGET_SECONDS)
    parser.add_argument("--deadline-monotonic", type=float)
    parser.add_argument("--public-certificates", default="")
    args = parser.parse_args()
    if not 0 < args.budget_seconds <= NETWORK_QUERY_BUDGET_SECONDS:
        parser.error(f"采集预算必须大于 0 且不超过 {NETWORK_QUERY_BUDGET_SECONDS:g} 秒")
    certificates: dict[str, str] = {}
    if args.public_certificates:
        if len(args.public_certificates) > 128 * 1024:
            parser.error("公开证书输入过大")
        try:
            decoded = loads_strict_json(base64.b64decode(args.public_certificates, validate=True).decode("utf-8"))
        except (ValueError, UnicodeError, binascii.Error):
            parser.error("公开证书输入非法")
        if not isinstance(decoded, dict) or any(not isinstance(v, str) for v in decoded.values()):
            parser.error("公开证书输入非法")
        certificates = decoded
    print(dumps_canonical_json(project_network(args.runtime_root.resolve(), budget_seconds=args.budget_seconds,
        public_certificates=certificates, deadline_monotonic=args.deadline_monotonic)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
