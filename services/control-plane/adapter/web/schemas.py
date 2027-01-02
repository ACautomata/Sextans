from __future__ import annotations

from rest_framework import serializers
from sextans.contracts import ErrorCode


class ErrorResponseSerializer(serializers.Serializer):
    code = serializers.ChoiceField(choices=[code.value for code in ErrorCode])
    message = serializers.CharField()
    request_id = serializers.CharField(allow_null=True, required=False)
    details = serializers.DictField(allow_null=True, required=False)


class UserSerializer(serializers.Serializer):
    id = serializers.CharField()
    tenant_id = serializers.CharField()
    username = serializers.CharField()
    display_name = serializers.CharField(allow_null=True)
    role = serializers.ChoiceField(choices=["member", "viewer"])


class AdminSerializer(serializers.Serializer):
    id = serializers.CharField()
    username = serializers.CharField()
    email = serializers.CharField(allow_null=True)
    display_name = serializers.CharField(allow_null=True)


class AdminEnvelopeSerializer(serializers.Serializer):
    admin = AdminSerializer()


class AdminMeEnvelopeSerializer(serializers.Serializer):
    admin = AdminSerializer(allow_null=True)


class AdminLoginRequestSerializer(serializers.Serializer):
    username = serializers.CharField()
    password = serializers.CharField()


class AdminBootstrapStatusSerializer(serializers.Serializer):
    initialized = serializers.BooleanField()


class AdminBootstrapRequestSerializer(serializers.Serializer):
    setup_token = serializers.CharField()
    username = serializers.CharField()
    password = serializers.CharField()
    email = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    display_name = serializers.CharField(required=False, allow_null=True, allow_blank=True)


class AdminBootstrapEnvelopeSerializer(serializers.Serializer):
    admin = AdminSerializer()


class AdminTenantSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    slug = serializers.CharField()


class AdminTenantsEnvelopeSerializer(serializers.Serializer):
    tenants = AdminTenantSerializer(many=True)


class AdminCorpusSerializer(serializers.Serializer):
    corpus_id = serializers.CharField()
    name = serializers.CharField()
    source_type = serializers.ChoiceField(
        choices=["literature", "patent", "internal_report"]
    )
    visibility = serializers.ChoiceField(choices=["tenant", "restricted"])
    allowed_roles = serializers.ListField(child=serializers.CharField())
    document_count = serializers.IntegerField()


class AdminCorporaEnvelopeSerializer(serializers.Serializer):
    corpora = AdminCorpusSerializer(many=True)


class AdminDocumentSerializer(serializers.Serializer):
    document_id = serializers.CharField()
    corpus_id = serializers.CharField()
    title = serializers.CharField()
    filename = serializers.CharField()
    archive_path = serializers.CharField(allow_null=True)
    archive_filename = serializers.CharField(allow_null=True)
    status = serializers.ChoiceField(
        choices=["pending", "parsed", "indexed", "failed", "archived"]
    )
    error = serializers.CharField(allow_null=True)
    version = serializers.IntegerField()
    created_at = serializers.DateTimeField(allow_null=True)
    updated_at = serializers.DateTimeField(allow_null=True)


class AdminDocumentsEnvelopeSerializer(serializers.Serializer):
    documents = AdminDocumentSerializer(many=True)


class AdminDocumentEnvelopeSerializer(serializers.Serializer):
    document = AdminDocumentSerializer()


class AdminDocumentActionRequestSerializer(serializers.Serializer):
    tenant_id = serializers.UUIDField()


class AdminIngestedDocumentSerializer(serializers.Serializer):
    document_id = serializers.CharField()
    title = serializers.CharField()
    filename = serializers.CharField()
    status = serializers.ChoiceField(choices=["pending", "skipped"])
    reason = serializers.CharField(allow_null=True)
    version = serializers.IntegerField()


class AdminArchiveSkipSerializer(serializers.Serializer):
    path = serializers.CharField()
    filename = serializers.CharField()
    reason = serializers.CharField()


class AdminArchiveSummarySerializer(serializers.Serializer):
    filename = serializers.CharField()
    kind = serializers.ChoiceField(choices=["zip", "tar.gz"])


