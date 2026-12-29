"""在工作台自身的网络与职责凭据下核验模型协议和受影响的已受理任务。"""

import asyncio
import os
import sys
from contextlib import aclosing
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from agent_contracts.deployment.instance_spec import ConfigurationObject, decode_configuration_object
from agent_contracts.deployment.runtime_layout import KNOWLEDGE_CANDIDATE_LOCK_PATH
from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.observability.diagnostics import UpstreamDiagnosticContext
from agent_contracts.runtime.credentials import SensitiveCredential
from agent_contracts.runtime.model_configuration import TEXT_CHECK_MAX_SECONDS, TextCheckResult
from app.composition.workbench.oci_configuration import OciWorkbenchConfiguration
from app.infrastructure.model_deployment import read_upstream_credential
from app.infrastructure.model_registration import profile_for_probe
from app.infrastructure.plugins.configuration import PluginDeploymentStore
from business_workbench.ocr.store import pending_model_work
from internal_plugins.ocr.engine import EngineIdentity
from internal_plugins.ocr.provider import deployment_configuration
from knowledge_base.adapters.embedding_client import create_embedding_client_v1
from knowledge_base.adapters.embedding_instance import effective_candidate_v1, installed_embedding_profile_v1
from knowledge_base.adapters.embedding_profile import EmbeddingProfileV1
from knowledge_base.domain.build.vector_build import DenseVectorV1
from knowledge_base.ports.embedding import (
    EmbeddingRequestTimedOut,
    EmbeddingServiceUnavailable,
    EmbeddingUpstreamUnavailable,
)
from lyraflock_server.runtime_storage import WorkbenchDomain, require_database_binding, runtime_database
from model_gateway.providers.catalog import DEFAULT_MODEL_PROVIDER_REGISTRY
from model_gateway.providers.http_catalog import service_request_policy
from model_gateway.providers.text_check import check_text
from model_gateway.providers.vllm import measure_vllm_context
from runtime_control.model_switch import admission_lock_key
from safe_upstream import (
    SafeUpstreamError,
    SafeUpstreamJsonClient,
    SensitiveRequestHeaders,
    UpstreamJsonLimits,
)


async def pending(scopes: list[str], *, changing_endpoint: bool) -> int:
    """与受理共用事务锁统计在途工作。切换端点时额外等待依赖原绑定的待补答任务。"""
    config = OciWorkbenchConfiguration.load()
    count = 0
    domains: tuple[tuple[str, WorkbenchDomain], ...] = (("chat", "app_core"), ("ocr", "wb_ocr"))
    for purpose, domain in domains:
        refs = [s.split(":", 1)[1] for s in scopes if s.startswith(purpose + ":")]
        if not refs:
            continue
        async with runtime_database(config, domain) as db:
            require_database_binding(db, config, domain, read_only=False)
            async with db.transaction(read_only=True) as tx:
                for ref in refs:
                    ok = await tx.fetch_one("SELECT pg_try_advisory_xact_lock(%s) AS acquired",
                                            (admission_lock_key(purpose + ":" + ref),))
                    if ok is None or ok["acquired"] is not True:
                        return 1
                if purpose == "chat":
                    row = await tx.fetch_one(
                        "SELECT count(*) AS n FROM agent_tasks "
                        "WHERE (state IN ('queued','running') OR (%s AND state='waiting_input')) "
                        "AND payload_json::jsonb #>> '{model_binding,model_ref}' = ANY(%s)",
                        (changing_endpoint, refs),
                    )
                    if row is None or type(row["n"]) is not int:
                        raise ValueError("model_pending_count_unavailable")
                    count += row["n"]
                else:
                    count += await pending_model_work(tx, refs, changing_endpoint=changing_endpoint)
    return count


