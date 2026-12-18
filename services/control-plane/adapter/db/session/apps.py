from django.apps import AppConfig


class SessionDbConfig(AppConfig):
    name = "adapter.db.session"
    label = "session_db"
    default_auto_field = "django.db.models.BigAutoField"
