"""验证 CLI 结果合同、Human Presenter 与标准通道边界。"""

from __future__ import annotations

import argparse
import dataclasses
import io
import json
import subprocess
import sys
from collections.abc import Iterator, Mapping
from typing import cast

import pytest

import deploy.control_plane.diagnostics as control_diagnostics
import deploy.control_plane.local_io as cli_dependency_local_io
from agent_contracts.deployment.container import DeploymentServiceRole
from agent_contracts.deployment.storage.backup import (
    POSTGRES_BACKUP_PREVIEW_SCHEMA,
    POSTGRES_BACKUP_PRUNE_RESULT_SCHEMA,
    POSTGRES_BACKUP_VERIFICATION_SCHEMA,
)
from agent_contracts.deployment.storage.generation import StoragePhase
from agent_contracts.observability.http import HTTP_LOG_LEVEL_VALUES
from agent_contracts.plugins.management import (
    PLUGIN_MANAGEMENT_SCHEMA,
    PLUGIN_TRANSITION_ACTIONS,
    PluginControlRequestAction,
    plugin_management_result,
)
from deploy import cli_commands, log_streams
from deploy import cli_presentation as presentation
from deploy import deploy as deployment_cli
from deploy.cli_contract import (
    RELEASE_SUMMARY_SCHEMA,
    CliDocumentResult,
    CliExecutionContext,
    CliExitPolicy,
    CliOutputKind,
    CliStreamResult,
    HelpExample,
    HelpExampleKind,
    InteractionContract,
    OutputContract,
    operator_text_with_command_name,
)
from deploy.control_plane.contracts import (
    DIAGNOSTICS_SCHEMA,
    DOCTOR_SCHEMA,
    HISTORY_SCHEMA,
    LOG_EVENT_SCHEMA,
    PLAN_SCHEMA,
    QUICK_STATUS_SCHEMA,
    ROTATION_STATUS_SCHEMA,
    STATUS_SCHEMA,
    STORAGE_SCHEMA_STATUS_SCHEMA,
    SUPPORT_BUNDLE_SCHEMA,
    CommandProgress,
    DeploymentControlError,
    DeploymentRunStatus,
    Diagnostic,
)
from deploy.control_plane.diagnostics import diagnostics_document
from deploy.evidence_contracts import EVIDENCE_QUERY_SCHEMA
from tests.unit.deployment.support import promotion_plan_document

_DOCKER_TIMESTAMP = "2026-07-31T00:00:00.000000000Z"
_LOG_RELEASE_ID = "release-b"


def test_explicit_structured_stdout_preserves_complete_document_from_operator_entry() -> None:
    """明确选择结构化输出时，人工入口交付完整文档并保留原退出政策。"""

    spec = next(item for item in cli_commands.COMMAND_SPECS if item.name == "doctor")
    document = {"schema": DOCTOR_SCHEMA, "exit_code": 1, "diagnostics": [{"code": "MISSING_INPUT"}]}
    output = io.StringIO()
    status = deployment_cli._write_document_result(
        CliDocumentResult(DOCTOR_SCHEMA, document, structured_stdout=True),
        spec=spec, operator_mode=True, stream=output,
    )
    assert status == 1
    assert json.loads(output.getvalue()) == document


def test_human_remediation_uses_instance_command_but_preserves_real_paths() -> None:
    """同一行的命令引用指向当前实例，路径、文件名和普通文本保持原样。"""

    replacements = (
        (
            "运行 lyfk status 和 lyfk doctor",
            "运行 lyfk-beta status 和 lyfk-beta doctor",
        ),
        ("lyfk plugins status recognition", "lyfk-beta plugins status recognition"),
        ("lyfk future-command --help", "lyfk-beta future-command --help"),
        ("lyfk --help", "lyfk-beta --help"),
        ("lyfk status.", "lyfk-beta status."),
    )
    preserved = (
        "/usr/local/bin/lyfk status",
        "./lyfk status",
        r"C:\tools\lyfk status",
        "lyfk status.json",
        "lyfk status/summary",
        "lyfk-beta status",
        "mylyfk status；lyfk 是管理入口",
    )
    for source, expected in (*replacements, *((text, text) for text in preserved)):
        diagnostic = diagnostics_document(DeploymentControlError(Diagnostic(
            "TEST", "test", "需要定位", source,
        )))
        rendered = presentation.render_human_document(
            CliDocumentResult(DIAGNOSTICS_SCHEMA, diagnostic), command_name="lyfk-beta",
        )
        assert expected in rendered
    assert operator_text_with_command_name("lyfk\nstatus", "lyfk-beta") == "lyfk\nstatus"


def test_plugin_configuration_and_runtime_status_display_only_known_fields() -> None:
    """配置列表与运行状态各展示自身已知字段，不把未查询字段显示成未知故障。"""

    def present(action: str, row: dict[str, object]) -> str:
        return presentation.render_human_document(CliDocumentResult(PLUGIN_MANAGEMENT_SCHEMA, {
            "schema": PLUGIN_MANAGEMENT_SCHEMA, "action": action, "result": [row],
        }))

    listed = present("list", {"plugin_id": "recognition", "enabled": True})
    status = present("status", {"plugin_id": "recognition", "state": "ready"})
    assert "期望启用=是" in listed and "状态=" not in listed
    assert "状态=ready" in status and "期望启用=" not in status
    changed = present("status", {"plugin_id": "sample", "state": "ready", "refresh_required": True,
                                 "catalog_notifications": "lost"})
    assert "需要刷新=是" in changed and "目录通知=lost" in changed
    for action in ("configuration", "configure"):
        configured = presentation.render_human_document(CliDocumentResult(PLUGIN_MANAGEMENT_SCHEMA, {
            "schema": PLUGIN_MANAGEMENT_SCHEMA, "action": action, "result": {
                "plugin_id": "research", "revision": 8,
                "configuration": {"kind": "mcp", "connection": {"endpoint": "https://private.invalid"}},
            },
        }))
        assert "配置修订：8" in configured and "https://private.invalid" not in configured
        assert "状态：" not in configured and "结果未知" not in configured
    application_results: tuple[tuple[PluginControlRequestAction, str, str | None], ...] = (
        ("configure", "submitted", "应用受理：已提交；实际生效请查看插件状态。"),
        ("disable", "unavailable", "配置已保存，资源暂未受理；请核对插件状态后重新应用，无需重复保存。"),
        ("configuration", "not_requested", "应用受理：本次未请求；此回执不判断生效状态。"),
        ("configure", "synthetic-private-payload", None),
    )
    for result_action, application_status, message in application_results:
        document = plugin_management_result(result_action, {
            "plugin_id": "ocr", "revision": 8, "application_status": application_status,
            "configuration": {"endpoint": "https://private.invalid"},
        })
        configured = presentation.render_human_document(CliDocumentResult(PLUGIN_MANAGEMENT_SCHEMA, document))
        assert document["exit_code"] == 0 and "配置修订：8" in configured
        assert "https://private.invalid" not in configured and "synthetic-private-payload" not in configured
        if message is None:
            assert "应用受理：" not in configured
        else:
            assert message in configured
    preview_document: dict[str, object] = {
        "schema": PLUGIN_MANAGEMENT_SCHEMA, "action": "register", "preview": True,
        "operation_id": "registration_1", "result": {
            "operation_id": "registration_1", "plugin_id": "research", "phase": "staged",
            "source_deployment_sha256": "1" * 64,
            "target_policy": {"kind": "mcp", "enabled": False},
        },
    }
    query_context = {"operation_query_argv": ["lyfk-beta", "plugins", "resume", "--preview"]}
    for action in PLUGIN_TRANSITION_ACTIONS:
        preview = presentation.render_human_document(CliDocumentResult(
            PLUGIN_MANAGEMENT_SCHEMA, {**preview_document, "action": action}, human_context=query_context))
        assert "登记前部署摘要：" in preview and "1" * 64 in preview
        assert "后续查询：" not in preview
    for action, is_preview in (("register", False), ("resume", True)):
        recorded = presentation.render_human_document(CliDocumentResult(
            PLUGIN_MANAGEMENT_SCHEMA, {**preview_document, "action": action, "preview": is_preview},
            human_context=query_context))
        assert "lyfk-beta plugins resume --preview -- registration_1" in recorded


