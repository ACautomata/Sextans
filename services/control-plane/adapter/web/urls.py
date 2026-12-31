from django.urls import path

from adapter.web import views
from adapter.web.collaboration import (
    InternalTeammateCollectionView,
    InternalTeammateDetailView,
    InternalTeamMessageCollectionView,
    InternalTeamTaskCollectionView,
    InternalTeamTaskDetailView,
    UserTeamAdjustmentView,
    UserTeamBoardView,
    UserTeammateCancelView,
    UserTeammateCollectionView,
)
from adapter.web.goal_budget import GoalBudgetView
from adapter.web.goal_commands import GoalCommandsView
from adapter.web.goals import GoalControlView, GoalsView

urlpatterns = [
    path("internal/research-tasks/<uuid:task_id>/goal-budget", GoalBudgetView.as_view()),
    path("internal/research-tasks/<uuid:task_id>/goal", GoalCommandsView.as_view()),
    *[
        path(
            f"api/sessions/<uuid:session_id>/goals/<uuid:goal_id>/{action}",
            GoalControlView.as_view(action=action),
        )
        for action in ("pause", "resume", "cancel", "budget")
    ],
    path("api/sessions/<uuid:session_id>/goals", GoalsView.as_view()),
    path("healthz", views.HealthzView.as_view()),
    path("readyz", views.ReadyzView.as_view()),
    path("metrics", views.MetricsView.as_view()),
    path("api/schema/", views.OpenAPIView.as_view()),
    path("api/auth/me", views.AuthMeView.as_view()),
    path("api/auth/login", views.LoginView.as_view()),
    path("api/auth/logout", views.LogoutView.as_view()),
    path("api/auth/oidc/login", views.OidcLoginView.as_view()),
    path("api/auth/oidc/callback", views.OidcCallbackView.as_view()),
    path(
        "internal/research-tasks/<uuid:task_id>/events",
        views.ResearchTaskEventView.as_view(),
    ),
    path(
        "internal/research-tasks/<uuid:task_id>/teammates", InternalTeammateCollectionView.as_view()
    ),
    path(
        "internal/research-tasks/<uuid:task_id>/teammates/<uuid:teammate_id>",
        InternalTeammateDetailView.as_view(),
    ),
    path(
        "internal/research-tasks/<uuid:task_id>/team-messages",
        InternalTeamMessageCollectionView.as_view(),
    ),
    path(
        "internal/research-tasks/<uuid:task_id>/team-tasks",
        InternalTeamTaskCollectionView.as_view(),
    ),
    path(
        "internal/research-tasks/<uuid:task_id>/team-tasks/<uuid:team_task_id>",
        InternalTeamTaskDetailView.as_view(),
    ),
    path("api/sessions", views.SessionListCreateView.as_view()),
    path("api/sessions/lineage", views.SessionLineageView.as_view()),
    path("api/sessions/<uuid:session_id>", views.SessionDetailView.as_view()),
    path("api/sessions/<uuid:session_id>/archive", views.SessionArchiveView.as_view()),
    path("api/sessions/<uuid:session_id>/compact", views.SessionCompactView.as_view()),
    path(
        "api/sessions/<uuid:session_id>/confirmations",
        views.SessionPendingConfirmationsView.as_view(),
    ),
    path("api/sessions/<uuid:session_id>/hot-note", views.SessionHotNoteView.as_view()),
    path(
        "api/sessions/<uuid:session_id>/hot-note/history",
        views.SessionHotNoteHistoryView.as_view(),
    ),
    path(
        "api/sessions/<uuid:session_id>/memory-indexes", views.SessionMemoryIndexListView.as_view()
    ),
    path(
        "internal/research-tasks/<uuid:session_id>/raw-records/<uuid:record_id>",
        views.InternalRawArchiveRecordView.as_view(),
    ),
    path("api/sessions/<uuid:session_id>/raw-records", views.SessionRawArchiveListView.as_view()),
    path(
        "api/sessions/<uuid:session_id>/raw-records/reconciliation",
        views.SessionRawArchiveReconciliationView.as_view(),
    ),
    path(
        "api/sessions/<uuid:session_id>/raw-records/<uuid:record_id>",
        views.SessionRawArchiveDetailView.as_view(),
    ),
    path(
        "api/sessions/<uuid:session_id>/raw-records/<uuid:record_id>/raw",
        views.SessionRawArchiveBytesView.as_view(),
    ),
    path("api/sessions/<uuid:session_id>/messages", views.MessageListCreateView.as_view()),
    path("api/sessions/<uuid:session_id>/team-board", UserTeamBoardView.as_view()),
    path("api/sessions/<uuid:session_id>/team-adjustments", UserTeamAdjustmentView.as_view()),
    path("api/sessions/<uuid:session_id>/teammates", UserTeammateCollectionView.as_view()),
    path(
        "api/sessions/<uuid:session_id>/teammates/<uuid:teammate_id>/cancel",
        UserTeammateCancelView.as_view(),
    ),
    path(
        "api/sessions/<uuid:session_id>/review-mode",
        views.SessionReviewModeView.as_view(),
    ),
    path(
        "api/sessions/<uuid:session_id>/interrupts/<str:interrupt_id>/resume",
        views.InterruptResumeView.as_view(),
    ),
    path("api/sessions/<uuid:session_id>/stop", views.SessionStopView.as_view()),
    path(
        "api/sessions/<uuid:session_id>/artifacts",
        views.SessionArtifactListView.as_view(),
    ),
    path(
        "api/sessions/<uuid:session_id>/artifacts/<uuid:artifact_id>",
        views.SessionArtifactDetailView.as_view(),
    ),
    path(
        "api/sessions/<uuid:session_id>/artifacts/<uuid:artifact_id>/export",
        views.SessionArtifactExportView.as_view(),
    ),
    path(
        "api/sessions/<uuid:session_id>/artifacts/<uuid:artifact_id>/export/<str:export_format>",
        views.SessionArtifactExportDownloadView.as_view(),
    ),
    path("api/sessions/<uuid:session_id>/events", views.SessionEventsView.as_view()),
    path(
        "api/sessions/<uuid:session_id>/handoff/drafts",
        views.SessionHandoffDraftView.as_view(),
    ),
    path(
        "api/sessions/<uuid:session_id>/handoff/retry",
        views.SessionHandoffRetryView.as_view(),
    ),
    path(
        "api/sessions/<uuid:session_id>/handoffs",
        views.SessionHandoffListView.as_view(),
    ),
    path(
        "api/sessions/<uuid:session_id>/handoffs/<uuid:handoff_id>/confirm",
        views.HandoffConfirmView.as_view(),
    ),
    path(
        "api/sessions/<uuid:session_id>/handoff-context",
        views.SessionHandoffContextView.as_view(),
    ),
    path(
        "api/sessions/<uuid:session_id>/referenced-artifacts/<uuid:artifact_id>",
        views.SessionReferencedArtifactView.as_view(),
    ),
    path("api/admin/audit-logs", views.AdminAuditLogListView.as_view()),
]
