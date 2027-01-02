from django.urls import path

from adapter.web.admin_views import (
    AdminAuditLogListView,
    AdminBootstrapView,
    AdminLoginView,
    AdminLogoutView,
    AdminMeView,
)

urlpatterns = [
    path("api/admin/login", AdminLoginView.as_view()),
    path("api/admin/logout", AdminLogoutView.as_view()),
    path("api/admin/me", AdminMeView.as_view()),
    path("api/admin/bootstrap", AdminBootstrapView.as_view()),
    path("api/admin/audit-logs", AdminAuditLogListView.as_view()),
]
