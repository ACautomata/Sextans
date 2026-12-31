import re
from datetime import UTC, datetime
from uuid import uuid5

from application.events.model import EventInput
from application.session.model import Message, SessionNotWritable
from django.conf import settings
from django.db import transaction
from rest_framework.response import Response

from adapter.db.event_repository import DjangoEventRepository
from adapter.db.repositories import DjangoSessionRepository
from adapter.db.session.models import GOAL_TERMINAL, Goal
from adapter.db.session.models import Message as StoredMessage
from adapter.web.goals import GoalAccess, GoalControlView, GoalsView
from adapter.web.serializers import ApiSerializer


class GoalMessages:
    """Only authenticated, standalone user instructions can change the goal."""

    def __init__(self, request):
        self.request = request

    instructions = (
        ("start", re.compile(r"(?:设置|创建|开启|启动)(?:一个)?自主目标(?:为|[：: ])(.*)")),
        ("start", re.compile(r"(?:把|将)(.+?)(?:设置为|设为|作为)(?:我的)?自主目标")),
        ("revise", re.compile(r"(?:把|将)?(?:当前)?自主目标(?:修改为|改为|调整为)(.*)")),
        ("revise", re.compile(r"(?:修改|修订|调整)(?:当前)?自主目标(?:为|[：: ])(.*)")),
        ("pause", re.compile(r"暂停(?:当前)?自主目标")),
        ("resume", re.compile(r"(?:恢复|继续)(?:当前)?自主目标")),
        ("cancel", re.compile(r"(?:取消|终止)(?:当前)?自主目标")),
    )

    @classmethod
    def parse(cls, text):
        text = text.removeprefix("请").removeprefix("帮我").rstrip("。！!")
        if re.search(r"是什么意思|是什么|有何作用|有什么用|怎么设置|有什么区别", text):
            return None
        for action, pattern in cls.instructions:
            if found := pattern.fullmatch(text):
                objective = found[1].lstrip("：: ").strip() if found.groups() else ""
                if re.search(r"[？?]|[吗呢吧]$|是否|要不要|也许|可能要|试试看", text) or (
                    found.groups() and not 0 < len(objective) <= 10000
                ):
                    return "clarify", ""
                return action, objective
        if re.fullmatch(
            r"(?:想|考虑|能否|可以|要不要|是否|我想)?"
            r"(?:设置|创建|修改|启动|暂停|恢复|取消)自主目标.*",
            text,
        ):
            return "clarify", ""
        return None

    def handle(self, session_id, content, key):
        # Preserve normal input validation and access ordering for ordinary conversation.
        if isinstance(content, list):
            if len(content) != 1 or not isinstance(content[0], dict):
                return None
            text = content[0].get("text")
        else:
            text = content
        if not isinstance(text, str) or not (intent := self.parse(text.strip())):
            return None
        blocks = Message.normalize_content(
            content, max_text_length=settings.MAX_MESSAGE_CONTENT_LENGTH
        )
        return self.record(session_id, blocks, key, intent)

    @transaction.atomic(using="session")
    def record(self, session_id, blocks, key, intent):
        session = GoalAccess(self.request).lock(session_id)
        event_id = f"user:{session.id}:{key}"
        scope = dict(tenant_id=session.tenant_id, session_id=session.id)
        messages = StoredMessage.objects.filter(**scope)
        previous = messages.filter(event_id=event_id).first()
        reply_id = f"goal-reply:{session.id}:{key}"
        repository = DjangoSessionRepository()
        if previous:
            reply = messages.filter(event_id=reply_id).first()
            if previous.content != blocks or not reply:
                raise SessionNotWritable("同一请求不能修改消息")
            message = previous
        else:
            goal = (
                Goal.objects.select_for_update()
                .filter(**scope)
                .exclude(status__in=GOAL_TERMINAL)
                .first()
            )
            notice = self.apply(session, goal, key, *intent)
            message = repository.append_message(
                **scope,
                role="user",
                content=blocks,
                now=datetime.now(UTC),
                event_id=event_id,
            )
            reply = repository.append_message(
                **scope,
                role="assistant",
                content=Message.normalize_content(notice),
                now=datetime.now(UTC),
                event_id=reply_id,
            )
        return Response(
            {
                "message": ApiSerializer.message(message),
                "goal_reply": ApiSerializer.message(reply),
                "run_id": f"queued-{key}",
            },
            status=202,
        )

    def apply(self, session, goal, key, action, objective):
        if action == "clarify":
            return (
                "是否要操作自主目标？请明确说“设置自主目标：具体要求”或“把自主目标改为：新要求”。"
            )
        if action == "start":
            if goal:
                return "已有自主目标。要修订吗？请明确说“把自主目标改为：新要求”。"
            GoalsView.create(
                session,
                {
                    "objective": objective,
                    "request_id": uuid5(session.id, key),
                },
            )
            return "已设置自主目标。"
        if not goal:
            return "当前没有自主目标。请明确说“设置自主目标：具体要求”。"
        if action != "revise":
            if action == "resume" and goal.status == "blocked":
                return "请先补充缺失条件，再点击恢复目标。"
            GoalControlView(action=action).control(session, goal, {}, self.request.request_id)
            return {
                "paused": "自主目标已暂停。",
                "running": "自主目标执行中。",
                "cancelled": "自主目标已取消。",
                "waiting": "自主目标仍在等待。",
                "blocked": "自主目标仍有阻塞。",
            }[goal.status]
        goal.previous_objectives.append(goal.objective)
        goal.objective = objective
        goal.revision += 1
        goal.safety = {}
        goal.save(
            update_fields=["safety", "objective", "previous_objectives", "revision", "updated_at"]
        )
        if goal.status == "running":
            DjangoEventRepository().receive(
                EventInput(
                    research_task_id=session.id,
                    actor_kind="user",
                    actor_id=str(session.user_id),
                    type="goal.started",
                    event_id=f"goal-revision:{goal.id}:{goal.revision}",
                    correlation_id=str(goal.id),
                    payload={"goal_id": str(goal.id), "generation": goal.generation},
                )
            )
        return f"自主目标已更新至第 {goal.revision} 版，下次执行时生效。"
