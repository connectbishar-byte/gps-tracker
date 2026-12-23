"""
Roles, permissions and vehicle access.

* A user has one Role (a set of the permission keys below) and sees either all vehicles or only some categories and
  vehicles (UserProfile).
* AccessMiddleware checks every URL against URL_PERMISSIONS, for the web pages and the REST API alike, and limits the
  data to the user's vehicles (tracking/scope.py). A URL that is not listed is refused, so a new page has to be added here.
* Views use can(user, "module.manage") for changes; templates use {% if can.module.manage %}.

Superusers can do everything in their company. In the main company they also manage the companies.
"""
from __future__ import annotations

from functools import wraps

from django.contrib.auth.models import AnonymousUser
from django.http import Http404, JsonResponse
from django.shortcuts import redirect, render
from rest_framework import permissions as drf

from companies import tenancy

from . import scope
from .models import AuditLog, Role, UserProfile

# (section, [(key, label)])
PERMISSIONS = [
    ("Tracking", [
        ("map.view", "Dashboard, live map and vehicle dashboards"),
        ("history.view", "History, trips and visits"),
        ("history.manage", "Rename the places where vehicles stop"),
        ("drive.view", "Car view and saved places"),
        ("drive.manage", "See and change everyone's saved places"),
    ]),
    ("Reports", [
        ("reports.view", "Reports, with Excel, CSV and print"),
        ("scores.view", "Driver scores"),
        ("audit.view", "User, access and activity reports"),
    ]),
    ("Fleet", [
        ("vehicles.view", "Vehicles, drivers, documents and trackers"),
        ("vehicles.manage", "Edit vehicle details, documents and driver assignments"),
        ("drivers.manage", "Add and edit drivers"),
        ("devices.manage", "Register and edit trackers"),
        ("categories.manage", "Vehicle categories"),
        ("maintenance.view", "Maintenance, fuel and costs"),
        ("maintenance.manage", "Edit service plans, work orders and expenses"),
        ("dispatch.view", "Dispatch jobs"),
        ("dispatch.manage", "Create and assign jobs"),
    ]),
    ("Safety", [
        ("geofences.view", "Geofences"),
        ("geofences.manage", "Draw and edit geofences"),
        ("alerts.view", "Alert rules and alert log"),
        ("alerts.manage", "Edit alert rules, send WhatsApp messages"),
        ("incidents.view", "Incidents"),
        ("incidents.manage", "Acknowledge, escalate and close incidents"),
    ]),
    ("Technical", [
        ("records.view", "Decoded tracker records"),
        ("raw.view", "Raw data, full IMEI and port terminal"),
        ("connectivity.view", "Connectivity page"),
    ]),
    ("Administration", [
        ("users.manage", "Users and roles"),
        ("settings.manage", "Settings and the sign-in screen"),
    ]),
]
LABELS = {k: label for _, items in PERMISSIONS for k, label in items}
ALL = frozenset(LABELS)
# These change things for the whole company, so they only work for users who see all vehicles
COMPANY_WIDE = frozenset({"users.manage", "settings.manage", "drivers.manage", "devices.manage", "categories.manage",
                          "geofences.manage", "alerts.manage", "audit.view"})
VIEWER = frozenset({"map.view", "history.view", "drive.view", "reports.view", "scores.view", "vehicles.view", "maintenance.view",
                    "dispatch.view", "geofences.view", "alerts.view", "incidents.view", "records.view", "connectivity.view"})


# ---------------------------------------------------------------------------
# What a user may do
# ---------------------------------------------------------------------------
def profile_of(user) -> UserProfile | None:
    if not hasattr(user, "_fc_profile"):
        user._fc_profile = (UserProfile.objects.select_related("role").filter(user_id=user.pk).first()
                            if user.is_authenticated else None)
    return user._fc_profile


def forget(user) -> None:
    for a in ("_fc_profile", "_fc_permissions"):
        if hasattr(user, a):
            delattr(user, a)


def sees_all_vehicles(user) -> bool:
    if user.is_superuser:
        return True
    p = profile_of(user)
    return p.all_vehicles if p else user.is_staff