def test_human_status_families_cover_run_and_storage_states() -> None:
    """部署运行记录与存储阶段各自覆盖全部状态，避免同值误义。"""

    assert set(presentation._DEPLOYMENT_RUN_STATUS_LABELS) == {status.value for status in DeploymentRunStatus}
    assert set(presentation._STORAGE_PHASE_LABELS) == {phase.value for phase in StoragePhase}
    assert presentation._labelled_status("failed", presentation._DEPLOYMENT_RUN_STATUS_LABELS) == "候选失败（failed）"


def test_human_preview_and_storage_states_use_family_specific_labels() -> None:
    """确认前预览与存储状态不得把内部枚举裸露给操作者。"""

    preview = presentation.render_human_document(
        CliDocumentResult(
            RELEASE_SUMMARY_SCHEMA,
            {
                "schema": RELEASE_SUMMARY_SCHEMA,
                "candidate": {"status": "previously_passed"},
                "promotion_readiness": {"status": "recovery_required"},
            },
        )
    )
    status = presentation.render_human_document(
        CliDocumentResult(
            STATUS_SCHEMA,
            {
                "schema": STATUS_SCHEMA,
                "storage": {"phase": StoragePhase.PUBLISHING.value},
                "registration": {},
                "issues": [],
                "operational_warning_codes": [],
            },
        )
    )

    assert "候选状态：既有候选已通过（previously_passed）" in preview
    assert "发布资格：需要恢复未闭合发布（recovery_required）" in preview
    assert "存储阶段：正在核验并发布新代次（publishing）" in status


def test_support_bundle_human_context_displays_created_absolute_path() -> None:
    """支持包成功回执应显示 handler 已验证的真实落点且不改机器文档。"""

    document = {
        "schema": SUPPORT_BUNDLE_SCHEMA,
        "created": True,
        "collection_status": "complete",
        "mode": "0600",
    }
    rendered = presentation.render_human_document(
        CliDocumentResult(
            SUPPORT_BUNDLE_SCHEMA,
            document,
            {"output_path": "/var/lib/lyraflock/support/support-current.tar.gz"},
        )
    )

    assert "支持包路径：/var/lib/lyraflock/support/support-current.tar.gz" in rendered
    assert "output_path" not in document


def test_quick_status_only_renders_registered_fields() -> None:
    """快速 Presenter 与完整状态遵循同一显式字段边界，未知组件和嵌套值不穿透。"""

    secret = "synthetic-private-payload"
    document = {
        "schema": QUICK_STATUS_SCHEMA,
        "collection_status": "partial",
        "checks": {
            "registration": {"compliant": True, secret: secret},
            "services": {"backend": {"running": None, "code": "QUERY_UNAVAILABLE", secret: secret}, secret: secret},
            "systemd": {"compliant": True, "units": {secret: secret}},
            "storage": {"phase": "active", "active": True, "schemas": {secret: secret}},
            secret: {secret: secret},
        },
    }
    rendered = presentation.render_human_document(CliDocumentResult(QUICK_STATUS_SCHEMA, document))
    assert secret not in rendered
    assert "QUERY_UNAVAILABLE" in rendered
    assert "partial" in rendered
    assert "单元符合预期" in rendered


def test_operator_release_plan_projection_and_fixed_mode() -> None:
    """发布计划按当前合同展示观察期，固定候选模式且拒绝模式覆盖。"""

    args = ("--operator", "release", "plan", "--profile", "profile.env", "--source-root", "source")
    assert cli_commands.parse_cli_arguments(args).mode == "candidate"
    with pytest.raises(SystemExit):
        cli_commands.parse_cli_arguments((*args, "--mode", "candidate"))
    rendered = presentation.render_human_document(CliDocumentResult(PLAN_SCHEMA, promotion_plan_document()))
    assert "运行观察秒数：900" in rendered


def test_human_presenter_cleans_controls_and_bounds_public_text() -> None:
    """Presenter 不回退到 pretty JSON，并清洗控制字符与超长公开文本。"""

    rendered = presentation.render_human_document(
        CliDocumentResult(
            DIAGNOSTICS_SCHEMA,
            {
                "schema": DIAGNOSTICS_SCHEMA,
                "issues": [
                    {
                        "code": "SAFE_CODE",
                        "key": "status",
                        "reason": "prefix\x1b[31m" + "甲" * 900,
                    }
                ],
            },
        )
    )

    assert rendered.startswith("错误\n- [SAFE_CODE]")
    assert "处理：" not in rendered
    assert "\x1b" not in rendered
    assert "schema" not in rendered
    assert len(rendered) < 700


def test_diagnostics_presenter_includes_registered_remediation() -> None:
    """稳定错误必须展示公开 remediation，不能只报原因后迫使操作者猜测下一步。"""

    rendered = presentation.render_human_document(
        CliDocumentResult(
            DIAGNOSTICS_SCHEMA,
            {
                "schema": DIAGNOSTICS_SCHEMA,
                "issues": [
                    {
                        "code": "STATUS_UNAVAILABLE",
                        "key": "status",
                        "reason": "状态证据不可用",
                        "remediation": "修复登记后重新查询状态",
                    }
                ],
            },
        )
    )

    assert "[STATUS_UNAVAILABLE] status：状态证据不可用" in rendered
    assert "处理：修复登记后重新查询状态" in rendered