async def probe(use: ConfigurationObject) -> ConfigurationObject:
    """按绑定验证聊天流的模型和终态、OCR 服务身份或知识向量维数。探针使用合成输入。"""
    trace = str(uuid4())
    diagnostics = UpstreamDiagnosticContext(trace, trace)
    limits = UpstreamJsonLimits(total_deadline_seconds=15)
    result = "failed"
    async with SafeUpstreamJsonClient() as client:
        if use["purpose"] == "knowledge_embedding":
            endpoints = OciWorkbenchConfiguration.load().knowledge_service_endpoints
            if endpoints is None:
                raise ValueError("knowledge_not_configured")
            lock = decode_configuration_object(Path(KNOWLEDGE_CANDIDATE_LOCK_PATH).read_text(encoding="utf-8"))
            active_embedding = installed_embedding_profile_v1()
            if (active_embedding != EmbeddingProfileV1.from_candidate(effective_candidate_v1(lock))
                    or use["model_id"] != active_embedding.model_component):
                raise ValueError("embedding_configuration_mismatch")
            async with aclosing(create_embedding_client_v1(endpoints=endpoints)) as embeddings:
                try:
                    response = await embeddings.embed_single(
                        active_embedding.render("configuration check", query=True), timeout_seconds=12,
                    )
                    DenseVectorV1(values=response.vector, dimension=active_embedding.dimension)
                except (EmbeddingServiceUnavailable, EmbeddingRequestTimedOut):
                    raise
                except (EmbeddingUpstreamUnavailable, KnowledgeContractError):
                    result = "failed"
                else:
                    result = "verified"
        elif use["purpose"] == "chat":
            profile = profile_for_probe(os.environ, use["policy_ref"])
            checked = await check_text(profile, client, timeout=min(profile.timeout_seconds, TEXT_CHECK_MAX_SECONDS))
            result = "verified" if checked is TextCheckResult.VERIFIED else "failed"
        elif use["purpose"] == "ocr":
            store = PluginDeploymentStore(Path(os.environ["LYRAFLOCK_AI_PLUGIN_CONFIGURATION_FILE"]))
            record = store.get("ocr")
            cfg = deployment_configuration(record.runtime_configuration(enabled=False))
            model, = [m for m in cfg.models if m.model_ref == use["policy_ref"]]
            headers = None
            refs = decode_configuration_object(record.credential_refs_json)
            assigned = refs.get(model.credential_key) if model.credential_key is not None else None
            if assigned and store.credential_path(assigned).exists():
                headers = SensitiveRequestHeaders({"Authorization": "Bearer " + store.resolve_credential(assigned)})
            try:
                if not model.uses_vision_transport:
                    reply = await client.post_json_object(model.url("info"), {}, policy=model.policy(), limits=limits,
                        diagnostic_context=diagnostics, sensitive_headers=headers)
                    identity = EngineIdentity.model_validate(dict(reply.data))
                    matches = (identity.model_revision, identity.runtime_revision, identity.preprocessing_revision) == (
                        model.model_revision, model.runtime_revision, model.preprocessing_revision)
                    result = "verified" if matches else "failed"
                else:
                    reply = await client.post_json_object(model.url("tokenize"),
                        {"model":model.model_id, "messages":[{"role":"user","content":"OK"}]},
                        policy=model.policy(), limits=limits, diagnostic_context=diagnostics, sensitive_headers=headers)
                    result = (
                        "verified" if type(reply.data.get("count")) is int and reply.data["count"] > 0 else "failed"
                    )
            except SafeUpstreamError as error:
                if error.http_status == 401 and headers is None and not await ocr_enabled(model.model_ref):
                    result = "unauthorized"
                else:
                    raise
    return {"checked_at": datetime.now(UTC).isoformat(), "result": result}


async def ocr_enabled(ref: str) -> bool:
    config = OciWorkbenchConfiguration.load()
    async with runtime_database(config, "app_core") as db:
        require_database_binding(db, config, "app_core", read_only=False)
        async with db.transaction(read_only=True) as tx:
            row = await tx.fetch_one("SELECT configuration_json FROM plugin_configuration_revisions "
                "WHERE plugin_id='ocr' ORDER BY revision DESC LIMIT 1")
            if not row:
                return True
            policy = decode_configuration_object(row["configuration_json"])
            return policy["enabled"] is True and any(m["model_ref"] == ref and m["enabled"] for m in policy["models"])


async def discover_models(command: ConfigurationObject, credential: SensitiveCredential | None) -> ConfigurationObject:
    """按部署的提供方读取模型名，协议解码、资源上限和人工输入互相独立。"""
    catalog = DEFAULT_MODEL_PROVIDER_REGISTRY.require_registration(command["adapter"]).http_catalog
    if catalog is None:
        raise ValueError("model_catalog_unsupported")
    endpoint, hosts, networks = catalog.connection(command["options"])
    url = endpoint.removesuffix(catalog.chat_path) + catalog.catalog_path
    policy = service_request_policy(hosts, networks, url)
    trace = str(uuid4())
    headers = SensitiveRequestHeaders({"Authorization": "Bearer " + credential.reveal()}) if credential else None
    async with SafeUpstreamJsonClient() as client:
        reply = await client.get_json_object(url, policy=policy, limits=UpstreamJsonLimits(total_deadline_seconds=6),
            diagnostic_context=UpstreamDiagnosticContext(trace, trace), sensitive_headers=headers)
    return catalog.listed_models(reply.data)


async def main(command: ConfigurationObject) -> object:
    if command["action"] == "discover":
        credential = read_upstream_credential(command["credential_file"], field_name="registration.credential")
        try:
            return await discover_models(command, credential)
        except (SafeUpstreamError, ValueError):
            return {"status": "unavailable"}
    if command["action"] == "measure":
        credential = read_upstream_credential(command["credential_file"], field_name="registration.credential")
        trace = str(uuid4())
        try:
            window = await measure_vllm_context(command["options"], command["model_id"], credential,
                                                UpstreamDiagnosticContext(trace, trace))
        except SafeUpstreamError as exc:
            return {"http_status": exc.http_status}
        return {"context_length": window}
    if command["action"] == "prepare":
        from lyraflock_server.runtime_settings import manage_bound_models
        result = await manage_bound_models(OciWorkbenchConfiguration.load(), "prepare")
        return {"exit_code": result["exit_code"]}
    if command["action"] == "evaluations":
        from knowledge_base.adapters.postgres.evaluation_runs import pending_evaluation_count_v1
        config = OciWorkbenchConfiguration.load()
        refs = [s.split(":", 1)[1] for s in command["scopes"] if s.startswith("chat:")]
        endpoints = config.knowledge_service_endpoints
        if endpoints is None:
            raise ValueError("knowledge_not_configured")
        return {"pending": await pending_evaluation_count_v1(endpoints, refs)}
    if command["action"] == "pending":
        return {"pending": await pending(command["scopes"], changing_endpoint=command["changing_endpoint"])}
    if command["action"] != "probe":
        raise ValueError("model_verification_action_invalid")
    return {u["binding_ref"]: await probe(u) for u in command["uses"]}


if __name__ == "__main__":
    try:
        print(dumps_canonical_json(asyncio.run(main(decode_configuration_object(sys.stdin.buffer.read(65537).decode())))))
    except Exception as error:
        print("model_verification_failed " + type(error).__name__, file=sys.stderr)
        raise SystemExit(1) from None
