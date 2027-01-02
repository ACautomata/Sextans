import hashlib
import json
import unicodedata

from application import clock
from django.conf import settings
from sextans.contracts import ErrorCode
from sextans.contracts.goals import GOAL_TOOLS

from adapter.db.session.models import Artifact, Goal, TaskEvent, ToolCall


class GoalSafety:
    """Evaluate an autonomous round under the lock that released its session lease."""

    def __init__(self, session, run_id, events):
        self.events = events
        self.session = session
        self.run_id = run_id

    def finish(self, *, failure=None, waits=None):
        row = self.events.outbox_for_run(self.run_id)
        if not row or row.task_id != self.session.id:
            return
        request = row.payload["request"]
        bound = request.get("goal")
        if not bound or bound["status"] != "running" or request.get("message"):
            return
        goal = (
            Goal.objects.select_for_update()
            .filter(
                session_id=self.session.id,
                tenant_id=self.session.tenant_id,
                id=bound["id"],
                status="running",
                generation=bound["generation"],
                revision=row.payload.get("model_revision", bound["revision"]),
            )
            .first()
        )
        if not goal:
            return
        if failure:
            self.fail(goal, failure)
            goal.save(update_fields=["safety", "updated_at"])
            return
        if goal.safety.pop("retry_at", None):
            goal.safety.pop("notice", None)
            goal.safety.pop("retries", None)
        grounded = goal.safety.pop("grounded_run", None) == self.run_id
        repeated = self.repeated_wait(goal, waits) if waits else False
        if self.new_evidence(goal, row.created_at, request) or grounded:
            goal.safety.pop("notice", None)
            goal.safety["stalled"] = 0
            goal.save(update_fields=["safety", "updated_at"])
            return
        if waits is not None and not repeated:
            goal.save(update_fields=["safety", "updated_at"])
            return
        count = goal.safety.get("stalled", 0) + 1
        goal.safety["stalled"] = count
        warn = settings.GOAL_WARN_AFTER
        if count >= warn + settings.GOAL_PAUSE_AFTER_WARNING:
            goal.safety["notice"] = (
                f"连续 {count} 轮没有新证据或结论，目标已暂停。请调整策略后恢复。"
            )
            self.events.halt_goal(goal, "paused")
        elif count == warn:
            goal.safety["notice"] = f"连续 {count} 轮没有新证据或结论，请调整策略。"
        goal.save(update_fields=["safety", "updated_at"])

    def repeated_wait(self, goal, waits):
        started = TaskEvent.objects.filter(
            task_id=goal.session_id, tenant_id=goal.tenant_id,
            event_type="mcp.operation.started", payload__run_id=self.run_id,
            payload__operation_id__in=waits,
        )
        calls = ToolCall.objects.filter(
            session_id=goal.session_id, tenant_id=goal.tenant_id,
            tool_call_id__in=[event.payload.get("tool_call_id") for event in started],
        )
        keys = {self.fingerprint("wait", call.tool_name, call.input) for call in calls}
        seen = set(goal.safety.get("seen", []))
        goal.safety["seen"] = sorted(seen | keys)
        return bool(keys) and keys <= seen

    @classmethod
    def record_conclusion(cls, goal, run_id, progress):
        key = cls.fingerprint("conclusion", progress)
        seen = goal.safety.setdefault("seen", [])
        if key not in seen:
            seen.append(key)
            goal.safety["grounded_run"] = run_id
            goal.save(update_fields=["safety", "updated_at"])

    @classmethod
    def normalize(cls, value):
        if isinstance(value, str):
            return " ".join(unicodedata.normalize("NFKC", value).split())
        if isinstance(value, list):
            return [cls.normalize(item) for item in value]
        if isinstance(value, dict):
            return {
                key: cls.normalize(item)
                for key, item in value.items()
                if key not in {"request_id", "tool_call_id", "duration_ms", "timestamp", "run_id"}
            }
        return value

    @classmethod
    def fingerprint(cls, *values):
        data = json.dumps(cls.normalize(list(values)), sort_keys=True)
        return hashlib.sha256(data.encode()).hexdigest()

    @classmethod
    def new_evidence(cls, goal, since, request):
        scope = dict(session_id=goal.session_id, tenant_id=goal.tenant_id, created_at__gte=since)
        seen = set(goal.safety.get("seen", []))
        evidence = {
            cls.fingerprint(item.artifact_type, item.payload)
            for item in Artifact.objects.filter(**scope)
        }
        for call in ToolCall.objects.filter(**scope, status="success").exclude(
            tool_name__in=GOAL_TOOLS
        ):
            if call.output and not (isinstance(call.output, dict) and call.output.get("error")):
                evidence.add(cls.fingerprint(call.tool_name, call.input, call.output))
        for wake in request.get("wakeups", []):
            if wake.get("output") and not wake.get("error"):
                evidence.add(cls.fingerprint(wake.get("tool_name"), wake["output"]))
        goal.safety["seen"] = sorted(seen | evidence)
        return bool(evidence - seen)

    def fail(self, goal, failure):
        retries = goal.safety.get("retries", 0)
        if failure not in {
            ErrorCode.TIMEOUT,
            ErrorCode.UPSTREAM_UNAVAILABLE,
            ErrorCode.RATE_LIMITED,
            ErrorCode.RUNTIME_CAPACITY_EXCEEDED,
        }:
            goal.safety["notice"] = f"运行失败（{failure}），目标已暂停，请检查后恢复。"
        elif retries >= settings.GOAL_RETRY_LIMIT:
            goal.safety["notice"] = f"运行失败（{failure}），已耗尽 {retries} 次重试，目标已暂停。"
        else:
            delay = min(300, settings.GOAL_RETRY_SECONDS * 2 ** min(retries, 10))
            goal.safety.update(
                retries=retries + 1,
                retry_at=clock.CLOCK.timestamp() + delay,
                notice=f"运行失败（{failure}），{delay} 秒后第 {retries + 1} 次重试。",
            )
            return
        goal.safety.pop("retry_at", None)
        goal.safety.pop("retries", None)
        self.events.halt_goal(goal, "paused")
