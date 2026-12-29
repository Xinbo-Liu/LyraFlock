"""材料策略、严格 JSON 与 HTTP 组合入口的关键失败关闭分支测试。"""

import os
from pathlib import Path

import pytest
from fastapi import FastAPI

import app.main as main_module
from agent_contracts.foundation.strict_json import StrictJsonError, loads_strict_json
from app.composition.paths import freeze_runtime_local_paths
from app.composition.plan import ApplicationRuntimePlan
from app.composition.runtime import RuntimeApplicationContainer
from app.composition.settings_plan import project_application_runtime_plan
from app.infrastructure.json_files import load_strict_json_file
from app.runtime_lifecycle import HardLifecycleDeadlineExceeded
from app.settings.config import Settings
from tests.negative_boundary_test_support import construct_untrusted
from tests.settings_test_support import build_test_settings


class _StartCloseResource:
    """记录 lifespan 是否在启动预算耗尽后跳过启动并执行关闭。"""

    def __init__(self) -> None:
        """初始化记录启动与关闭状态的生命周期资源替身。"""

        self.started = False
        self.closed = False

    async def astart(self) -> None:
        """记录资源启动；零预算场景不得调用本方法。"""

        self.started = True

    async def aclose(self) -> None:
        """记录失败启动后的回滚关闭。"""

        self.closed = True


class _SensitiveFailingCloseResource:
    """以包含底层细节的异常模拟运行资源关闭失败。"""

    async def aclose(self) -> None:
        """抛出不得越过 HTTP lifespan 边界的底层关闭异常。"""

        raise RuntimeError("sensitive-storage-close-detail")


def _settings() -> Settings:
    """构造不启用真实上游、只满足入口 Secret 约束的配置快照。

    返回:
        Settings: 适合验证无 I/O factory 参数边界的冻结配置。
    """

    return build_test_settings()


def _application_plan(settings: Settings, runtime_root: Path) -> ApplicationRuntimePlan:
    """经正式 Settings 投影入口构造无认证运行计划。"""

    frozen = freeze_runtime_local_paths(settings, application_root=runtime_root.resolve())
    return project_application_runtime_plan(frozen, runtime_root=runtime_root.resolve())


def test_strict_json_file_rejects_invalid_argument_types_and_limits(tmp_path: Path) -> None:
    """严格文件入口必须在访问文件系统前拒绝错误路径类型和无效字节上限。

    参数:
        tmp_path（Path）表示 pytest 提供的隔离临时目录，仅提供合法 Path 对照值。
    """

    with pytest.raises(StrictJsonError, match="路径类型非法"):
        load_strict_json_file("not-a-path", max_bytes=8)
    with pytest.raises(StrictJsonError, match="大小上限非法"):
        load_strict_json_file(tmp_path / "unused.json", max_bytes=True)
    with pytest.raises(StrictJsonError, match="大小上限非法"):
        load_strict_json_file(tmp_path / "unused.json", max_bytes=0)


def test_strict_json_text_rejects_non_text_and_invalid_syntax() -> None:
    """严格文本入口必须把错误类型与标准 JSON 语法错误统一为脱敏异常。"""

    with pytest.raises(StrictJsonError, match="输入必须是文本"):
        loads_strict_json(object())
    with pytest.raises(StrictJsonError, match="文本无法解析"):
        loads_strict_json("{")


def test_strict_json_file_rejects_non_file_and_unreadable_sources(tmp_path: Path) -> None:
    """目录和不存在的路径不得被当作受控 JSON 普通文件。

    参数:
        tmp_path（Path）表示用于覆盖普通文件类型校验和读取失败的隔离目录。
    """

    with pytest.raises(StrictJsonError, match="单链接普通文件"):
        load_strict_json_file(tmp_path, max_bytes=64)
    with pytest.raises(StrictJsonError, match="不存在或不可读"):
        load_strict_json_file(tmp_path / "missing.json", max_bytes=64)


def test_strict_json_file_reads_stable_content_at_the_exact_byte_limit(tmp_path: Path) -> None:
    """稳定普通文件在字节上限内完整读取并解析，超过上限仍报告大小拒绝。

    参数:
        tmp_path（Path）表示保存稳定 JSON 文件的隔离目录。
    """

    payload = b'{"ready":true}'
    source = tmp_path / "policy.json"
    source.write_bytes(payload)

    assert load_strict_json_file(source, max_bytes=len(payload)) == {"ready": True}
    with pytest.raises(StrictJsonError, match="超过大小上限"):
        load_strict_json_file(source, max_bytes=len(payload) - 1)


