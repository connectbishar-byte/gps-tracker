"""Roles, permissions, vehicle categories and what a limited user can reach; reports."""
import io
import zipfile
from datetime import timedelta

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import Client, TestCase
from django.urls import URLPattern, URLResolver, get_resolver
from django.utils import timezone

from tracking import access, reports, scope
from tracking.models import (AlertEvent, AlertRule, AuditLog, Device, Driver, DriverAssignment, Expense, Incident,
                             Job, Location, Role, TripLog, UserProfile, VehicleCategory, Visit)
from tracking.simulator import make_record
from tracking.tests.people import role_named, viewer
from tracking.tests.test_fleet import send


def drive(dev, km=12.0, minutes=30, hours_ago=5):
    """A trip from the depot to a customer, with one position on the way."""
    end = timezone.now() - timedelta(hours=hours_ago)
    start = end - timedelta(minutes=minutes)
    depot = Location.objects.create(custom_name=f"Depot {dev.name}", latitude=24.40, longitude=54.50)
    shop = Location.objects.create(custom_name=f"Customer {dev.name}", latitude=24.45, longitude=54.60)
    a = Visit.objects.create(device=dev, location=depot, latitude=24.40, longitude=54.50, arrived_utc=start - timedelta(hours=1), departed_utc=start, last_seen_utc=start)
    b = Visit.objects.create(device=dev, location=shop, latitude=24.45, longitude=54.60, arrived_utc=end, departed_utc=end + timedelta(hours=1),
                             last_seen_utc=end + timedelta(hours=1))
    send(dev, [make_record(24.42, 54.55, 61, 80, int((start + timedelta(minutes=5)).timestamp() * 1000))])
    return TripLog.objects.create(device=dev, from_visit=a, to_visit=b, start_utc=start, end_utc=end, distance_km=km,
                                  moving_s=minutes * 60, max_speed_kmh=88)


class AccessCase(TestCase):
    def setUp(self):
        cache.clear()
        self.tankers = VehicleCategory.objects.create(name="Tankers")
        self.cars = VehicleCategory.objects.create(name="Cars")
        self.tanker = Device.objects.create(imei="356307042441001", name="Tanker 1", plate="T 1", category=self.tankers)
        self.car = Device.objects.create(imei="356307042441002", name="Car 1", plate="C 1", category=self.cars)
        self.van = Device.objects.create(imei="356307042441003", name="Van 1", plate="V 1")
        self.admin = viewer("admin", "Administrator")
        self.limited = viewer("tanker-man", "Fleet manager", categories=[self.tankers])

    def client_for(self, user):
        c = Client()
        c.force_login(user)
        return c


def url_names(patterns=None):
    for p in patterns if patterns is not None else get_resolver().url_patterns:
        if isinstance(p, URLResolver):
            if p.app_name != "admin":
                yield from url_names(p.url_patterns)
        elif isinstance(p, URLPattern):
            yield p.name


class PermissionTests(AccessCase):
    def test_every_page_has_a_permission(self):
        self.assertEqual(sorted({n for n in url_names() if n not in access.URL_PERMISSIONS}, key=str), [])
        self.assertEqual({k for v in access.URL_PERMISSIONS.values() if v and v != "companies"
                          for k in ([v] if isinstance(v, str) else v)} - access.ALL, set())

    def test_driver_role(self):
        c = self.client_for(viewer("ali", "Driver", limited=True))
        self.assertRedirects(c.get("/"), "/drive/")
        for url in ("/users/", "/settings/", "/reports/", "/fleet/", "/raw/", "/api/v1/devices/99/"):
            self.assertIn(c.get(url).status_code, (403, 404), url)
        self.assertContains(c.get("/reports/"), "You do not have access", status_code=403)

    def test_no_role_means_nothing(self):
        u = User.objects.create_user("x", password="pw-12345678")
        UserProfile.objects.create(user=u, role=None, all_vehicles=True)
        c = self.client_for(u)
        self.assertEqual(c.get("/").status_code, 403)
        self.assertEqual(c.get("/account/password/").status_code, 200)

    def test_menu_shows_only_what_is_allowed(self):
        page = self.client_for(viewer("d", "Dispatcher")).get("/dispatch/")
        self.assertContains(page, 'href="/incidents/"')
        self.assertNotContains(page, 'href="/settings/"')
        self.assertNotContains(page, 'href="/users/"')
        self.assertContains(self.client_for(self.admin).get("/dispatch/"), 'href="/users/"')


