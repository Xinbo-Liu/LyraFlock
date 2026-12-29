"""真实 PostgreSQL 验证完整策略追加、并发比较和历史恢复。"""

import asyncio
from dataclasses import replace

import pytest

from agent_contracts.runtime.model_configuration import ReasoningMode
from app.application.model_configuration.service import ModelConfigurationConflict, ModelConfigurationService
from app.composition.model_profiles import RuntimeModelCompiler
from app.infrastructure.model_configuration import PostgresModelConfigurationStore, resolve_admission
from app.infrastructure.postgres import PostgresDatabase
from app.schemas.model_configuration import ModelProfileSelection
from model_gateway.providers.vllm import compile_vllm_model_provider_profile
from model_gateway.settings import build_model_provider_settings


@pytest.mark.anyio
async def test_revision_compare_and_restore_preserve_accepted_binding(postgres_core_database: PostgresDatabase) -> None:
    """两个写入只有一个成功；恢复追加记录，已受理参数不跟随当前值变化。"""
    database = postgres_core_database
    await database.astart()
    try:
        profile = compile_vllm_model_provider_profile(build_model_provider_settings(
            provider_ref="vllm_chat_http_v1", timeout_seconds=300, temperature=1,
            provider_options={"endpoint_url": "http://127.0.0.1:18134/v1/chat/completions",
                              "model_id": "test", "allowed_hosts": "127.0.0.1:18134",
                              "allowed_ip_cidrs": "127.0.0.1/32",
                              "tools": "true", "structured_output": "true",
                              "template_profile": "qwen", "context_length": "65536"}))
        store = PostgresModelConfigurationStore(database)
        qwen = RuntimeModelCompiler(profile)
        other = RuntimeModelCompiler(replace(profile, model_id="second"))
        ref, second = qwen.description.model_ref, other.description.model_ref
        service = ModelConfigurationService(store, {ref: qwen, second: other})
        unprepared = await service.directory()
        assert unprepared.active_model_ref is None and len(unprepared.models) == 2
        assert not (await service.catalog()).available
        await service.prepare()
        initial = await service.current(ref)
        accepted = await service.resolve()
        assert initial.revision == 1 and initial.modified_by == "installation"
        assert accepted.generation is not None and accepted.generation.mode is ReasoningMode.MEDIUM
        changed = initial.configuration.model_copy(update={
            "default_mode": ReasoningMode.LOW,
            "profiles": tuple(item.model_copy(update={"generation": replace(item.generation, temperature=0.9)})
                              for item in initial.configuration.profiles),
        })
        outcomes = await asyncio.gather(
            service.update(ref, changed, expected_revision=1, modified_by="first-admin"),
            service.update(ref, changed, expected_revision=1, modified_by="second-admin"),
            return_exceptions=True,
        )
        assert sum(isinstance(item, ModelConfigurationConflict) for item in outcomes) == 1
        current = await service.current(ref)
        assert current.revision == 2 and current.configuration == changed
        changed_binding = await service.resolve()
        assert changed_binding.generation is not None and changed_binding.generation.temperature == 0.9
        restored = await service.restore(ref, 1, expected_revision=2, modified_by="restore-admin")
        assert restored.revision == 3 and restored.configuration == initial.configuration
        assert await store.get(ref, 2) == current
        assert [item.revision for item in await service.history(ref)] == [3, 2, 1]
        assert [item.revision for item in await service.history(ref, before=2)] == [1]
        assert accepted.revision == 1 and accepted.generation.temperature == 1.0
        async with database.transaction() as tx:
            frozen = await resolve_admission(tx, service)
            from runtime_control.model_switch import admission_lock_key
            async with database.transaction() as observer:
                for model_ref, expected in ((ref, False), (second, True)):
                    gate = await observer.fetch_one("SELECT pg_try_advisory_xact_lock(%s) AS acquired",
                        (admission_lock_key("chat:" + model_ref),))
                    assert gate is not None and gate["acquired"] is expected
            switching = asyncio.create_task(service.activate(second, ref))
            # 等到 PostgreSQL 确认激活事务正在等待本次受理提交。
            async with asyncio.timeout(5):
                while True:
                    blocked = await tx.fetch_one(
                        "SELECT EXISTS (SELECT FROM pg_stat_activity "
                        "WHERE pg_backend_pid() = ANY(pg_blocking_pids(pid))) AS switching_waits"
                    )
                    if blocked and blocked["switching_waits"]:
                        break
                    await asyncio.sleep(0.01)
        assert (await switching).active_model_ref == second
        assert (await service.activate(second, ref)).active_model_ref == second
        assert frozen.model_ref == ref and (await service.resolve()).model_ref == second
        await service.update(ref, changed, expected_revision=3, modified_by="inactive-editor")
        assert (await service.current(second)).revision == 1
        with pytest.raises(ModelConfigurationConflict):
            await service.resolve(ModelProfileSelection(model_ref=ref, revision=1, mode=ReasoningMode.LOW))
        await service.prepare()
        assert (await service.directory()).active_model_ref == second
        await service.activate(ref, second)
        assert (await service.resolve()).revision == 4
        assert (await service.history(second))[0].revision == 1
    finally:
        await database.aclose()
