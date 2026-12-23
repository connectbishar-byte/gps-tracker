"""Test users with a role, as an administrator would make them on /users/."""
from django.contrib.auth.models import User

from tracking import access
from tracking.models import Role, UserProfile

KEYS = {"Viewer": access.VIEWER, "Dispatcher": {"map.view", "vehicles.view", "dispatch.view", "dispatch.manage", "incidents.view",
                                                "incidents.manage"}}


def role_named(name):
    """The built-in role; made again where a TransactionTestCase has emptied the tables."""
    return Role.objects.get_or_create(name=name, defaults={"is_admin": name == "Administrator",
                                                           "permissions": sorted(KEYS.get(name, ()))})[0]


def viewer(username="viewer", role="Viewer", password="pw-12345678", categories=(), vehicles=(), **kw):
    """A user with a role; sees every vehicle unless categories or vehicles are given."""
    u = User.objects.create_user(username, password=password)
    limited = bool(categories or vehicles) or kw.pop("limited", False)
    p = UserProfile.objects.create(user=u, role=role_named(role) if role else None, all_vehicles=not limited)
    p.categories.set(categories)
    p.vehicles.set(vehicles)
    return u