def test_diagnostic_locations_are_human_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一稳定错误只在 Operator 视图展示真实定位位置。"""

    error = DeploymentControlError(
        Diagnostic(
            "CONTROL_EXECUTABLE_UNTRUSTED",
            "docker",
            "宿主控制命令不受信",
            "恢复宿主控制路径权限",
        ),
        human_locations=("/usr/local/bin", "/usr/bin/docker"),
    )
    document = diagnostics_document(error)

    machine_stderr = io.StringIO()
    monkeypatch.setattr(sys, "stderr", machine_stderr)
    deployment_cli._write_diagnostics(
        document,
        operator_mode=False,
        human_locations=error.human_locations,
    )
    assert "/usr/local/bin" not in machine_stderr.getvalue()
    assert "CONTROL_EXECUTABLE_UNTRUSTED" in machine_stderr.getvalue()

    operator_stderr = io.StringIO()
    monkeypatch.setattr(sys, "stderr", operator_stderr)
    deployment_cli._write_diagnostics(
        document,
        operator_mode=True,
        human_locations=error.human_locations,
    )
    assert "相关位置\n- /usr/local/bin\n- /usr/bin/docker" in operator_stderr.getvalue()


@pytest.mark.parametrize(
    ("contract_id", "document", "expected"),
    (
        (
            STATUS_SCHEMA,
            {
                "schema": STATUS_SCHEMA,
                "registration": {"run_status": "promoted", "compliant": True},
                "issues": [{"code": "CACHE_PRESENT", "component": "builder"}],
            },
            ("登记 Run：已发布（promoted）", "登记闭合：是", "当前运行态检查项：1"),
        ),
        (
            EVIDENCE_QUERY_SCHEMA,
            {
                "schema": EVIDENCE_QUERY_SCHEMA,
                "query": {"trace_id": "trace-current"},
                "completeness": {"collection_status": "partial", "reasons": ["SOURCE_UNAVAILABLE"]},
                "sources": {
                    "release_identity": {"status": "complete"},
                    "stdout.backend": {
                        "status": "unavailable",
                        "scanned": 7,
                        "matched": 0,
                        "code": "SOURCE_UNAVAILABLE",
                    },
                    "stdout.gateway": {"status": "disabled"},
                    "audit": {"status": "not_applicable"},
                },
                "events": [
                    {
                        "occurred_at": "2026-11-29T13:00:00Z",
                        "source": "stdout.gateway",
                        "kind": "http.request",
                        "details": {"status": "rejected", "http_status": 401, "headers": "不可展示"},
                    }
                ],
            },
            (
                "Trace：trace-current",
                "完整性：部分可用（partial）",
                "release_identity · 完整（complete）",
                "stdout.backend · 不可用（unavailable） · 扫描 7 · 命中 0 · SOURCE_UNAVAILABLE",
                "stdout.gateway · 已禁用（disabled）",
                "audit · 不适用（not_applicable）",
                "2026-11-29T13:00:00Z · stdout.gateway · http.request · status=rejected · http_status=401",
            ),
        ),
        (
            SUPPORT_BUNDLE_SCHEMA,
            {
                "schema": SUPPORT_BUNDLE_SCHEMA,
                "created": True,
                "collection_status": "complete",
                "mode": "0600",
            },
            ("已创建：是", "采集状态：完整（complete）", "文件权限：0600"),
        ),
        (
            POSTGRES_BACKUP_PREVIEW_SCHEMA,
            {
                "schema": POSTGRES_BACKUP_PREVIEW_SCHEMA,
                "total_count": 3,
                "retain_refs": ["backup-new"],
                "delete_refs": ["backup-old"],
            },
            ("备份总数：3", "保留：backup-new", "删除：backup-old"),
        ),
        (
            POSTGRES_BACKUP_VERIFICATION_SCHEMA,
            {
                "schema": POSTGRES_BACKUP_VERIFICATION_SCHEMA,
                "verified": True,
                "manifest_sha256": "a" * 64,
                "plaintext_bytes": 9000,
            },
            ("验证通过：是", "文件清单SHA-256：" + "a" * 64, "完整归档字节数：9000"),
        ),
        (
            POSTGRES_BACKUP_PRUNE_RESULT_SCHEMA,
            {
                "schema": POSTGRES_BACKUP_PRUNE_RESULT_SCHEMA,
                "deleted_count": 2,
                "deleted_refs": ["backup-old-1", "backup-old-2"],
            },
            ("删除数量：2", "已删除：backup-old-1、backup-old-2"),
        ),
        (
            STORAGE_SCHEMA_STATUS_SCHEMA,
            {
                "schema": STORAGE_SCHEMA_STATUS_SCHEMA,
                "current": {domain: {"schema_version": version, "schema_fingerprint": "a" * 64,
                                     "catalog_fingerprint": "b" * 64}
                            for domain, version in {"wb_identity": 1, "app_core": 6, "app_ops": 1,
                                                   "wb_upload": 1, "wb_ocr": 2}.items()},
                "release_versions": {"wb_identity": 2, "app_core": 6, "wb_upload": 1, "wb_ocr": 2},
                "release_versions_match": False,
                "catalog_verification": "not_checked",
                "failure_code": "STORAGE_SCHEMA_MISMATCH",
            },
            ("登记域版本：app_core=6、app_ops=1、wb_identity=1、wb_upload=1、wb_ocr=2", "发布声明版本相符：否",
             "现场目录核验：未检查（not_checked）", "STORAGE_SCHEMA_MISMATCH"),
        ),
        (
            ROTATION_STATUS_SCHEMA,
            {
                "schema": ROTATION_STATUS_SCHEMA,
                "certificate": {
                    "level": "ok",
                    "days_remaining": 120,
                },
                "credentials": [{"role": "database_password", "name": "db-password", "compliant": True}],
            },
            ("证书等级：健康（ok）", "剩余天数：120", "database_password / db-password：合规=是"),
        ),
    ),
    ids=(
        "status",
        "evidence",
        "support",
        "backup-preview",
        "backup-verify",
        "backup-prune",
        "storage-schema-status",
        "rotation",
    ),
)
def test_human_presenters_use_current_public_contract_fields(
    contract_id: str,
    document: Mapping[str, object],
    expected: tuple[str, ...],
) -> None:
    """关键 Operator 视图必须消费登记的生产字段，不能用未登记字段形成表面成功。"""

    rendered = presentation.render_human_document(CliDocumentResult(contract_id, document))

    assert all(value in rendered for value in expected)
    assert "不可展示" not in rendered


def test_status_human_context_explains_checks_and_shows_resolved_paths() -> None:
    """status 应保留原因码，同时展示同快照诊断结论和本机真实定位路径。"""

    rendered = presentation.render_human_document(
        CliDocumentResult(
            STATUS_SCHEMA,
            {
                "schema": STATUS_SCHEMA,
                "active_release": {"release_id": "release-current"},
                "deployment_status": "promoted",
                "deployment_kind": "install",
                "deployment_self_verified": True,
                "registration": {
                    "run_status": "promoted",
                    "compliant": True,
                    "active_plan_id": "plan-current",
                },
                "storage": {"phase": "active"},
                "operational_warning_codes": [],
                "issues": [
                    {
                        "code": "INSTALLATION_IMAGE_MISSING",
                        "component": "installation_assets",
                    }
                ],
            },
            {
                "profile_path": "/srv/lyraflock/releases/release-current/deploy/profile.env",
                "plan_paths": (
                    {
                        "plan_id": "plan-current",
                        "path": "/srv/lyraflock/control/deployments/plans/plan-current.json",
                        "run_path": "/srv/lyraflock/control/deployments/runs/plan-current.json",
                    },
                ),
                "issue_advisories": (
                    {
                        "component": "installation_assets",
                        "severity": "warning",
                        "code": "INSTALLATION_IMAGE_MISSING",
                        "summary": "当前实例缺少登记镜像",
                        "remediation": "使用 lyfk history 查看当前历史",
                    },
                ),
                "warning_advisories": (),
            },
        )
    )

    assert "部署状态：已发布（promoted）" in rendered
    assert "部署类型：首次安装（install）" in rendered
    assert "活动发布运维告警：0" in rendered
    assert "当前运行态检查项：1" in rendered
    assert "已用 Profile：/srv/lyraflock/releases/release-current/deploy/profile.env" in rendered
    assert "计划文件：/srv/lyraflock/control/deployments/plans/plan-current.json" in rendered
    assert "Run journal：/srv/lyraflock/control/deployments/runs/plan-current.json" in rendered
    assert "[需关注（warning）] 安装材料（installation_assets） / INSTALLATION_IMAGE_MISSING" in rendered


def test_history_and_doctor_human_views_keep_machine_identity_discoverable() -> None:
    """历史和诊断需显示计划身份、保留状态、原因码与解析 Profile。"""

    history = presentation.render_human_document(
        CliDocumentResult(
            HISTORY_SCHEMA,
            {
                "schema": HISTORY_SCHEMA,
                "deployments": [
                    {
                        "plan_id": "plan-current",
                        "release_id": "release-current",
                        "status": "promoted",
                        "updated_at": "2026-08-28T00:00:00Z",
                        "active": True,
                    }
                ],
            },
            {
                "profile_path": "/srv/lyraflock/releases/release-current/deploy/profile.env",
                "plan_paths": (
                    {
                        "plan_id": "plan-current",
                        "path": "/srv/lyraflock/control/deployments/plans/plan-current.json",
                        "run_path": "/srv/lyraflock/control/deployments/runs/plan-current.json",
                    },
                ),
            },
        )
    )
    doctor = presentation.render_human_document(
        CliDocumentResult(
            DOCTOR_SCHEMA,
            {
                "schema": DOCTOR_SCHEMA,
                "status": "warning",
                "exit_code": 1,
                "checks": [
                    {
                        "name": "backup",
                        "severity": "warning",
                        "code": "BACKUP_CATALOG_ATTENTION_REQUIRED",
                        "summary": "当前尚无历史备份组",
                    }
                ],
            },
            {"profile_path": "/srv/lyraflock/releases/release-current/deploy/profile.env"},
        )
    )

    assert "计划：plan-current | 当前活动：是" in history
    assert "计划文件：/srv/lyraflock/control/deployments/plans/plan-current.json" in history
    assert "状态：需关注（warning）" in doctor
    assert "BACKUP_CATALOG_ATTENTION_REQUIRED" in doctor
    assert "已用 Profile：/srv/lyraflock/releases/release-current/deploy/profile.env" in doctor


def test_doctor_human_context_adds_actions_without_replacing_diagnostic_facts() -> None:
    """人工 doctor 使用机器文档的原因、事实与等级，sidecar 仅补充处置和路径。"""

    summary = "没有活动 release，因此不存在可验证的版本安装材料"
    document = {
        "schema": DOCTOR_SCHEMA,
        "status": "unhealthy",
        "exit_code": 2,
        "checks": [{
            "name": "installation-assets",
            "severity": "failed",
            "code": "ACTIVE_RELEASE_UNAVAILABLE",
            "summary": summary,
        }],
    }
    rendered = presentation.render_human_document(
        CliDocumentResult(DOCTOR_SCHEMA, document, {
            "profile_path": "/srv/lyraflock/releases/release-current/deploy/profile.env",
            "issue_advisories": ({
                "component": "installation_assets",
                "check_name": "installation-assets",
                "check_code": "ACTIVE_RELEASE_UNAVAILABLE",
                "severity": "warning",
                "code": "ACTIVE_RELEASE_UNAVAILABLE",
                "summary": "synthetic conflicting sidecar summary",
                "remediation": "先完成首次部署，再核对安装材料",
            },),
        })
    )

    assert summary + "（ACTIVE_RELEASE_UNAVAILABLE）" in rendered
    assert "[异常（failed）]" in rendered
    assert "先完成首次部署" in rendered
    assert "/srv/lyraflock/releases/release-current/deploy/profile.env" in rendered
    assert "synthetic conflicting" not in rendered
    checks = document["checks"]
    assert isinstance(checks, list)
    assert checks[0]["summary"] == summary


def test_terminal_interaction_writes_preview_and_prompt_only_to_stderr() -> None:
    """preview 与 prompt 使用 stderr + stdin，不占用最终 stdout。"""

    stdin = io.StringIO("PROMOTE_plan\n")
    stderr = io.StringIO()
    interaction = presentation.TerminalInteraction(
        operator_mode=True,
        capabilities=presentation.TerminalCapabilities(True, True, True),
        stdin=stdin,
        stderr=stderr,
        preview_contract_ids=(PLAN_SCHEMA,),
        may_prompt=True,
        confirmation_prefix="PROMOTE_",
    )
    interaction.show_preview(
        CliDocumentResult(
            PLAN_SCHEMA,
            {
                "schema": PLAN_SCHEMA,
                "plan_id": "plan",
                "release": {"release_id": "release"},
            },
        )
    )

    assert interaction.confirmation("PROMOTE_plan", None) == "PROMOTE_plan"
    displayed = stderr.getvalue()
    assert displayed.startswith("部署计划\n")
    assert displayed.endswith("输入 PROMOTE_plan 继续：")


def test_terminal_capabilities_fail_closed_when_isatty_itself_is_unavailable() -> None:
    """关闭或失效的标准流查询不得越过 main 的结构化失败边界抛出原始异常。"""

    class BrokenTerminal:
        def isatty(self) -> bool:
            raise ValueError("closed")

    assert presentation.terminal_capabilities(
        stdin=BrokenTerminal(),
        stderr=BrokenTerminal(),
        stdout=BrokenTerminal(),
    ) == presentation.TerminalCapabilities(False, False, False)


def test_preview_and_prompt_io_failures_remain_pre_transaction_interaction_errors() -> None:
    """preview/prompt 的标准流故障必须阻断后续步骤，并保持交互失败身份。"""

    class BrokenWriter(io.StringIO):
        def write(self, _value: str) -> int:
            raise OSError("closed")

    preview = presentation.TerminalInteraction(
        operator_mode=True,
        capabilities=presentation.TerminalCapabilities(True, True, True),
        stdin=io.StringIO(),
        stderr=BrokenWriter(),
        preview_contract_ids=(PLAN_SCHEMA,),
        may_prompt=True,
        confirmation_prefix="PROMOTE_",
    )

    with pytest.raises(presentation.HumanPreviewError):
        preview.show_preview(
            CliDocumentResult(
                PLAN_SCHEMA,
                {"schema": PLAN_SCHEMA, "plan_id": "plan", "release": {}},
            )
        )
    with pytest.raises(presentation.HumanInteractionError, match="确认通道"):
        preview.confirmation("PROMOTE_plan", None)


def test_progress_io_failure_cannot_interrupt_the_running_transaction() -> None:
    """非授权心跳在 stderr 中途关闭时必须静默停止，不能向有界进程回调传播异常。"""

    class BrokenWriter(io.StringIO):
        def write(self, _value: str) -> int:
            raise OSError("closed")

    presentation.write_progress(
        CommandProgress(operation="build", elapsed_seconds=30, idle_seconds=5),
        stream=BrokenWriter(),
    )


def test_preview_and_confirmation_are_bound_to_the_registered_interaction_contract() -> None:
    """交互端口拒绝未登记预览以及未绑定确认前缀的 handler 请求。"""

    interaction = presentation.TerminalInteraction(
        operator_mode=True,
        capabilities=presentation.TerminalCapabilities(True, True, True),
        stdin=io.StringIO(),
        stderr=io.StringIO(),
        preview_contract_ids=(PLAN_SCHEMA,),
        may_prompt=True,
        confirmation_prefix="PROMOTE_",
    )

    with pytest.raises(presentation.HumanPreviewError, match="未登记"):
        interaction.show_preview(
            CliDocumentResult(
                STATUS_SCHEMA,
                {"schema": STATUS_SCHEMA, "issues": []},
            )
        )
    with pytest.raises(presentation.HumanInteractionError, match="前缀"):
        interaction.confirmation("DELETE_plan", None)


def test_main_classifies_preview_failure_before_final_result_presentation(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """handler 阶段预览合同错误不得伪报为已完成事务的最终展示失败。"""

    def handler(_args: argparse.Namespace, context: CliExecutionContext) -> CliDocumentResult:
        context.interaction.show_preview(
            CliDocumentResult(
                PLAN_SCHEMA,
                {"schema": PLAN_SCHEMA, "plan_id": "plan", "release": {}},
            )
        )
        raise AssertionError("未登记预览后不得继续 handler")

    replacement = tuple(
        spec if spec.name != "status" else dataclasses.replace(spec, handler=handler)
        for spec in cli_commands.COMMAND_SPECS
    )
    monkeypatch.setattr(cli_commands, "COMMAND_SPECS", replacement)
    monkeypatch.setattr(cli_dependency_local_io, "validate_control_python_runtime", lambda _root: None)

    assert deployment_cli.main(("--operator", "status")) == 3
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "HUMAN_INTERACTION_FAILED" in captured.err
    assert "RESULT_EMISSION_FAILED" not in captured.err


def test_machine_preview_serialization_failure_blocks_later_handler_steps(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """不可序列化预览必须成为交互失败，且不得继续确认或 mutation。"""

    steps: list[str] = []

    def handler(_args: argparse.Namespace, context: CliExecutionContext) -> CliDocumentResult:
        steps.append("preview")
        context.interaction.show_preview(
            CliDocumentResult(
                PLAN_SCHEMA,
                {"schema": PLAN_SCHEMA, "plan_id": object()},
            )
        )
        steps.append("mutation")
        raise AssertionError("预览失败后不得继续 handler")

    replacement = tuple(
        spec
        if spec.name != "status"
        else dataclasses.replace(
            spec,
            handler=handler,
            interaction=InteractionContract(preview_contract_ids=(PLAN_SCHEMA,)),
        )
        for spec in cli_commands.COMMAND_SPECS
    )
    monkeypatch.setattr(cli_commands, "COMMAND_SPECS", replacement)
    monkeypatch.setattr(cli_dependency_local_io, "validate_control_python_runtime", lambda _root: None)

    assert deployment_cli.main(("status",)) == 3
    captured = capsys.readouterr()
    assert steps == ["preview"]
    assert "HUMAN_INTERACTION_FAILED" in captured.err
    assert "UNEXPECTED_CONTROL_FAILURE" not in captured.err


def test_preview_flush_failure_is_a_human_interaction_error() -> None:
    """预览已经写入但 flush 失败时仍不得进入确认或最终结果路径。"""

    class BrokenFlush(io.StringIO):
        def flush(self) -> None:
            raise OSError("closed")

    interaction = presentation.TerminalInteraction(
        operator_mode=True,
        capabilities=presentation.TerminalCapabilities(True, True, True),
        stdin=io.StringIO(),
        stderr=BrokenFlush(),
        preview_contract_ids=(PLAN_SCHEMA,),
        may_prompt=False,
        confirmation_prefix=None,
    )

    with pytest.raises(presentation.HumanPreviewError):
        interaction.show_preview(
            CliDocumentResult(
                PLAN_SCHEMA,
                {"schema": PLAN_SCHEMA, "plan_id": "plan", "release": {}},
            )
        )


def test_final_presenter_failure_does_not_reexecute_handler(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """事务结果形成后的展示失败只返回安全错误，不重放 handler。"""

    calls: list[bool] = []

    def handler(_args: argparse.Namespace, _context: CliExecutionContext) -> CliDocumentResult:
        calls.append(True)
        return CliDocumentResult(
            STATUS_SCHEMA,
            {"schema": STATUS_SCHEMA, "issues": []},
        )

    def fail_presenter(_document: Mapping[str, object]) -> list[str]:
        raise ValueError("synthetic presenter failure")

    replacement = tuple(
        spec if spec.name != "status" else dataclasses.replace(spec, handler=handler)
        for spec in cli_commands.COMMAND_SPECS
    )
    monkeypatch.setattr(cli_commands, "COMMAND_SPECS", replacement)
    monkeypatch.setitem(presentation._PRESENTERS, STATUS_SCHEMA, fail_presenter)
    monkeypatch.setattr(cli_dependency_local_io, "validate_control_python_runtime", lambda _root: None)

    assert deployment_cli.main(("--operator", "status")) == 3
    assert calls == [True]
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "RESULT_EMISSION_FAILED" in captured.err


def test_document_exit_code_is_resolved_before_stdout_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """退出政策故障不得发生在最终文档已经部分写入之后。"""

    def fail_exit_policy(
        _output: OutputContract,
        _document: Mapping[str, object],
    ) -> int:
        raise ValueError("synthetic exit policy failure")

    output = io.StringIO()
    monkeypatch.setattr(OutputContract, "exit_code", fail_exit_policy)
    spec = dataclasses.replace(
        next(item for item in cli_commands.COMMAND_SPECS if item.name == "doctor"),
        output=OutputContract(
            CliOutputKind.DOCUMENT,
            ("synthetic/v1",),
            CliExitPolicy.DOCUMENT_EXIT_CODE,
        ),
    )

    with pytest.raises(deployment_cli._FinalResultEmissionError):
        deployment_cli._write_document_result(
            CliDocumentResult(
                "synthetic/v1",
                {"schema": "synthetic/v1"},
            ),
            spec=spec,
            operator_mode=False,
            stream=output,
        )

    assert output.getvalue() == ""


@pytest.mark.parametrize(
    ("arguments", "expected_code", "failure_kind"),
    (
        (("--operator", "status"), "RESULT_EMISSION_FAILED", "output"),
        (("status",), '"code":"RESULT_EMISSION_FAILED"', "output"),
        (("status",), '"code":"RESULT_EMISSION_FAILED"', "result-type"),
    ),
    ids=("human", "machine", "result-type"),
)
def test_final_result_failure_does_not_recommend_replaying_transaction(
    arguments: tuple[str, ...],
    expected_code: str,
    failure_kind: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """handler 已返回后的结果类型或 Human/machine 输出故障均不能提示重放事务。"""

    class BrokenOutput(io.StringIO):
        def __init__(self) -> None:
            super().__init__()
            self._buffer = io.BytesIO()
            self._buffer.close()

        @property
        def buffer(self) -> io.BytesIO:
            return self._buffer

        def write(self, _value: str) -> int:
            raise OSError("closed")

        def isatty(self) -> bool:
            return False

    calls: list[bool] = []

    def handler(_args: argparse.Namespace, _context: CliExecutionContext) -> CliDocumentResult:
        calls.append(True)
        if failure_kind == "result-type":
            # 故障注入：返回类型故意违反 handler 合同，验证统一结果边界。
            return cast(CliDocumentResult, None)
        return CliDocumentResult(
            STATUS_SCHEMA,
            {"schema": STATUS_SCHEMA, "issues": []},
        )

    replacement = tuple(
        spec if spec.name != "status" else dataclasses.replace(spec, handler=handler)
        for spec in cli_commands.COMMAND_SPECS
    )
    stdout = io.StringIO() if failure_kind == "result-type" else BrokenOutput()
    stderr = io.StringIO()
    monkeypatch.setattr(cli_commands, "COMMAND_SPECS", replacement)
    monkeypatch.setattr(cli_dependency_local_io, "validate_control_python_runtime", lambda _root: None)
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)

    assert deployment_cli.main(arguments) == 3
    assert calls == [True]
    assert stdout.getvalue() == ""
    assert expected_code in stderr.getvalue()
    assert "UNEXPECTED_CONTROL_FAILURE" not in stderr.getvalue()
    assert "不要重复执行变更" in stderr.getvalue()


@pytest.mark.parametrize(("command", "expected_exit"), (("logs", 0), ("doctor", 2), ("evidence-query", 1)))
def test_broken_pipe_preserves_document_status_and_closes_log_source(
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    expected_exit: int,
) -> None:
    """下游关闭日志流时释放来源；失败或部分采集的文档保留业务退出码，不重复 handler。"""

    class BrokenOutput:
        """首次二进制写入即模拟下游关闭。"""

        buffer: BrokenOutput

        def __init__(self) -> None:
            self.buffer = self

        def write(self, _value: object) -> int:
            raise BrokenPipeError

        def flush(self) -> None:
            return None

        def isatty(self) -> bool:
            return False

    closed: list[bool] = []

    def event_source() -> Iterator[Mapping[str, object]]:
        try:
            yield {"schema": LOG_EVENT_SCHEMA, "event": {}}
        finally:
            closed.append(True)

    events = event_source()
    calls: list[bool] = []

    def handler(_args: argparse.Namespace, _context: CliExecutionContext) -> CliDocumentResult | CliStreamResult:
        calls.append(True)
        if command == "logs":
            return CliStreamResult(LOG_EVENT_SCHEMA, events)
        if command == "doctor":
            return CliDocumentResult(DOCTOR_SCHEMA, {"schema": DOCTOR_SCHEMA, "exit_code": 2})
        return CliDocumentResult(EVIDENCE_QUERY_SCHEMA,
                                 {"schema": EVIDENCE_QUERY_SCHEMA, "collection_status": "partial"})

    replacement = tuple(
        spec if spec.name != command else dataclasses.replace(spec, handler=handler)
        for spec in cli_commands.COMMAND_SPECS
    )
    monkeypatch.setattr(cli_commands, "COMMAND_SPECS", replacement)
    monkeypatch.setattr(cli_dependency_local_io, "validate_control_python_runtime", lambda _root: None)
    monkeypatch.setattr(sys, "stdout", BrokenOutput())

    arguments = (("logs", "backend") if command == "logs" else ("doctor",)
                 if command == "doctor" else ("evidence-query", "--trace-id", "trc_fixture"))
    assert deployment_cli.main(arguments) == expected_exit
    assert calls == [True]
    assert closed == ([True] if command == "logs" else [])


@pytest.mark.parametrize(
    "failure_kind",
    (
        "stream-contract",
        "event-contract",
        "serialization",
        "write",
        "flush",
        "human-presenter",
    ),
)
def test_stream_emission_failures_use_stable_final_result_diagnostics(
    failure_kind: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """已形成 stream 后的合同、展示和输出故障不得伪装成未分类控制错误。"""

    class ControlledOutput:
        buffer: ControlledOutput

        def __init__(self) -> None:
            self.buffer = self

        def write(self, value: object) -> int:
            if failure_kind == "write":
                raise OSError("closed")
            return len(value) if isinstance(value, str | bytes) else 0

        def flush(self) -> None:
            if failure_kind == "flush":
                raise OSError("closed")

        def isatty(self) -> bool:
            return False

    event_contract_id = STATUS_SCHEMA if failure_kind == "stream-contract" else LOG_EVENT_SCHEMA
    event: Mapping[str, object] = {
        "schema": STATUS_SCHEMA if failure_kind == "event-contract" else LOG_EVENT_SCHEMA,
        "event": set() if failure_kind == "serialization" else {},
    }
    calls: list[bool] = []
    closed: list[bool] = []

    def event_source() -> Iterator[Mapping[str, object]]:
        try:
            yield event
        finally:
            closed.append(True)

    events = event_source()

    def handler(_args: argparse.Namespace, _context: CliExecutionContext) -> CliStreamResult:
        calls.append(True)
        return CliStreamResult(event_contract_id, events)

    replacement = tuple(
        spec if spec.name != "logs" else dataclasses.replace(spec, handler=handler)
        for spec in cli_commands.COMMAND_SPECS
    )
    if failure_kind == "human-presenter":
        monkeypatch.setitem(
            presentation._STREAM_PRESENTERS,
            LOG_EVENT_SCHEMA,
            lambda *_args, **_kwargs: (_ for _ in ()).throw(ValueError("presenter failed")),
        )
    stderr = io.StringIO()
    monkeypatch.setattr(cli_commands, "COMMAND_SPECS", replacement)
    monkeypatch.setattr(cli_dependency_local_io, "validate_control_python_runtime", lambda _root: None)
    monkeypatch.setattr(sys, "stderr", stderr)
    monkeypatch.setattr(sys, "stdout", ControlledOutput())
    arguments = ("--operator", "logs", "backend") if failure_kind == "human-presenter" else ("logs", "backend")

    assert deployment_cli.main(arguments) == 3
    assert calls == [True]
    assert "RESULT_EMISSION_FAILED" in stderr.getvalue()
    assert "UNEXPECTED_CONTROL_FAILURE" not in stderr.getvalue()
    assert closed == ([] if failure_kind == "stream-contract" else [True])


@pytest.mark.parametrize("stderr_broken", (False, True))
def test_stream_producer_control_error_keeps_original_diagnostic(
    stderr_broken: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """惰性 producer 失败保留控制错误身份；清理或诊断断管不改变原退出码。"""

    class DiagnosticOutput(io.StringIO):
        def write(self, value: str) -> int:
            if stderr_broken:
                raise BrokenPipeError
            return super().write(value)

    class FailingEvents:
        closed: bool = False

        def __iter__(self) -> Iterator[Mapping[str, object]]:
            return self

        def __next__(self) -> Mapping[str, object]:
            raise DeploymentControlError(
                Diagnostic(
                    "STREAM_PRODUCER_FAILED",
                    "logs",
                    "日志 producer 失败",
                    "修复 producer 后重试查询",
                )
            )

        def close(self) -> None:
            self.closed = True
            raise BrokenPipeError

    events = FailingEvents()

    def handler(_args: argparse.Namespace, _context: CliExecutionContext) -> CliStreamResult:
        return CliStreamResult(LOG_EVENT_SCHEMA, events)

    replacement = tuple(
        spec if spec.name != "logs" else dataclasses.replace(spec, handler=handler)
        for spec in cli_commands.COMMAND_SPECS
    )
    stderr = DiagnosticOutput()
    monkeypatch.setattr(cli_commands, "COMMAND_SPECS", replacement)
    monkeypatch.setattr(cli_dependency_local_io, "validate_control_python_runtime", lambda _root: None)
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    monkeypatch.setattr(sys, "stderr", stderr)

    assert deployment_cli.main(("logs", "backend")) == 2
    if not stderr_broken:
        assert "STREAM_PRODUCER_FAILED" in stderr.getvalue()
        assert "RESULT_EMISSION_FAILED" not in stderr.getvalue()
    assert events.closed


@pytest.mark.parametrize("origin", ("handler", "producer"))
def test_internal_broken_pipe_is_not_a_closed_stdout(
    origin: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """处理函数和惰性数据源的断管仍是失败，标准输出正常时不得静默返回成功。"""
    class FailingEvents:
        closed = False

        def __iter__(self) -> Iterator[Mapping[str, object]]:
            return self

        def __next__(self) -> Mapping[str, object]:
            raise BrokenPipeError("source pipe failed")

        def close(self) -> None:
            self.closed = True

    events = FailingEvents()
    calls: list[bool] = []

    def handler(_args: argparse.Namespace, _context: CliExecutionContext) -> CliStreamResult:
        calls.append(True)
        if origin == "handler":
            raise BrokenPipeError("handler pipe failed")
        return CliStreamResult(LOG_EVENT_SCHEMA, events)

    replacement = tuple(
        spec if spec.name != "logs" else dataclasses.replace(spec, handler=handler)
        for spec in cli_commands.COMMAND_SPECS
    )
    stdout, stderr = io.StringIO(), io.StringIO()
    monkeypatch.setattr(cli_commands, "COMMAND_SPECS", replacement)
    monkeypatch.setattr(cli_dependency_local_io, "validate_control_python_runtime", lambda _root: None)
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)

    assert deployment_cli.main(("logs", "backend")) == 3
    assert calls == [True]
    assert events.closed == (origin == "producer")
    assert stdout.getvalue() == ""
    assert "UNEXPECTED_CONTROL_FAILURE" in stderr.getvalue()
    assert "pipe failed" not in stderr.getvalue()


@pytest.mark.parametrize(
    ("interruption", "cleanup_fails", "diagnostics_available"),
    (
        (KeyboardInterrupt, False, True),
        (SystemExit, False, True),
        (KeyboardInterrupt, True, True),
        (SystemExit, True, True),
        (KeyboardInterrupt, True, False),
        (SystemExit, True, False),
    ),
)
def test_stream_interrupt_preserves_exit_status_and_cleanup_diagnostic(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    interruption: type[BaseException],
    cleanup_fails: bool,
    diagnostics_available: bool,
) -> None:
    """真实日志生成器中断时清理已接管来源，清理失败不改变原退出码。"""

    process = cast("subprocess.Popen[bytes]", object())
    cleanup_calls: list[bool] = []
    failure = interruption(7)

    def interrupted_processes() -> Iterator[tuple[subprocess.Popen[bytes], DeploymentServiceRole]]:
        """交付一个进程身份，在进入读取线程前模拟中断。"""

        yield process, "backend"
        raise failure

    def cleanup_runtime(
        processes: Mapping[subprocess.Popen[bytes], DeploymentServiceRole], **_kwargs: object,
    ) -> None:
        """只替换进程回收边界，使用现有固定诊断模拟清理失败。"""

        assert processes == {process: "backend"}
        cleanup_calls.append(True)
        if cleanup_fails:
            raise control_diagnostics.control_error(
                "DOCKER_LOGS_CLEANUP_FAILED", "backend", "日志进程未能回收", "检查日志进程状态后重试",
            )

    raw_lines = log_streams._iter_docker_log_lines(
        interrupted_processes(), data_deadline=None, cleanup_deadline=None, maximum_total_bytes=None,
    )

    class InterruptedEvents:
        closed: bool = False

        def __iter__(self) -> Iterator[Mapping[str, object]]:
            return self

        def __next__(self) -> Mapping[str, object]:
            next(raw_lines)
            pytest.fail("中断来源不应产出事件")

        def close(self) -> None:
            self.closed = True
            raw_lines.close()

    events = InterruptedEvents()

    def handler(_args: argparse.Namespace, _context: CliExecutionContext) -> CliStreamResult:
        return CliStreamResult(LOG_EVENT_SCHEMA, events)

    replacement = tuple(
        spec if spec.name != "logs" else dataclasses.replace(spec, handler=handler)
        for spec in cli_commands.COMMAND_SPECS
    )
    monkeypatch.setattr(cli_commands, "COMMAND_SPECS", replacement)
    monkeypatch.setattr(cli_dependency_local_io, "validate_control_python_runtime", lambda _root: None)
    monkeypatch.setattr(log_streams, "_cleanup_docker_log_runtime", cleanup_runtime)
    if not diagnostics_available:
        if isinstance(failure, SystemExit):
            closed_stderr = io.StringIO()
            closed_stderr.close()
            monkeypatch.setattr(sys, "stderr", closed_stderr)
        else:
            def fail_diagnostics(*_args: object, **_kwargs: object) -> None:
                """仅模拟次级诊断输出故障，不改变主异常来源。"""

                raise OSError("diagnostic channel unavailable")

            monkeypatch.setattr(deployment_cli, "_write_diagnostics", fail_diagnostics)

    if isinstance(failure, SystemExit):
        with pytest.raises(SystemExit) as captured:
            deployment_cli.main(("logs", "backend"))
        assert captured.value.code == 7
    else:
        assert deployment_cli.main(("logs", "backend")) == 130
    assert events.closed
    assert cleanup_calls == [True]
    output = capsys.readouterr()
    assert output.out == ""
    if cleanup_fails and diagnostics_available:
        assert json.loads(output.err)["issues"][0]["code"] == "DOCKER_LOGS_CLEANUP_FAILED"
    else:
        assert output.err == ""


def test_generic_stream_route_uses_contract_presenter_without_route_specific_arguments(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """流式 route 只登记事件 Presenter，main 不读取 logs 专属参数。"""

    contract_id = "lyraflockSyntheticCliEvent/v1"
    template = next(spec for spec in cli_commands.COMMAND_SPECS if spec.name == "logs")

    def handler(_args: argparse.Namespace, _context: CliExecutionContext) -> CliStreamResult:
        return CliStreamResult(
            contract_id,
            iter(({"schema": contract_id, "message": "事件完成"},)),
        )

    def presenter(
        event: Mapping[str, object],
        _result: CliStreamResult,
        *,
        color: bool,
    ) -> str:
        assert color is False
        return str(event["message"])

    synthetic = dataclasses.replace(
        template,
        name="synthetic-stream",
        arguments=(),
        handler=handler,
        output=OutputContract(CliOutputKind.STREAM, (contract_id,)),
        help=dataclasses.replace(
            template.help,
            examples=(HelpExample(HelpExampleKind.DIRECT),),
        ),
        operator_path=("synthetic-stream",),
    )
    monkeypatch.setattr(cli_commands, "COMMAND_SPECS", (*cli_commands.COMMAND_SPECS, synthetic))
    monkeypatch.delitem(presentation._STREAM_PRESENTERS, LOG_EVENT_SCHEMA)
    monkeypatch.setitem(presentation._STREAM_PRESENTERS, contract_id, presenter)
    monkeypatch.setattr(cli_dependency_local_io, "validate_control_python_runtime", lambda _root: None)

    assert deployment_cli.main(("--operator", "synthetic-stream")) == 0
    captured = capsys.readouterr()
    assert captured.out == "事件完成\n"
    assert captured.err == ""


def test_missing_stream_presenter_fails_before_handler_with_stable_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """事件 Presenter 闭包漂移必须在执行日志查询前形成稳定交互诊断。"""

    contract_id = "lyraflockMissingCliEvent/v1"

    def handler(_args: argparse.Namespace, _context: CliExecutionContext) -> CliStreamResult:
        raise AssertionError("缺少事件 Presenter 时不得进入 handler")

    replacement = tuple(
        spec
        if spec.name != "logs"
        else dataclasses.replace(
            spec,
            handler=handler,
            output=OutputContract(CliOutputKind.STREAM, (contract_id,)),
        )
        for spec in cli_commands.COMMAND_SPECS
    )
    monkeypatch.setattr(cli_commands, "COMMAND_SPECS", replacement)

    assert deployment_cli.main(("--operator", "logs", "backend")) == 3
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "HUMAN_INTERACTION_FAILED" in captured.err


def test_history_human_view_preserves_every_returned_record() -> None:
    """历史条数由查询层决定，Human 展示不能再次截断到 20 条。"""

    rows = [{"release_id": f"release-{number:03}", "plan_id": f"plan-{number:03}"} for number in range(100)]
    lines = presentation._present_history({"deployments": rows})
    assert sum(line.startswith("- release-") for line in lines) == 100
    assert any("release-099" in line for line in lines)


def test_human_log_event_is_single_line_in_shanghai_timezone() -> None:
    """人工日志转换显示时区、拒绝越界时间，并转义上下文和消息中的换行控制字符。"""

    document = {
        "schema": LOG_EVENT_SCHEMA,
        "release_id": _LOG_RELEASE_ID,
        "service": "backend",
        "docker_timestamp": "2026-08-03T06:25:45.147690042Z",
        "event": {
            "level": "error",
            "logger": "app.api.errors\tworker",
            "event_name": "message.failed\rretry\u2028later",
            "trace_id": "trc_unit",
            "context": {"surface_class": "workbench_api_prefix"},
            "message": "第一行\n第二行",
        },
        "truncated": False,
    }
    line = presentation.format_human_log_event(document, display_timezone="Asia/Shanghai")

    assert line == (
        "2026-08-03 14:25:45.147+08:00 【错误】 服务=后端（backend） "
        "事件=message.failed\\rretry\\u2028later 链路=trc_unit "
        'context={"surface_class":"workbench_api_prefix"} 第一行\\n第二行'
    )
    assert "\n" not in line
    assert "\r" not in line
    assert "\t" not in line
    assert "\u2028" not in line
    for timestamp, zone in (
        ("9999-12-31T23:59:59Z", "Asia/Shanghai"),
        ("0001-01-01T00:00:00Z", "Etc/GMT+1"),
    ):
        with pytest.raises(ValueError, match="显示时区"):
            presentation.format_human_log_event(
                {**document, "docker_timestamp": timestamp}, display_timezone=zone,
            )


def test_human_log_event_explicitly_labels_http_202_as_accepted() -> None:
    """人工 logs 输出不能让已受理 202 被误读为同步完成。"""

    line = presentation.format_human_log_event(
        {
            "schema": LOG_EVENT_SCHEMA,
            "release_id": _LOG_RELEASE_ID,
            "service": "backend",
            "docker_timestamp": _DOCKER_TIMESTAMP,
            "event": {
                "event_name": "http.server.request.completed",
                "trace_id": "trc_accepted",
                "status": "success",
                "http_status": 202,
                "message": "请求已受理",
            },
            "truncated": False,
        },
        display_timezone="Asia/Shanghai",
    )

    assert "http_status=202 http_disposition=accepted" in line


def test_human_log_event_escapes_format_and_surrogate_codepoints() -> None:
    """双向格式符和孤立代理项不得重排终端文本或使 UTF-8 输出崩溃。"""

    line = presentation.format_human_log_event(
        {
            "schema": LOG_EVENT_SCHEMA,
            "release_id": _LOG_RELEASE_ID,
            "service": "gateway",
            "docker_timestamp": _DOCKER_TIMESTAMP,
            "event": {"message": "before\u202eafter\ud800"},
            "truncated": False,
        },
        display_timezone="Asia/Shanghai",
    )

    assert "\u202e" not in line
    assert "\ud800" not in line
    assert "before\\u202eafter\\ud800" in line
    assert "【未分级】【原始输出】 服务=网关（gateway）" in line
    line.encode("utf-8", errors="strict")


@pytest.mark.parametrize(
    ("level", "label", "ansi_prefix"),
    (
        ("debug", "【调试】", ""),
        ("info", "【信息】", ""),
        ("warning", "【警告】", "\x1b[1;33m"),
        ("error", "【错误】", "\x1b[1;31m"),
        ("critical", "【严重】", "\x1b[1;97;41m"),
        ("WARNING", "【警告】", "\x1b[1;33m"),
        ("notice", "【未分级】", ""),
    ),
)
def test_human_log_event_localizes_structured_severity_and_limits_ansi_to_label(
    level: str,
    label: str,
    ansi_prefix: str,
) -> None:
    """来源级别统一投影到机器与人工输出；未知值不阻断消息，颜色只包裹固定标签。"""

    document = log_streams._redacted_log_event(
        "backend",
        json.dumps({
            "level": level,
            "event_name": "operation.completed",
            "trace_id": "trc_unit",
            "message": "故障正文\x1b[31m不可成为终端控制码",
        }),
        docker_timestamp=_DOCKER_TIMESTAMP, release_id=_LOG_RELEASE_ID, trace_id=None,
    )
    assert document is not None
    event = cast(Mapping[str, object], document["event"])
    assert event.get("level") == (level.lower() if level.lower() in HTTP_LOG_LEVEL_VALUES else None)

    uncolored = presentation.format_human_log_event(document, display_timezone="Asia/Shanghai")
    colored = presentation.format_human_log_event(document, display_timezone="Asia/Shanghai", color=True)

    assert f"{label} 服务=后端（backend） 事件=operation.completed 链路=trc_unit" in uncolored
    assert "\x1b" not in uncolored
    if ansi_prefix:
        assert f"{ansi_prefix}{label}\x1b[0m 服务=后端（backend）" in colored
    else:
        assert colored == uncolored
    assert "故障正文\\x1b[31m不可成为终端控制码" in colored
    assert colored.count("\x1b[") == (2 if ansi_prefix else 0)


@pytest.mark.parametrize(
    "message",
    (
        "Traceback (most recent call last): runtime failed",
        "unhandled exception from dependency",
        "fatal error while flushing output",
    ),
)
def test_human_log_event_marks_high_confidence_raw_failure_as_severe(message: str) -> None:
    """无结构化身份的明确崩溃证据只能在人工视图标为严重原始输出。"""

    line = presentation.format_human_log_event(
        {
            "schema": LOG_EVENT_SCHEMA,
            "release_id": _LOG_RELEASE_ID,
            "service": "backend",
            "docker_timestamp": _DOCKER_TIMESTAMP,
            "event": {"message": message},
            "truncated": False,
        },
        display_timezone="Asia/Shanghai",
    )

    assert "【严重】【原始输出】 服务=后端（backend）" in line


def test_human_log_event_keeps_ordinary_raw_output_unclassified_without_keyword_guessing() -> None:
    """普通原始行不得因宽松 error 或 warning 词命中而伪装成结构化故障。"""

    line = presentation.format_human_log_event(
        {
            "schema": LOG_EVENT_SCHEMA,
            "release_id": _LOG_RELEASE_ID,
            "service": "gateway",
            "docker_timestamp": _DOCKER_TIMESTAMP,
            "event": {"message": "warning: retry after transient error"},
            "truncated": False,
        },
        display_timezone="Asia/Shanghai",
    )

    assert "【未分级】【原始输出】 服务=网关（gateway）" in line
    assert "【警告】" not in line
    assert "【错误】" not in line


@pytest.mark.parametrize(
    ("fields", "context_fields", "summary"),
    (
        pytest.param({"duration_ms": None}, {"duration_ms": 0, "http_status": 202},
                     "耗时=0ms http_status=202 http_disposition=accepted", id="context-integers"),
        pytest.param({}, {"duration_ms": 1.5, "http_status": "202"}, "", id="context-other-types"),
        pytest.param({"duration_ms": 7, "http_status": 204}, {"duration_ms": 1.5, "http_status": "202"},
                     "耗时=7ms http_status=204", id="top-level-integers"),
        pytest.param({"duration_ms": True, "http_status": False}, {"duration_ms": 0, "http_status": 202},
                     "", id="top-level-booleans"),
        pytest.param({"duration_ms": -1, "http_status": 600}, {"duration_ms": 0, "http_status": 202},
                     "", id="top-level-range"),
    ),
)
def test_human_log_event_shows_safe_observation_dimensions_in_contract_order(
    fields: Mapping[str, object], context_fields: Mapping[str, object], summary: str,
) -> None:
    """完整上下文随事件保留；可选摘要只显示有效值，不中断后续人工日志。"""

    context = {
        "operation_kind": "recognition.adapter",
        "invocation_ref": "tcall_" + "a" * 32,
        "result_ref": "rres_" + "b" * 32,
        "outcome_reason": "completed",
        "event_count": 3,
        **context_fields,
    }
    events: list[Mapping[str, object]] = []
    for payload in (
        {"event_name": "recognition.adapter.completed", "trace_id": "trc_unit", "status": "success",
         "context": context, "message": "运行事件", **fields},
        {"event_name": "operation.completed", "trace_id": "trc_next", "message": "后续事件"},
    ):
        document = log_streams._redacted_log_event(
            "backend", json.dumps(payload), docker_timestamp=_DOCKER_TIMESTAMP,
            release_id=_LOG_RELEASE_ID, trace_id=None,
        )
        assert document is not None
        events.append(document)
    output = io.StringIO()
    spec = next(item for item in cli_commands.COMMAND_SPECS if item.name == "logs")
    assert deployment_cli._write_stream_result(
        CliStreamResult(LOG_EVENT_SCHEMA, events, display_timezone="Asia/Shanghai"),
        spec=spec, operator_mode=True, stream=output,
    ) == 0

    lines = output.getvalue().splitlines()
    assert len(lines) == 2
    context_text = json.dumps(context, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    suffix = f" {summary}" if summary else ""
    assert lines[0].endswith(f"结果=success{suffix} context={context_text} 运行事件")
    assert lines[1].endswith("链路=trc_next 后续事件")


def test_human_log_event_keeps_complete_context_and_exception() -> None:
    """人工投影附带完整紧凑 context、异常类型、消息与 traceback。"""

    line = presentation.format_human_log_event(
        {
            "schema": LOG_EVENT_SCHEMA,
            "release_id": _LOG_RELEASE_ID,
            "service": "backend",
            "docker_timestamp": _DOCKER_TIMESTAMP,
            "event": {
                "event_name": "internal.failure",
                "trace_id": "trc_exception",
                "operation_id": "op_exception",
                "status": "failed",
                "context": {"url": "https://provider.invalid/v1", "object_id": "obj_42"},
                "exception": {
                    "exception_type": "builtins.RuntimeError",
                    "message": "provider failed",
                    "traceback": "Traceback (most recent call last):\n  File C:/app/provider.py, line 17\n",
                },
                "message": "运行失败",
            },
            "truncated": False,
        },
        display_timezone="Asia/Shanghai",
    )

    assert 'context={"object_id":"obj_42","url":"https://provider.invalid/v1"}' in line
    assert '"exception_type":"builtins.RuntimeError"' in line
    assert "C:/app/provider.py" in line
