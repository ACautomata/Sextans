from django.apps import AppConfig


class IdentityDbConfig(AppConfig):
    name = "adapter.db.identity"
    label = "identity_db"
    default_auto_field = "django.db.models.BigAutoField"