def permissions_of(user) -> frozenset:
    if not (user and user.is_authenticated and user.is_active):
        return frozenset()
    if user.is_superuser:
        return ALL
    if not hasattr(user, "_fc_permissions"):
        p = profile_of(user)
        if p is None:  # made on the Django admin site or by a script, without a role
            keys = ALL if user.is_staff else VIEWER
        elif p.role is None:
            keys = frozenset()
        else:
            keys = ALL if p.role.is_admin else ALL & set(p.role.permissions)
        if not sees_all_vehicles(user):
            keys = keys - COMPANY_WIDE
        user._fc_permissions = frozenset(keys)
    return user._fc_permissions


def can(user, key: str) -> bool:
    return key in permissions_of(user)


def is_platform_owner(user) -> bool:
    """May manage companies: superusers of the main company."""
    return bool(user and user.is_authenticated and user.is_active and user.is_superuser and tenancy.is_host())


def role_name(user) -> str:
    if user.is_superuser:
        return "Owner"
    p = profile_of(user)
    if p and p.role:
        return p.role.name
    return "Administrator" if user.is_staff and p is None else ("Viewer" if p is None else "No role")


def scope_for(user):
    """None = every vehicle."""
    if not user.is_authenticated or sees_all_vehicles(user):
        return None
    p = profile_of(user)
    return scope.Scope(user.pk, user.get_username(), p.pk if p else None)


def admin_role() -> Role:
    return Role.objects.filter(is_admin=True).first() or Role.objects.create(
        name="Administrator", is_admin=True, description="Everything in this company")


def needs(key: str):
    """View decorator: signed-in users without the permission get the "no access" page."""
    def deco(view):
        @wraps(view)
        def inner(request, *a, **kw):
            return view(request, *a, **kw) if can(request.user, key) else denied(request, key)
        return inner
    return deco


def Needs(key: str, read: str | None = None):
    """REST permission class: `key` for changes, `read` (default: any signed-in user, see URL_PERMISSIONS) for reading."""
    class RolePermission(drf.BasePermission):
        message = f"Your role does not include: {LABELS[key]}."

        def has_permission(self, request, view):
            if not (request.user and request.user.is_authenticated):
                return False
            if request.method in drf.SAFE_METHODS:
                return read is None or can(request.user, read)
            return can(request.user, key)
    return RolePermission


# ---------------------------------------------------------------------------
# URL -> permission
# ---------------------------------------------------------------------------
PUBLIC = None                  # no sign-in needed, or any signed-in user (the view asks for the sign-in)
_BY_PERMISSION = {
    PUBLIC: "login login_company login_image login_logo logout password_change csrf track track_data whatsapp_webhook "
            "whatsapp_webhook_company api_token api_me api_schema api_docs api_redoc api_receiver api_v1_receiver "
            "api_assistant_context api_assistant_chat no_access api-root jsi18n",
    "map.view": "dashboard live vehicle_dashboard api_vehicle_dashboard",
    ("map.view", "drive.view", "vehicles.view"): "api_fleet api_vehicle api_vehicle_param device-list device-detail "
                                                 "device-telemetry device-parameter",
    "history.view": "history trips trips_csv api_history api_timeline api_frequent api_location_lookup device-history",
    "history.manage": "api_location api_location_suggest",
    "drive.view": "drive places place_delete places_export places_import places_geocode place-list place-detail",
    "reports.view": "reports",
    "scores.view": "drivers driver_sheet api_driver_scores api_driver_sheet",
    "vehicles.view": "devices device_detail fleet fleet_vehicle fleet_driver fleet_document_edit fleet_documents_csv "
                     "driver-list driver-detail assignment-list assignment-detail document-list document-detail",
    "vehicles.manage": "fleet_document_new fleet_assign",
    "drivers.manage": "fleet_driver_new",
    "categories.manage": "categories category_new category_edit category_delete",
    "maintenance.view": "maintenance plan_edit order_edit expense_edit maintenanceplan-list maintenanceplan-detail "
                        "workorder-list workorder-detail expense-list expense-detail",
    "maintenance.manage": "plan_new order_new expense_new",
    "dispatch.view": "dispatch job job_action job-list job-detail job-change-status job-recommend",
    "dispatch.manage": "job_new",
    "geofences.view": "geofences api_geofences api_geofence_events",
    "geofences.manage": "api_geofence_update api_geofence_delete",
    "alerts.view": "alerts",
    "alerts.manage": "alert_rule_new alert_rule_edit alert_rule_delete alert_rule_toggle alert_rule_test "
                     "api_whatsapp_send_text api_whatsapp_send_media api_whatsapp_send_certificate "
                     "api_whatsapp_send_template api_whatsapp_send_message api_whatsapp_send_image",
    "incidents.view": "incidents incident incident-list incident-detail incident-act",
    "records.view": "records record_detail io_inspector record-list record-detail",
    "raw.view": "raw raw_detail terminal api_port_events packet-list packet-detail",
    "connectivity.view": "connectivity run_selftest connection-list connection-detail testrun-list testrun-detail testrun-run",
    "users.manage": "users user_new user_edit user_password roles role_new role_edit role_delete",
    "settings.manage": "settings settings_integrations settings_test_openai settings_test_anthropic settings_assistant "
                       "settings_whatsapp settings_whatsapp_test settings_whatsapp_test_send driver_settings login_screen",
    "companies": "companies company_new company_edit company_retry company_login_screen",
}
URL_PERMISSIONS = {name: key for key, names in _BY_PERMISSION.items() for name in names.split()}

