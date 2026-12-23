"""
Vehicle access: a user who may see only some vehicles gets only the rows of those vehicles, everywhere.

AccessMiddleware (tracking/access.py) puts the user's vehicle limits in a context variable for the length of a request.
The default manager of every model that belongs to a vehicle filters by it, so pages, reports, the REST API and the
AI assistant need no check of their own. Background work (tracker receiver, alert rules, commands) runs without a
scope and sees everything, and so does `Model.unscoped`.
"""
from __future__ import annotations

import contextvars
from contextlib import contextmanager
from dataclasses import dataclass

from django.db import models
from django.db.models import Exists, OuterRef, Q

_scope: contextvars.ContextVar = contextvars.ContextVar("fleet_vehicle_scope", default=None)


@dataclass(frozen=True)
class Scope:
    user_id: int
    username: str
    profile_id: int | None

    def device_ids(self):
        """Ids of the vehicles this user may see, as a subquery."""
        from .models import Device, UserProfile
        if self.profile_id is None:
            return Device.unscoped.none().values("pk")
        cats = UserProfile.categories.through.objects.filter(userprofile_id=self.profile_id).values("vehiclecategory_id")
        own = UserProfile.vehicles.through.objects.filter(userprofile_id=self.profile_id).values("device_id")
        return Device.unscoped.filter(Q(category_id__in=cats) | Q(pk__in=own)).order_by().values("pk")


def current() -> Scope | None:
    return _scope.get()


def limited() -> bool:
    return _scope.get() is not None


@contextmanager
def use(scope: Scope | None):
    token = _scope.set(scope)
    try:
        yield
    finally:
        _scope.reset(token)


def set_for_request(scope: Scope | None):
    return _scope.set(scope)


def reset(token) -> None:
    _scope.reset(token)


def _condition(model, s: Scope) -> Q:
    from . import models as m
    ids = s.device_ids()
    if model is m.Device:
        return Q(pk__in=ids)
    if model is m.VehicleCategory:
        return Q(pk__in=m.UserProfile.categories.through.objects.filter(userprofile_id=s.profile_id).values("vehiclecategory_id"))
    if model is m.Driver:
        return Q(user_id=s.user_id) | Exists(m.DriverAssignment.unscoped.filter(driver=OuterRef("pk"), device_id__in=ids))
    if model is m.FleetDocument:
        return Q(device_id__in=ids) | Q(driver__in=m.Driver.objects.order_by().values("pk"))
    if model is m.Job:
        return (Q(device_id__in=ids) | Q(driver__user_id=s.user_id)
                | Q(device__isnull=True, created_by=s.username))
    if model is m.SavedPlace:
        return Q(owner_id=s.user_id) | Q(device_id__in=ids)
    if model is m.PortEvent:
        return Q(connection__device_id__in=ids)
    return Q(device_id__in=ids)


class ScopedQuerySet(models.QuerySet):
    _scope_applied = None

    def _clone(self):
        c = super()._clone()
        c._scope_applied = self._scope_applied
        return c

    def scoped(self):
        s = _scope.get()
        if s is None or self._scope_applied == s or self.query.is_sliced or self.query.combinator:
            return self
        qs = self.filter(_condition(self.model, s))
        qs._scope_applied = s
        return qs

    def all(self):
        # Forms and API views keep a queryset made when the program started and call .all() on it for every
        # request, so the limit has to be applied here as well as in the manager.
        return super().all().scoped()


class ScopedManager(models.Manager.from_queryset(ScopedQuerySet)):
    def get_queryset(self):
        return super().get_queryset().scoped()