class AdminIngestionRequestSerializer(serializers.Serializer):
    tenant_id = serializers.UUIDField()
    corpus_id = serializers.UUIDField(required=False, allow_null=True)
    corpus_name = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    visibility = serializers.ChoiceField(
        choices=["tenant", "restricted"], required=False, default="tenant"
    )
    allowed_roles = serializers.ListField(
        child=serializers.CharField(), required=False
    )
    title = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    title_overrides = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        help_text="标题覆盖：JSON 对象字符串，键为包内相对路径，值为文档标题。",
    )
    file = serializers.FileField()


class AdminIngestionEnvelopeSerializer(serializers.Serializer):
    corpus = AdminCorpusSerializer()
    documents = AdminIngestedDocumentSerializer(many=True)
    skipped = AdminArchiveSkipSerializer(many=True)
    archive = AdminArchiveSummarySerializer(allow_null=True)


class ResearchTaskEventRequestSerializer(serializers.Serializer):
    schema_version = serializers.CharField()
    event_id = serializers.CharField()
    research_task_id = serializers.UUIDField()
    actor = serializers.DictField()
    sequence = serializers.IntegerField(required=False, min_value=1)
    causal_id = serializers.CharField(required=False, allow_null=True)
    correlation_id = serializers.CharField()
    occurred_at = serializers.DateTimeField()
    type = serializers.CharField()
    payload = serializers.DictField()


class SessionSerializer(serializers.Serializer):
    id = serializers.CharField()
    tenant_id = serializers.CharField()
    user_id = serializers.CharField()
    kind = serializers.ChoiceField(choices=["research_task"])
    history_completeness = serializers.ChoiceField(choices=["complete", "not_declared"])
    title = serializers.CharField(allow_null=True)
    status = serializers.ChoiceField(
        choices=["initializing", "initializing_failed", "active", "archived"]
    )
    review_mode = serializers.ChoiceField(choices=["auto", "manual"])
    run_state = serializers.ChoiceField(
        choices=[
            "idle",
            "running",
            "interrupted",
            "waiting",
            "cancelled",
            "archive_failed",
        ]
    )
    active_run_id = serializers.CharField(allow_null=True)
    last_event_id = serializers.CharField(allow_null=True)
    depth = serializers.IntegerField()
    parent_session_id = serializers.CharField(allow_null=True)
    read_only = serializers.BooleanField()
    created_at = serializers.DateTimeField()
    updated_at = serializers.DateTimeField()
    last_message_at = serializers.DateTimeField(allow_null=True)


class ContentBlockSerializer(serializers.Serializer):
    type = serializers.CharField()
    text = serializers.CharField()


class MessageSerializer(serializers.Serializer):
    id = serializers.CharField()
    session_id = serializers.CharField()
    seq = serializers.IntegerField()
    role = serializers.ChoiceField(choices=["user", "assistant", "tool", "system"])
    content = ContentBlockSerializer(many=True)
    artifact_refs = serializers.ListField(child=serializers.CharField())
    skill_activations = serializers.ListField(child=serializers.DictField())
    status = serializers.ChoiceField(choices=["completed", "cancelled"])
    event_id = serializers.CharField(allow_null=True)
    created_at = serializers.DateTimeField()


class ArtifactSerializer(serializers.Serializer):
    id = serializers.CharField()
    tenant_id = serializers.CharField()
    session_id = serializers.CharField()
    artifact_type = serializers.ChoiceField(
        choices=[
            "molecule_candidates",
            "formulation_candidates",
            "evidence_list",
            "experiment_plan",
            "experiment_planning_report",
        ]
    )
    title = serializers.CharField()
    summary = serializers.CharField()
    payload = serializers.DictField()
    object_key = serializers.CharField(allow_null=True)
    status = serializers.ChoiceField(choices=["pending_review", "approved", "rejected"])
    validation_state = serializers.ChoiceField(
        choices=["verified", "failed", "indeterminate", "unverified"]
    )
    validation_report = serializers.DictField(allow_null=True)
    created_at = serializers.DateTimeField()
    updated_at = serializers.DateTimeField(allow_null=True)
    refs = serializers.ListField(child=serializers.CharField())
    revision = serializers.IntegerField()
    supersedes_artifact_id = serializers.CharField(allow_null=True)