def test_strict_json_file_rejects_path_replacement_between_lstat_and_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """pathname 在打开前换档时，描述符身份必须阻断替换内容。

    参数:
        tmp_path（Path）表示保存原文件和替换文件的隔离目录。
        monkeypatch（pytest.MonkeyPatch）表示在生产 ``os.open`` 边界前确定性执行原子替换。
    """

    source = tmp_path / "policy.json"
    replacement = tmp_path / "replacement.json"
    source.write_text('{"source":"checked"}', encoding="utf-8")
    replacement.write_text('{"source":"swapped"}', encoding="utf-8")
    original_open = os.open
    replaced = False

    def replace_before_open(path: Path, flags: int) -> int:
        """在 lstat 已完成而 fd 尚未取得时替换 pathname。"""

        nonlocal replaced
        if not replaced:
            replacement.replace(source)
            replaced = True
        return original_open(path, flags)

    monkeypatch.setattr(os, "open", replace_before_open)

    with pytest.raises(StrictJsonError, match="读取期间发生变化"):
        load_strict_json_file(source, max_bytes=64)


def test_strict_json_file_rejects_descriptor_content_change_after_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """有界读取结束到 fd 复核之间内容变化时必须失败关闭。

    参数:
        tmp_path（Path）表示保存读取期被修改文件的隔离目录。
        monkeypatch（pytest.MonkeyPatch）表示在第二次 ``fstat`` 前确定性修改同一文件。
    """

    source = tmp_path / "policy.json"
    source.write_text('{"source":"before"}', encoding="utf-8")
    original_fstat = os.fstat
    fstat_calls = 0

    def mutate_before_post_read_fstat(descriptor: int) -> os.stat_result:
        """在读取后 fd 快照形成前改变同一文件的大小与内容。"""

        nonlocal fstat_calls
        fstat_calls += 1
        if fstat_calls == 2:
            source.write_text('{"source":"changed-after-read"}', encoding="utf-8")
        return original_fstat(descriptor)

    monkeypatch.setattr(os, "fstat", mutate_before_post_read_fstat)

    with pytest.raises(StrictJsonError, match="读取期间发生变化"):
        load_strict_json_file(source, max_bytes=64)


def test_runtime_rejects_untyped_dependencies_and_relative_root(tmp_path: Path) -> None:
    """无效配置不能进入正式运行时或被解读成默认权限。"""
    with pytest.raises(TypeError, match="必须接收 Settings 快照"):
        construct_untrusted(freeze_runtime_local_paths, object(), application_root=tmp_path)
    with pytest.raises(ValueError, match="绝对路径"):
        freeze_runtime_local_paths(_settings(), application_root=Path("relative-root"))
    with pytest.raises(TypeError, match="材料准入"):
        construct_untrusted(
            RuntimeApplicationContainer, plan=_application_plan(_settings(), tmp_path), material_registry=object(),
            startup_timeout_seconds=10, resource_close_timeout_seconds=2,
        )


def test_schema_is_cached_and_workbench_only() -> None:
    """只生成一个工作台契约，不混入维护应用和静态挂载。"""
    from scripts.contracts.sync_business_workbench_openapi import create_schema_application
    app = create_schema_application()
    first = app.openapi()
    assert app.openapi() is first
    assert first["paths"] and all(path.startswith("/business-workbench-api/v1/") for path in first["paths"])


@pytest.mark.anyio
async def test_http_lifespan_fails_before_start_when_total_budget_is_exhausted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """启动总预算在首个资源前耗尽时必须跳过启动、回滚关闭且不开放运行阶段。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示把生产启动预算缩短为确定性的零秒。
    """

    resource = _StartCloseResource()
    monkeypatch.setattr(main_module, "_HTTP_RUNTIME_STARTUP_TOTAL_TIMEOUT_SECONDS", 0.0)
    lifespan = main_module.build_runtime_lifespan((resource,))

    with pytest.raises(HardLifecycleDeadlineExceeded, match="HTTP_RUNTIME_STARTUP_TIMEOUT"):
        async with lifespan(FastAPI()):
            pytest.fail("启动预算耗尽时不得进入 HTTP 运行阶段")

    assert resource.started is False
    assert resource.closed is True


@pytest.mark.anyio
async def test_http_lifespan_preserves_primary_error_and_sanitizes_close_failure() -> None:
    """运行异常与关闭异常并发出现时必须同时报告，并移除底层关闭细节。"""

    lifespan = main_module.build_runtime_lifespan((_SensitiveFailingCloseResource(),))

    with pytest.raises(BaseExceptionGroup, match="运行与资源关闭同时失败") as captured:
        async with lifespan(FastAPI()):
            raise RuntimeError("primary-request-failure")

    failure_text = " ".join(str(error) for error in captured.value.exceptions)
    assert "primary-request-failure" in failure_text
    assert "HTTP_RUNTIME_RESOURCE_CLOSE_FAILED" in failure_text
    assert "sensitive-storage-close-detail" not in failure_text
    close_failure = next(
        error for error in captured.value.exceptions if str(error) == "HTTP_RUNTIME_RESOURCE_CLOSE_FAILED"
    )
    assert isinstance(close_failure.__cause__, RuntimeError)
    assert str(close_failure.__cause__) == "sensitive-storage-close-detail"
