from django.db import DEFAULT_DB_ALIAS

from . import tenancy

# Needed before the company is known, or shared by all of them: always in the main database
SHARED_APPS = {"companies", "sessions", "django_cache"}
SHARED_MODELS = {("tracking", "receiverheartbeat")}  # one TCP receiver serves every company


def is_shared(model) -> bool:
    return model._meta.app_label in SHARED_APPS or (model._meta.app_label, model._meta.model_name) in SHARED_MODELS


class CompanyRouter:
    def _db(self, model, hints):
        if is_shared(model):
            return DEFAULT_DB_ALIAS
        instance = hints.get("instance")
        if instance is not None and instance._state.db:
            return instance._state.db
        return tenancy.current_alias()

    def db_for_read(self, model, **hints):
        return self._db(model, hints)

    def db_for_write(self, model, **hints):
        return self._db(model, hints)

    def allow_relation(self, obj1, obj2, **hints):
        if obj1._state.db and obj2._state.db:
            return obj1._state.db == obj2._state.db
        return None

    def allow_migrate(self, db, app_label, model_name=None, **hints):
        if app_label in SHARED_APPS:
            return db == DEFAULT_DB_ALIAS
        return None