class ArtifactExportSerializer(serializers.Serializer):
    artifact_id = serializers.CharField()
    format = serializers.ChoiceField(choices=["docx", "pdf"])
    object_key = serializers.CharField()
    filename = serializers.CharField()
    content_type = serializers.CharField()
    size = serializers.IntegerField()


class AuditEntrySerializer(serializers.Serializer):
    id = serializers.CharField()
    tenant_id = serializers.CharField()
    actor_id = serializers.CharField(allow_null=True)
    action = serializers.CharField()
    resource_type = serializers.CharField(allow_null=True)
    resource_id = serializers.CharField(allow_null=True)
    outcome = serializers.ChoiceField(choices=["success", "denied", "error"])
    request_id = serializers.CharField(allow_null=True)
    ip = serializers.CharField(allow_null=True)
    user_agent = serializers.CharField(allow_null=True)
    detail = serializers.DictField()
    created_at = serializers.DateTimeField()


class LineageNodeSerializer(serializers.Serializer):
    id = serializers.CharField()
    tenant_id = serializers.CharField()
    user_id = serializers.CharField()
    kind = serializers.ChoiceField(choices=["research_task"])
    history_completeness = serializers.ChoiceField(choices=["complete", "not_declared"])
    title = serializers.CharField(allow_null=True)
    status = serializers.ChoiceField(
        choices=["initializing", "initializing_failed", "active", "archived"]
    )
    depth = serializers.IntegerField()
    parent_session_id = serializers.CharField(allow_null=True)
    read_only = serializers.BooleanField()
    children = serializers.ListField(child=serializers.DictField())


class AuthMeEnvelopeSerializer(serializers.Serializer):
    user = UserSerializer(allow_null=True)


class LoginRequestSerializer(serializers.Serializer):
    username = serializers.CharField()
    password = serializers.CharField()


class LoginEnvelopeSerializer(serializers.Serializer):
    user = UserSerializer()


class SessionEnvelopeSerializer(serializers.Serializer):
    session = SessionSerializer()


class SessionsEnvelopeSerializer(serializers.Serializer):
    sessions = SessionSerializer(many=True)


class LineageEnvelopeSerializer(serializers.Serializer):
    roots = LineageNodeSerializer(many=True)


class MessageEnvelopeSerializer(serializers.Serializer):
    goal_reply = MessageSerializer(required=False)
    message = MessageSerializer()
    run_id = serializers.CharField()


class MessagesEnvelopeSerializer(serializers.Serializer):
    messages = MessageSerializer(many=True)


class ArtifactEnvelopeSerializer(serializers.Serializer):
    artifact = ArtifactSerializer()


class ArtifactsEnvelopeSerializer(serializers.Serializer):
    artifacts = ArtifactSerializer(many=True)


class ArtifactExportEnvelopeSerializer(serializers.Serializer):
    artifact = ArtifactSerializer()
    export = ArtifactExportSerializer()


class AuditEntriesEnvelopeSerializer(serializers.Serializer):
    entries = AuditEntrySerializer(many=True)


class RunIdEnvelopeSerializer(serializers.Serializer):
    run_id = serializers.CharField()


class CancelledEnvelopeSerializer(serializers.Serializer):
    cancelled = serializers.BooleanField()


class HealthSerializer(serializers.Serializer):
    status = serializers.CharField()
    checks = serializers.DictField(child=serializers.CharField())


class CreateSessionRequestSerializer(serializers.Serializer):
    title = serializers.CharField(required=False, allow_null=True)


class SendMessageRequestSerializer(serializers.Serializer):
    content = serializers.JSONField()


class ReviewModeRequestSerializer(serializers.Serializer):
    mode = serializers.ChoiceField(choices=["auto", "manual"])


class ManualCompactRequestSerializer(serializers.Serializer):
    focus = serializers.CharField(
        required=False, allow_null=True, allow_blank=True, max_length=2000
    )
    teammate_id = serializers.UUIDField(required=False, allow_null=True)