class VehicleLimitTests(AccessCase):
    def test_pages_and_api_show_only_the_category(self):
        for d in (self.tanker, self.car, self.van):
            drive(d)
            Expense.objects.create(device=d, category="toll", amount=5)
            AlertEvent.objects.create(rule_name="Speed", kind="overspeed", device=d, timestamp_utc=timezone.now(), text=f"{d.name} fast")
            Incident.objects.create(device=d, title=f"Crash {d.name}", kind="crash", timestamp_utc=timezone.now())
        c = self.client_for(self.limited)
        for url in ("/", "/live/", "/history/", "/trips/", "/fleet/", "/devices/", "/maintenance/?tab=expenses", "/drivers/", "/records/",
                    "/alerts/", "/incidents/", "/dispatch/new/", "/maintenance/expenses/new/", "/connectivity/", "/api/fleet/",
                    "/api/v1/devices/", "/api/v1/incidents/", "/api/v1/expenses/", "/api/v1/records/", "/trips/export.csv",
                    *(f"/reports/?report={k}" for k in reports.REPORTS), *(f"/reports/?report={k}&format=csv" for k in reports.REPORTS)):
            r = c.get(url)
            self.assertEqual(r.status_code, 200, url)
            for other in ("Car 1", "Van 1"):
                self.assertNotIn(other, r.content.decode(), url)
        self.assertContains(c.get("/fleet/"), "Tanker 1")
        for url in (f"/devices/{self.car.pk}/", f"/vehicles/{self.car.pk}/", f"/fleet/vehicles/{self.car.pk}/", f"/api/vehicle/{self.car.pk}/",
                    f"/api/v1/devices/{self.car.pk}/", f"/incidents/{Incident.objects.get(device=self.car).pk}/",
                    f"/api/v1/devices/{self.car.pk}/history/"):
            self.assertEqual(c.get(url).status_code, 404, url)
        self.assertNotIn("Car 1", c.get(f"/api/history/?device={self.car.pk}").content.decode())

    def test_cannot_write_to_other_vehicles(self):
        c = self.client_for(self.limited)
        d = Driver.objects.create(name="Ali")
        self.assertEqual(c.post("/fleet/assign/", {"device": self.car.pk, "driver": d.pk}).status_code, 404)
        self.assertFalse(DriverAssignment.objects.exists())
        r = c.post("/api/v1/expenses/", {"device": self.car.pk, "category": "fuel", "amount": "90"}, content_type="application/json")
        self.assertEqual(r.status_code, 400)
        r = c.post("/maintenance/expenses/new/", {"device": self.car.pk, "date": "2026-11-20", "category": "toll", "amount": "4"})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(Expense.objects.exists())
        r = c.post("/api/v1/jobs/", {"customer_name": "X", "device": self.car.pk}, content_type="application/json")
        self.assertEqual(r.status_code, 400)
        self.assertFalse(Job.objects.exists())

    def test_company_wide_permissions_need_all_vehicles(self):
        c = self.client_for(self.limited)  # a Fleet manager may edit rules, zones and categories, but not when limited
        for url in ("/categories/", "/alerts/new/", "/fleet/drivers/new/"):
            self.assertEqual(c.get(url).status_code, 403, url)
        self.assertNotContains(c.get(f"/fleet/vehicles/{self.tanker.pk}/"), 'name="category"')

    def test_moving_a_vehicle_changes_who_sees_it(self):
        with scope.use(access.scope_for(self.limited)):
            self.assertEqual([d.name for d in Device.objects.all()], ["Tanker 1"])
        self.client_for(self.admin).post(f"/categories/{self.tankers.pk}/", {"name": "Tankers", "color": "#0ea5e9",
                                                                            "vehicles": [self.tanker.pk, self.van.pk]})
        c = self.client_for(self.limited)
        self.assertContains(c.get("/fleet/"), "Van 1")
        self.client_for(self.admin).post(f"/categories/{self.tankers.pk}/delete/")
        self.assertNotContains(c.get("/fleet/"), "Van 1")
        self.assertEqual(Device.objects.count(), 3)

    def test_single_vehicles_and_background_jobs(self):
        u = viewer("one", vehicles=[self.van])
        with scope.use(access.scope_for(u)):
            self.assertEqual([d.name for d in Device.objects.all()], ["Van 1"])
        self.assertEqual(Device.objects.count(), 3)  # no user: receiver and jobs see everything