# Where to go after signing in, for a role without the dashboard
LANDING = [("map.view", "dashboard"), ("drive.view", "drive"), ("dispatch.view", "dispatch"), ("history.view", "trips"),
           ("reports.view", "reports"), ("vehicles.view", "fleet"), ("incidents.view", "incidents"), ("alerts.view", "alerts"),
           ("maintenance.view", "maintenance"), ("geofences.view", "geofences"), ("scores.view", "drivers"),
           ("users.manage", "users"), ("settings.manage", "settings"), ("records.view", "records"),
           ("connectivity.view", "connectivity"), ("raw.view", "raw"), ("categories.manage", "categories")]


def url_allowed(user, match) -> bool:
    if match.app_names or match.namespaces:  # only the Django admin site, which has its own checks
        return tenancy.is_host()
    name = match.url_name
    if name not in URL_PERMISSIONS:
        return user.is_superuser
    key = URL_PERMISSIONS[name]
    if key is PUBLIC:
        return True
    if key == "companies":
        return is_platform_owner(user)
    return any(can(user, k) for k in ((key,) if isinstance(key, str) else key))


def denied(request, key=None):
    if request.path_info.startswith("/api/") or "application/json" in request.headers.get("accept", "").split(",")[0]:
        return JsonResponse({"detail": "Your role does not allow this."}, status=403)
    return render(request, "tracking/no_access.html", {"what": LABELS.get(key, "") if isinstance(key, str) else ""}, status=403)


class AccessMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if getattr(request, "api_token", ""):
            from rest_framework.authtoken.models import Token
            t = Token.objects.select_related("user").filter(key=request.api_token).first()
            request.user = t.user if t and t.user.is_active else AnonymousUser()
        token = scope.set_for_request(scope_for(request.user))
        try:
            return self.get_response(request)
        finally:
            scope.reset(token)

    def process_view(self, request, view, args, kwargs):
        user, match = request.user, request.resolver_match
        if not user.is_authenticated:
            return None  # the view sends them to the sign-in page (or it is public)
        if match.url_name not in ("password_change", "logout", "login_image", "login_logo"):
            p = profile_of(user)
            if p and p.must_change_password:
                if request.path_info.startswith("/api/"):
                    return JsonResponse({"detail": "Change your password on the website first."}, status=403)
                return redirect("password_change")
        if url_allowed(user, match):
            return None
        if match.namespaces:
            raise Http404
        if match.url_name == "dashboard":
            for key, name in LANDING:
                if can(user, key):
                    return redirect(name)
        return denied(request, URL_PERMISSIONS.get(match.url_name))


def context(request):
    """Template variables: `can` ({% if can.vehicles.manage %}), the role name and the company."""
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return {"can": {}, "company": getattr(request, "company", None)}
    tree: dict = {}
    for key in permissions_of(user):
        module, action = key.split(".")
        tree.setdefault(module, {})[action] = True
    return {"can": tree, "role_name": role_name(user), "company": getattr(request, "company", None),
            "platform_owner": is_platform_owner(user), "limited_vehicles": scope.limited()}


# ---------------------------------------------------------------------------
# Activity log
# ---------------------------------------------------------------------------
def audit(request, kind: str, what: str = "", detail: str = "", user: str | None = None) -> None:
    from .views import _client_ip
    name = user if user is not None else (request.user.get_username() if request.user.is_authenticated else "")
    AuditLog.objects.create(kind=kind, what=what[:40], detail=detail[:500], user=name[:150], ip=_client_ip(request)[:64])
