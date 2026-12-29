from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import timedelta
from typing import Any, Protocol

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from sextans.contracts import INTERFACE_TOOL_NAME, ActorKind

from runtime.app.review.model import (
    ReviewContext,
    ReviewRequest,
    RuleEvaluation,
    RuleViolation,
)
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.registry import SkillRegistry


class ReviewRule(Protocol):
    def check(self, request: ReviewRequest, context: ReviewContext) -> RuleViolation | None: ...


class CapabilityWhitelistRule:
    """Tool must be bound to one of the session's active capabilities."""

    def __init__(self, skills: SkillRegistry) -> None:
        self._skills = skills

    MEMORY_TOOLS = frozenset(
        {
            "memory_hot_note_read",
            "memory_hot_note_update",
            "memory_hot_note_history",
            "memory_index_create",
            "memory_index_revise",
            "memory_index_query",
            "memory_index_ignore",
            "memory_raw_record_read",
            "memory_archive_search",
            "memory_archive_read",
            "memory_archive_window",
            "memory_archive_query",
        }
    )

    def check(self, request: ReviewRequest, context: ReviewContext) -> RuleViolation | None:
        if context.allowed_tools is not None:
            if request.tool_name in {*context.allowed_tools, "suggest_teammate"}:
                return None
            return RuleViolation(
                rule="teammate_tool_scope",
                code="TOOL_NOT_IN_ASSIGNED_SCOPE",
                message="该工具不在协作者被授权的子集内",
            )
        if (
            request.tool_name in self.MEMORY_TOOLS
            or request.tool_name in {"create_teammate", "get_teammate", "suggest_teammate",
                "create_team_task", "update_team_task", "send_team_message", "list_team_tasks",
                INTERFACE_TOOL_NAME}
        ) and ActorKind.is_main_assistant(context.actor_kind):
            return None
        if not context.active_skills:
            return RuleViolation(
                rule="capability_whitelist",
                code="NO_ACTIVE_CAPABILITY",
                message="当前会话尚未启用可执行该查询的能力",
            )
        if request.tool_name not in self._skills.tools_for(context.active_skills):
            return RuleViolation(
                rule="capability_whitelist",
                code="TOOL_NOT_IN_ACTIVE_CAPABILITY",
                message="该查询不在当前已启用能力允许的范围内",
            )
        return None


class ArgumentSchemaRule:
    """Arguments must match the tool's declared JSON Schema."""

    def __init__(self, catalog: ToolCatalog) -> None:
        self._catalog = catalog

    def check(self, request: ReviewRequest, context: ReviewContext) -> RuleViolation | None:
        schema = self._catalog.schema_for(request.tool_name)
        if schema is None:
            return RuleViolation(
                rule="argument_schema",
                code="UNKNOWN_TOOL",
                message="未找到该查询的定义",
            )
        try:
            validator = Draft202012Validator(schema)
        except SchemaError:
            return RuleViolation(
                rule="argument_schema",
                code="INVALID_TOOL_SCHEMA",
                message="该查询的参数定义无效",
            )
        errors = sorted(validator.iter_errors(request.args), key=lambda e: list(e.path))
        if not errors:
            return None
        first = errors[0]
        location = ".".join(str(part) for part in first.path) or "参数"
        return RuleViolation(
            rule="argument_schema",
            code="INVALID_ARGUMENTS",
            message=f"查询参数不符合要求：{location} {first.message}",
        )