class UserPageTests(AccessCase):
    def data(self, **kw):
        return {"username": "new", "password": "Harbour-7788", "role": role_named("Viewer").pk, "all_vehicles": "0",
                "categories": [self.cars.pk], "vehicles": [self.van.pk]} | kw

    def test_admin_creates_a_limited_user(self):
        c = self.client_for(self.admin)
        self.assertEqual(c.get("/users/new/").status_code, 200)
        self.assertRedirects(c.post("/users/new/", self.data()), "/users/")
        u = User.objects.get(username="new")
        with scope.use(access.scope_for(u)):
            self.assertEqual([d.name for d in Device.objects.order_by("name")], ["Car 1", "Van 1"])
        self.assertContains(c.get("/users/"), "Cars, Van 1")
        self.assertTrue(AuditLog.objects.filter(kind="create", what="user", user="admin").exists())
        n = self.client_for(u)
        self.assertRedirects(n.get("/"), "/account/password/")
        self.assertEqual(n.get("/api/fleet/").status_code, 403)
        c.post(f"/users/{u.pk}/", self.data(is_active="", first_name="N", all_vehicles="1"))
        u.refresh_from_db()
        self.assertFalse(u.is_active)
        self.assertEqual(n.get("/fleet/").status_code, 302)  # signed out

    def test_form_errors(self):
        c = self.client_for(self.admin)
        self.assertContains(c.post("/users/new/", self.data(categories=[], vehicles=[])), "Tick at least one")
        self.assertContains(c.post("/users/new/", self.data(password="123")), "too short")
        self.assertFalse(User.objects.filter(username="new").exists())
        r = c.post(f"/users/{self.admin.pk}/", {"username": "admin", "role": role_named("Viewer").pk, "all_vehicles": "1", "is_active": "on"})
        self.assertContains(r, "You cannot take away your own access")

    def test_nobody_can_give_more_than_they_have(self):
        r = Role.objects.create(name="Office", permissions=["map.view", "users.manage"])
        office = viewer("office", "Office")
        c = self.client_for(office)
        page = c.post("/users/new/", self.data(role=role_named("Administrator").pk))
        self.assertEqual(page.status_code, 200)
        self.assertFalse(User.objects.filter(username="new").exists())
        self.assertEqual(c.get(f"/users/{self.admin.pk}/").status_code, 403)
        self.assertEqual(c.post(f"/users/{self.admin.pk}/password/", {"password": "Harbour-7788"}).status_code, 403)
        c.post(f"/users/roles/{r.pk}/", {"name": "Office", "permissions": ["map.view", "users.manage", "settings.manage"]})
        r.refresh_from_db()
        self.assertNotIn("settings.manage", r.permissions)
        root = User.objects.create_superuser("root", password="x")
        self.assertEqual(self.client_for(self.admin).post(f"/users/{root.pk}/password/", {"password": "Harbour-7788"}).status_code, 403)

    def test_roles(self):
        c = self.client_for(self.admin)
        self.assertContains(c.get("/users/roles/"), "Dispatcher")
        c.post("/users/roles/new/", {"name": "Night", "permissions": ["alerts.manage", "nonsense"]})
        r = Role.objects.get(name="Night")
        self.assertEqual(r.permissions, ["alerts.manage", "alerts.view"])
        viewer("n", "Night")
        c.post(f"/users/roles/{r.pk}/delete/")
        self.assertTrue(Role.objects.filter(pk=r.pk).exists())  # still used
        User.objects.get(username="n").delete()
        c.post(f"/users/roles/{r.pk}/delete/")
        self.assertFalse(Role.objects.filter(pk=r.pk).exists())
        self.assertEqual(c.post(f"/users/roles/{role_named('Administrator').pk}/delete/").status_code, 403)