class ManualCompactResponseSerializer(serializers.Serializer):
    compacted = serializers.BooleanField()
    projection_id = serializers.UUIDField(allow_null=True)
    content_hash = serializers.CharField(allow_null=True)
    from_seq = serializers.IntegerField(allow_null=True)
    to_seq = serializers.IntegerField(allow_null=True)
    tail_start_message_id = serializers.CharField(allow_null=True)
    trigger_source = serializers.ChoiceField(choices=["manual"])
    focus = serializers.CharField(allow_null=True)
    thread_id = serializers.CharField()
    actor_kind = serializers.CharField()
    actor_id = serializers.CharField()
    fallback_view = serializers.CharField(allow_null=True)
    algorithm_version = serializers.CharField(allow_null=True)


class InterruptResumeRequestSerializer(serializers.Serializer):
    action = serializers.ChoiceField(choices=["confirm", "edit", "reject"])
    args = serializers.DictField(required=False, allow_null=True)
    edits = serializers.DictField(
        child=serializers.DictField(), required=False, allow_null=True
    )
    expected_version = serializers.IntegerField(required=False, min_value=1)


class ArtifactDecisionRequestSerializer(serializers.Serializer):
    action = serializers.ChoiceField(choices=["confirm", "edit", "reject"])
    payload = serializers.DictField(required=False, allow_null=True)


class ArtifactExportRequestSerializer(serializers.Serializer):
    format = serializers.ChoiceField(choices=["docx", "pdf"])


class RawArchiveRecordSerializer(serializers.Serializer):
    id = serializers.CharField()
    tenant_id = serializers.CharField()
    session_id = serializers.CharField()
    user_id = serializers.CharField()
    run_id = serializers.CharField()
    sequence = serializers.IntegerField()
    actor_kind = serializers.CharField()
    actor_id = serializers.CharField()
    role = serializers.CharField()
    kind = serializers.CharField()
    payload = serializers.JSONField(allow_null=True)
    payload_text = serializers.CharField()
    sha256 = serializers.CharField()
    source = serializers.ChoiceField(
        choices=["raw_runtime", "historical_checkpoint", "historical_message"]
    )
    integrity = serializers.ChoiceField(choices=["complete", "limited"])
    integrity_verified = serializers.BooleanField()
    history_completeness = serializers.ChoiceField(choices=["complete", "limited"])
    correlation_id = serializers.CharField(allow_null=True)
    causation_id = serializers.CharField(allow_null=True)
    references = serializers.ListField(child=serializers.CharField())
    created_at = serializers.DateTimeField()


class RawArchiveStatusSerializer(serializers.Serializer):
    record_count = serializers.IntegerField()
    archive = serializers.ChoiceField(choices=["complete", "incomplete", "not_declared"])
    prompt_trimmed = serializers.BooleanField()
    raw_missing = serializers.BooleanField()
    last_sequence = serializers.IntegerField(allow_null=True)
    anomaly_count = serializers.IntegerField()
    pending_count = serializers.IntegerField(required=False)
    limited_count = serializers.IntegerField(required=False)
    object_incomplete = serializers.BooleanField(required=False)
    historical_limited = serializers.BooleanField(required=False)


class RawArchiveAnomalySerializer(serializers.Serializer):
    kind = serializers.CharField()
    object_key = serializers.CharField(allow_null=True)
    record_id = serializers.CharField(allow_null=True)
    detail = serializers.CharField()


class RawArchiveAnomaliesEnvelopeSerializer(serializers.Serializer):
    anomalies = RawArchiveAnomalySerializer(many=True)


class RawArchiveRecordEnvelopeSerializer(serializers.Serializer):
    record = RawArchiveRecordSerializer()


class RawArchiveRecordsEnvelopeSerializer(serializers.Serializer):
    records = RawArchiveRecordSerializer(many=True)
    status = RawArchiveStatusSerializer()


