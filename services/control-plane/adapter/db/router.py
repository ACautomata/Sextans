from __future__ import annotations


class ControlPlaneRouter:
    """identity schema lives on the default alias, session schema on the session alias."""

    SESSION_APPS = {"session_db"}
    IDENTITY_APPS = {"identity_db", "sessions"}

    def db_for_read(self, model, **hints):
        if model._meta.app_label in self.SESSION_APPS:
            return "session"
        return "default"

    def db_for_write(self, model, **hints):
        if model._meta.app_label in self.SESSION_APPS:
            return "session"
        return "default"

    def allow_relation(self, obj1, obj2, **hints):
        return obj1._state.db == obj2._state.db

    def allow_migrate(self, db, app_label, model_name=None, **hints):
        if app_label in self.SESSION_APPS:
            return db == "session"
        if app_label in self.IDENTITY_APPS:
            return db == "default"
        return False