class ReportTests(AccessCase):
    def setUp(self):
        super().setUp()
        self.trip = drive(self.tanker, km=20, minutes=30)
        drive(self.car)
        d = Driver.objects.create(name="Ali Hassan")
        DriverAssignment.objects.create(device=self.tanker, driver=d, start_utc=timezone.now() - timedelta(days=2))
        self.c = self.client_for(self.admin)

    def test_vehicle_tracking(self):
        page = self.c.get("/reports/")  # the first report
        for text in ("Vehicle tracking (every trip)", "Tanker 1", "Ali Hassan", "Depot Tanker 1", "Customer Tanker 1", "20.0", "0:30", "1:00", "88"):
            self.assertContains(page, text)
        self.assertContains(page, "2 of 3")
        only = self.c.get(f"/reports/?report=tracking&category={self.cars.pk}")
        self.assertContains(only, "Depot Car 1")
        self.assertNotContains(only, "Depot Tanker 1")
        self.assertNotContains(self.c.get(f"/reports/?vehicle={self.car.pk}"), "Depot Tanker 1")
        self.assertNotContains(self.c.get("/reports/?from=2020-01-01&to=2020-01-02"), "Depot Tanker 1")

    def test_every_report_in_every_format(self):
        AlertRule.objects.create(name="r", kind="overspeed")
        owner = self.client_for(User.objects.create_superuser("root", password="x"))
        for kind in reports.REPORTS:
            for v in ("", self.tanker.pk):
                self.assertEqual(owner.get(f"/reports/?report={kind}&vehicle={v}").status_code, 200, kind)
            r = owner.get(f"/reports/?report={kind}&format=csv&vehicle={self.tanker.pk}")
            self.assertIn("text/csv", r["Content-Type"], kind)
            r = owner.get(f"/reports/?report={kind}&format=xlsx&vehicle={self.tanker.pk}")
            self.assertIsNone(zipfile.ZipFile(io.BytesIO(r.content)).testzip(), kind)

    def test_position_log(self):
        self.assertContains(self.c.get("/reports/?report=positions"), "Pick one vehicle")
        csv = self.c.get(f"/reports/?report=positions&vehicle={self.tanker.pk}&format=csv").content.decode()
        self.assertRegex(csv, r"24\.42,54\.55,61,80,\d+,\d+,OK,on,.?https://")

    def test_user_reports_need_permission(self):
        self.assertContains(self.c.get("/reports/?report=users"), "tanker-man")
        self.assertContains(self.c.get(f"/reports/?report=access&vehicle={self.tanker.pk}"), "tanker-man (Fleet manager)")
        self.assertNotContains(self.c.get(f"/reports/?report=access&vehicle={self.car.pk}"), "tanker-man (Fleet manager)")
        self.assertContains(self.c.get("/reports/?report=permissions"), "Users and roles")
        page = self.client_for(viewer()).get("/reports/?report=users")
        self.assertContains(page, "Vehicle tracking (every trip)")  # falls back
        self.assertNotContains(page, "tanker-man")

    def test_spreadsheet_formulas_stay_text(self):
        Device.objects.filter(pk=self.tanker.pk).update(name="=HYPERLINK(1)")
        self.assertIn("'=HYPERLINK(1)", self.c.get("/reports/?format=csv").content.decode())