class MemoryCardSerializer(serializers.Serializer):
    card_id = serializers.UUIDField()
    tenant_id = serializers.UUIDField()
    session_id = serializers.UUIDField()
    key = serializers.CharField()
    version = serializers.IntegerField()
    kind = serializers.ChoiceField(
        choices=[
            "goal",
            "hotspot",
            "hypothesis",
            "question",
            "retrieval_manual",
            "sql_template",
            "note",
            "bookmark",
        ]
    )
    value = serializers.CharField(allow_null=True)
    refs = serializers.ListField(child=serializers.UUIDField())
    tags = serializers.ListField(child=serializers.CharField())
    pinned = serializers.BooleanField()
    state = serializers.ChoiceField(choices=["active", "superseded", "tombstoned"])
    superseded_by = serializers.UUIDField(allow_null=True)
    valid_to = serializers.DateTimeField(allow_null=True)
    idempotency_key = serializers.CharField(allow_null=True)
    author_user_id = serializers.UUIDField()
    actor_kind = serializers.CharField()
    actor_id = serializers.CharField()
    actor_role = serializers.CharField()
    content_sha256 = serializers.CharField()
    created_at = serializers.DateTimeField()
    provenance = serializers.ChoiceField(choices=["agent_summary"])


class MemoryCardListEnvelopeSerializer(serializers.Serializer):
    schema_version = serializers.CharField()
    ok = serializers.BooleanField()
    session_id = serializers.UUIDField()
    cards = MemoryCardSerializer(many=True)


class TeammateSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    research_task_id = serializers.UUIDField()
    actor_id = serializers.CharField()
    name = serializers.CharField()
    task = serializers.CharField()
    status = serializers.ChoiceField(
        choices=["created", "executing", "waiting", "completed", "failed", "cancelled"]
    )
    tools = serializers.ListField(child=serializers.CharField())
    context_refs = serializers.ListField(child=serializers.CharField())
    result = serializers.CharField(allow_null=True)
    error = serializers.JSONField(allow_null=True)
    run_id = serializers.CharField(allow_null=True)
    raw_record_refs = serializers.ListField(child=serializers.CharField())
    created_at = serializers.DateTimeField()
    updated_at = serializers.DateTimeField()


class TeammatesEnvelopeSerializer(serializers.Serializer):
    teammates = TeammateSerializer(many=True)


class TeammateEnvelopeSerializer(serializers.Serializer):
    teammate = TeammateSerializer()


class TeamTaskSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    research_task_id = serializers.UUIDField()
    parent_task_id = serializers.UUIDField(allow_null=True)
    title = serializers.CharField()
    detail = serializers.CharField()
    creator_actor_id = serializers.CharField()
    assignee_actor_id = serializers.CharField()
    status = serializers.ChoiceField(
        choices=["pending", "ready", "executing", "blocked", "completed", "failed", "cancelled"]
    )
    dependencies = serializers.ListField(child=serializers.UUIDField())
    result = serializers.CharField(allow_null=True)
    blocked_reason = serializers.CharField(allow_null=True)
    error = serializers.JSONField(allow_null=True)
    record_refs = serializers.ListField(child=serializers.CharField())
    version = serializers.IntegerField()
    created_at = serializers.DateTimeField()
    updated_at = serializers.DateTimeField()


class TeamMessageSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    research_task_id = serializers.UUIDField()
    task_id = serializers.UUIDField()
    sender_actor_id = serializers.CharField()
    recipient_actor_id = serializers.CharField()
    content = serializers.CharField()
    causal_id = serializers.CharField(allow_null=True)
    correlation_id = serializers.CharField()
    record_refs = serializers.ListField(child=serializers.CharField())
    created_at = serializers.DateTimeField()


class TeamBoardEnvelopeSerializer(serializers.Serializer):
    tasks = TeamTaskSerializer(many=True)
    messages = TeamMessageSerializer(many=True)


class TeamAdjustmentRequestSerializer(serializers.Serializer):
    content = serializers.CharField()
    task_id = serializers.UUIDField(required=False, allow_null=True)
    expected_task_version = serializers.IntegerField(
        required=False, allow_null=True, min_value=1
    )
    idempotency_key = serializers.CharField()


class PendingConfirmationSerializer(serializers.Serializer):
    confirmation_id = serializers.UUIDField()
    interrupt_id = serializers.CharField()
    run_id = serializers.CharField()
    actor_kind = serializers.ChoiceField(choices=["main_assistant", "teammate"])
    actor_id = serializers.CharField()
    version = serializers.IntegerField()
    reviews = serializers.ListField(child=serializers.DictField())


class PendingConfirmationsEnvelopeSerializer(serializers.Serializer):
    confirmations = PendingConfirmationSerializer(many=True)