class DataScopeRule:
    """Arguments must stay inside the caller's tenant and data scope."""

    TENANT_KEYS = ("tenant_id", "target_tenant_id", "owner_tenant_id")
    SCOPE_KEYS = ("data_scope", "scope")

    def check(self, request: ReviewRequest, context: ReviewContext) -> RuleViolation | None:
        if (
            request.tool_name in CapabilityWhitelistRule.MEMORY_TOOLS
            and request.tool_name != "memory_index_ignore"
        ):
            supplied_session = request.args.get("session_id")
            if not supplied_session or str(supplied_session) != context.session_id:
                return RuleViolation(
                    rule="data_scope",
                    code="TASK_SCOPE_VIOLATION",
                    message="记忆工具只能访问当前研发任务",
                )
        tenant_violation = self._scan_tenant(request.args, context.tenant_id)
        if tenant_violation is not None:
            return tenant_violation
        return self._scan_scope(request.args, context)

    def _scan_tenant(self, value: Any, tenant_id: str) -> RuleViolation | None:
        if isinstance(value, dict):
            for key, item in value.items():
                if key in self.TENANT_KEYS and str(item) != tenant_id:
                    return RuleViolation(
                        rule="data_scope",
                        code="TENANT_SCOPE_VIOLATION",
                        message="该查询试图访问其他租户的数据",
                    )
                nested = self._scan_tenant(item, tenant_id)
                if nested is not None:
                    return nested
        elif isinstance(value, list):
            for item in value:
                nested = self._scan_tenant(item, tenant_id)
                if nested is not None:
                    return nested
        return None

    def _scan_scope(self, args: dict[str, Any], context: ReviewContext) -> RuleViolation | None:
        for key in self.SCOPE_KEYS:
            if key in args and str(args[key]) not in context.allowed_data_scopes:
                return RuleViolation(
                    rule="data_scope",
                    code="DATA_SCOPE_VIOLATION",
                    message="该查询超出当前数据范围",
                )
        if context.allowed_corpus_ids is not None:
            corpus_ids = args.get("corpus_ids")
            if isinstance(corpus_ids, list):
                for corpus_id in corpus_ids:
                    if str(corpus_id) not in context.allowed_corpus_ids:
                        return RuleViolation(
                            rule="data_scope",
                            code="DATA_SCOPE_VIOLATION",
                            message="该查询超出当前数据范围",
                        )
        return None


class SensitiveFieldRule:
    """Arguments must not carry credentials or secret material."""

    SENSITIVE_KEYS = frozenset(
        {
            "password",
            "passwd",
            "secret",
            "token",
            "api_key",
            "apikey",
            "authorization",
            "cookie",
            "credential",
            "credentials",
            "private_key",
        }
    )
    VALUE_PATTERNS = (
        re.compile(r"^\s*Bearer\s+\S+", re.IGNORECASE),
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    )

    def check(self, request: ReviewRequest, context: ReviewContext) -> RuleViolation | None:
        if self._contains_sensitive(request.args):
            return RuleViolation(
                rule="sensitive_field",
                code="SENSITIVE_FIELD_DETECTED",
                message="该查询参数包含敏感信息，已拒绝",
            )
        return None

    def _contains_sensitive(self, value: Any) -> bool:
        if isinstance(value, dict):
            for key, item in value.items():
                if str(key).lower() in self.SENSITIVE_KEYS:
                    return True
                if self._contains_sensitive(item):
                    return True
        elif isinstance(value, list):
            return any(self._contains_sensitive(item) for item in value)
        elif isinstance(value, str):
            return any(pattern.search(value) for pattern in self.VALUE_PATTERNS)
        return False


class BashCommandPolicyRule:
    """Rejects high-risk draft Bash patterns targeting host escapes or control sockets."""

    FORBIDDEN_GROUPS = (
        (
            re.compile(r"(?:docker|containerd|crio|podman|buildkitd)\.sock", re.IGNORECASE),
            "草稿试跑命令涉及容器控制套接字访问，存在逃逸风险，已拒绝",
        ),
        (
            re.compile(
                r"/proc/(?:self|[0-9]+)/(?:root|cwd|exe|environ|mem|fd)\b"
                r"|/proc/(?:sys\b|kcore|kmem|kmsg|modules)"
                r"|/sys/(?:kernel|fs|module)"
            ),
            "草稿试跑命令试图访问宿主敏感内核或进程路径，已拒绝",
        ),
        (
            re.compile(
                r"/dev/(?:sd[a-z]|nvme[0-9]|vd[a-z]|hd[a-z]|xvd[a-z]|mapper|disk|md[0-9]"
                r"|dm-[0-9]|kvm|mem\b|kmem|port)"
            ),
            "草稿试跑命令试图访问宿主块设备或虚拟化设备，已拒绝",
        ),
        (
            re.compile(
                r"/host(?:fs)?(?:/|\b)|/rootfs(?:/|\b)|/var/lib/(?:docker|containerd)"
                r"|\b(?:nsenter|unshare)\b|chroot\s+/|mount\s+[^;&|]*--bind"
            ),
            "草稿试跑命令包含宿主目录挂载或命名空间逃逸模式，已拒绝",
        ),
    )

    def check(self, request: ReviewRequest, context: ReviewContext) -> RuleViolation | None:
        if request.tool_name != "Bash":
            return None
        command = request.args.get("command")
        if not isinstance(command, str) or not command.strip():
            return RuleViolation(
                rule="bash_command_policy",
                code="BASH_COMMAND_FORBIDDEN",
                message="草稿试跑命令不能为空，请提供有效的命令内容",
            )
        for pattern, message in self.FORBIDDEN_GROUPS:
            if pattern.search(command):
                return RuleViolation(
                    rule="bash_command_policy",
                    code="BASH_COMMAND_FORBIDDEN",
                    message=message,
                )
        return None


class NumericalPlanReferenceRule:
    """Only allows report submission from a single call citing confirmed formal solves."""

    RULE = "numerical_plan_reference"
    TOOL = "submit_experiment_planning_report"

    def check(self, request: ReviewRequest, context: ReviewContext) -> RuleViolation | None:
        if request.tool_name != self.TOOL:
            return None
        if self._is_parallel(context, request):
            return RuleViolation(
                rule=self.RULE,
                code="NUMERICAL_PLAN_PARALLEL_SOLVE",
                message=(
                    "提交实验规划报告需要引用已完成的正式计算结果，"
                    "请与本轮其他操作分开，在单独一轮提交。"
                ),
            )
        if not context.solve_records_loaded:
            return RuleViolation(
                rule=self.RULE,
                code="NUMERICAL_SOLVE_RECORDS_UNAVAILABLE",
                message="暂时无法核对正式计算记录，本次提交已被拦截，请稍后重试。",
            )
        if not context.confirmed_solve_runs:
            return RuleViolation(
                rule=self.RULE,
                code="NUMERICAL_SOLVE_REQUIRED",
                message=(
                    "还没有已完成的正式数值计算结果；"
                    "草稿试跑不能作为正式依据，请先完成正式数值计算。"
                ),
            )
        run_refs = self._run_refs(request.args)
        if not run_refs:
            return RuleViolation(
                rule=self.RULE,
                code="NUMERICAL_PLAN_REFERENCE_EMPTY",
                message="请提供至少一条正式计算引用。",
            )
        for ref in run_refs:
            tool_call_id = (
                ref.get("tool_call_id") if isinstance(ref, Mapping) else None
            )
            if tool_call_id is not None and str(tool_call_id) in (
                context.in_flight_solve_tool_call_ids
            ):
                return RuleViolation(
                    rule=self.RULE,
                    code="CITED_RUN_STILL_RUNNING",
                    message="引用的正式计算仍在后台运行，请等待系统通知计算完成后再提交报告。",
                )
        confirmed_by_id = {
            str(row["tool_call_id"]): row
            for row in context.confirmed_solve_runs
            if isinstance(row, Mapping) and row.get("tool_call_id") is not None
        }
        for ref in run_refs:
            tool_call_id = (
                ref.get("tool_call_id") if isinstance(ref, Mapping) else None
            )
            if not tool_call_id or str(tool_call_id) not in confirmed_by_id:
                return RuleViolation(
                    rule=self.RULE,
                    code="CITED_RUN_NOT_SUCCEEDED",
                    message=(
                        "引用的记录不是本会话已完成的正式数值计算"
                        "（草稿试跑、跨会话、未完成或失败记录均不计入），请重新核对引用。"
                    ),
                )
        for ref in run_refs:
            row = confirmed_by_id[str(ref["tool_call_id"])]
            if str(ref.get("run_id") or "") != str(row.get("run_id") or ""):
                return RuleViolation(
                    rule=self.RULE,
                    code="CITED_RUN_ID_MISMATCH",
                    message="引用的运行编号与该次正式计算实际产出的编号不一致。",
                )
        return None

    def _run_refs(self, args: Mapping[str, Any]) -> list[Any]:
        direct = args.get("run_refs")
        if not isinstance(direct, list):
            report = args.get("report")
            direct = report.get("run_refs") if isinstance(report, Mapping) else None
        return direct if isinstance(direct, list) else []

    def _is_parallel(self, context: ReviewContext, request: ReviewRequest) -> bool:
        if len(context.batch_tool_calls) > 1:
            return True
        if context.batch_tool_calls:
            only = context.batch_tool_calls[0]
            if isinstance(only, Mapping):
                other_id = only.get("tool_call_id") or only.get("id")
                if other_id and str(other_id) != request.tool_call_id:
                    return True
                other_tool = only.get("tool_name") or only.get("name")
                if other_tool and other_tool != request.tool_name:
                    return True
        return False


class NumericalTeamTaskCompletionRule:
    """Checks formal solve or verified report evidence for numerical team tasks."""

    RULE = "numerical_team_task_completion"
    TOOL = "update_team_task"

    def check(self, request: ReviewRequest, context: ReviewContext) -> RuleViolation | None:
        if request.tool_name != self.TOOL or request.args.get("status") != "completed":
            return None
        if not context.team_tasks_loaded:
            return self._scope_unavailable()
        task_id = request.args.get("task_id")
        task = self._find_task(context.team_tasks, task_id)
        if task is None or task.get("requires_numerical") is not True:
            return None
        if not context.solve_records_loaded:
            return self._scope_unavailable()
        refs = self._merged_refs(request.args, task)
        if not refs:
            return RuleViolation(
                rule=self.RULE,
                code="NUMERICAL_TASK_EVIDENCE_REQUIRED",
                message=(
                    "完成该数值类团队任务需要附上正式计算标识或已核验的实验规划报告标识，"
                    "当前未提供证据。"
                ),
            )
        if not (refs & self._valid_evidence(context)):
            return RuleViolation(
                rule=self.RULE,
                code="NUMERICAL_TASK_EVIDENCE_INVALID",
                message=(
                    "所附标识不属于本会话已完成的正式数值计算或本租户已核验的实验规划报告，"
                    "草稿试跑与未核验标识不予采信。"
                ),
            )
        return None

    def _scope_unavailable(self) -> RuleViolation:
        return RuleViolation(
            rule=self.RULE,
            code="NUMERICAL_TASK_SCOPE_UNAVAILABLE",
            message="暂时无法核对团队任务或正式计算记录，本次完成操作已被拦截，请稍后重试。",
        )

    def _find_task(
        self, tasks: tuple[Mapping[str, Any], ...], task_id: Any
    ) -> Mapping[str, Any] | None:
        if task_id is None or str(task_id) == "":
            return None
        for item in tasks:
            if not isinstance(item, Mapping):
                continue
            candidate = item.get("id") or item.get("task_id")
            if candidate is not None and str(candidate) == str(task_id):
                return item
        return None

    def _merged_refs(
        self, args: Mapping[str, Any], task: Mapping[str, Any]
    ) -> set[str]:
        incoming = args.get("record_refs")
        existing = task.get("record_refs")
        incoming_items = incoming if isinstance(incoming, list) else []
        existing_items = existing if isinstance(existing, list) else []
        return {
            str(item)
            for item in (*existing_items, *incoming_items)
            if item is not None and str(item) != ""
        }

    def _valid_evidence(self, context: ReviewContext) -> set[str]:
        valid: set[str] = {str(item) for item in context.verified_planning_report_ids}
        for row in context.confirmed_solve_runs:
            if not isinstance(row, Mapping):
                continue
            for key in ("tool_call_id", "run_id"):
                value = row.get(key)
                if value is not None and str(value) != "":
                    valid.add(str(value))
        return valid


class CallRateRule:
    """Sliding-window cap on tool calls per session."""

    def check(self, request: ReviewRequest, context: ReviewContext) -> RuleViolation | None:
        window_start = context.now - timedelta(seconds=context.window_seconds)
        recent = [t for t in context.recent_call_times if t > window_start]
        if len(recent) >= context.max_calls_per_window:
            return RuleViolation(
                rule="call_rate",
                code="RATE_LIMIT_EXCEEDED",
                message="查询过于频繁，请稍后再试",
                retryable=True,
            )
        return None


class TeammateToolBudgetRule:
    """Caps real side-effecting calls for one independently executing teammate."""

    def check(self, request: ReviewRequest, context: ReviewContext) -> RuleViolation | None:
        if not ActorKind.is_teammate(context.actor_kind) or context.max_tool_calls is None:
            return None
        if len(context.recent_call_times) < context.max_tool_calls:
            return None
        return RuleViolation(
            rule="teammate_tool_budget",
            code="TOOL_CALL_BUDGET_EXCEEDED",
            message="协作者已达到本次任务的工具调用预算",
        )


class DeterministicReviewRules:
    """Runs every deterministic rule and collects all violations."""

    def __init__(self, rules: Sequence[ReviewRule]) -> None:
        self._rules = tuple(rules)

    @classmethod
    def default(
        cls,
        skills: SkillRegistry,
        catalog: ToolCatalog,
        *,
        max_calls_per_window: int = 30,
        window_seconds: int = 60,
    ) -> DeterministicReviewRules:
        return cls(
            [
                TeammateToolBudgetRule(),
                CapabilityWhitelistRule(skills),
                ArgumentSchemaRule(catalog),
                DataScopeRule(),
                SensitiveFieldRule(),
                BashCommandPolicyRule(),
                NumericalPlanReferenceRule(),
                NumericalTeamTaskCompletionRule(),
                CallRateRule(),
            ]
        )

    def evaluate(self, request: ReviewRequest, context: ReviewContext) -> RuleEvaluation:
        violations: list[RuleViolation] = []
        for rule in self._rules:
            violation = rule.check(request, context)
            if violation is not None:
                violations.append(violation)
        return RuleEvaluation(violations=tuple(violations))
