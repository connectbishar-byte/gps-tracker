"""One database per company: sign-in, separation of web, API and receiver, and the Companies page."""
import io
import shutil
import tempfile
from pathlib import Path
from unittest import skipUnless

from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import connection
from django.test import Client, TestCase, override_settings

from companies import signin, tenancy
from companies.models import Company
from tracking import access
from tracking.models import AuditLog, Device, UserProfile
from tracking.tests.people import viewer

PW = "Harbour-7788"
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 40
IMEI = "356307042441099"


@skipUnless(connection.vendor == "sqlite", "creates company databases as files")
class CompanyCase(TestCase):
    """Two companies: the main one (superuser "owner") and Acme (administrator "sara", its own database file)."""

    # Django's guard against undeclared databases knows only settings.DATABASES; company databases are added while running
    @classmethod
    def _add_databases_failures(cls):
        pass

    @classmethod
    def _remove_databases_failures(cls):
        pass

    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        cls._settings = override_settings(FLEET_COMPANY_SQLITE_DIR=cls.dir, FLEET_PROVISION_SYNC=True)
        cls._settings.enable()
        cls.addClassCleanup(shutil.rmtree, cls.dir, True)
        cls.addClassCleanup(cls._settings.disable)
        super().setUpClass()

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_superuser("owner", password=PW)
        c = Client()
        c.force_login(cls.owner)
        r = c.post("/companies/new/", {"name": "Acme Transport", "slug": "acme", "admin_username": "sara", "admin_password": PW})
        cls.acme = Company.objects.get(slug="acme")
        assert r.status_code == 302 and cls.acme.status == "ready", cls.acme.status_detail
        with tenancy.use(cls.acme):
            UserProfile.objects.update(must_change_password=False)
        tenancy.forget(cls.acme)
        shutil.copy(cls.acme.db_name, cls.acme.db_name + ".new")

    def setUp(self):
        cache.clear()
        tenancy.forget(self.acme)
        for f in Path(self.dir).glob("acme.sqlite3-*"):
            f.unlink()
        shutil.copy(self.acme.db_name + ".new", self.acme.db_name)
        self.addCleanup(tenancy.forget, self.acme)
        self.mine = Device.objects.create(imei="356307042441001", name="Main truck")
        with tenancy.use(self.acme):
            self.theirs = Device.objects.create(imei=IMEI, name="Acme truck")

    def sign_in(self, username, password=PW, url="/login/", **data):
        c = Client()
        r = c.post(url, {"username": username, "password": password, **data})
        return c, r


class SignInTests(CompanyCase):
    def test_login_opens_the_right_database(self):
        c, r = self.sign_in("sara")
        self.assertEqual(r.status_code, 302)
        page = c.get("/fleet/")
        self.assertContains(page, "Acme truck")
        self.assertNotContains(page, "Main truck")
        self.assertContains(page, "Acme Transport")
        c, _ = self.sign_in("owner")
        page = c.get("/fleet/")
        self.assertContains(page, "Main truck")
        self.assertNotContains(page, "Acme truck")
        self.assertIsNone(tenancy.current())

    def test_same_user_id_in_another_company_is_not_the_same_user(self):
        """Ids repeat between databases; the session decides, and a visitor cannot switch company with a cookie or a field."""
        c, _ = self.sign_in("sara")
        c.cookies["fc_company"] = "meltice"
        self.assertNotContains(c.get("/fleet/?company=meltice"), "Main truck")
        self.assertEqual(c.get("/companies/").status_code, 403)
        self.assertEqual(c.get("/admin/").status_code, 404)

    def test_company_screen_only_signs_in_its_own_users(self):
        c, r = self.sign_in("owner", url="/login/acme/")
        self.assertContains(r, "Invalid username or password")
        c, r = self.sign_in("sara", url="/login/acme/")
        self.assertEqual(r.status_code, 302)
        self.assertRedirects(c.post("/logout/"), "/login/acme/")
        self.assertRedirects(Client().get("/login/nobody/"), "/login/")

    def test_same_username_in_two_companies(self):
        viewer("sara", password="Another-9911")
        c, r = self.sign_in("sara")  # the password decides
        self.assertContains(c.get("/fleet/"), "Acme truck")
        User.objects.filter(username="sara").update(password=User.objects.get(username="owner").password)
        c, r = self.sign_in("sara")
        self.assertContains(r, "Enter your company code")
        self.assertContains(r, 'name="company"')
        c, r = self.sign_in("sara", company="acme")
        self.assertContains(c.get("/fleet/"), "Acme truck")
        c, r = self.sign_in("sara", company="meltice")
        self.assertContains(c.get("/fleet/"), "Main truck")

    def test_suspended_company(self):
        c, _ = self.sign_in("sara")
        Company.objects.filter(pk=self.acme.pk).update(active=False)
        self.assertRedirects(c.get("/fleet/"), "/login/?unavailable=1")
        self.assertContains(self.sign_in("sara")[1], "Invalid username or password")
        self.assertIsNone(signin.company_by_code("acme"))

    def test_lockout_and_activity_log_are_per_company(self):
        for _ in range(3):
            self.sign_in("sara", "wrong", url="/login/acme/")
        self.assertFalse(AuditLog.objects.filter(kind="login_failed", user="sara").exists())
        with tenancy.use(self.acme):
            self.assertEqual(AuditLog.objects.filter(kind="login_failed", user="sara").count(), 3)

    def test_api_tokens(self):
        r = Client().post("/api/v1/auth/token/", {"username": "sara", "password": PW}, content_type="application/json")
        token = r.json()["token"]
        self.assertTrue(token.startswith("acme."), token)
        names = [d["name"] for d in Client().get("/api/v1/devices/", HTTP_AUTHORIZATION=f"Token {token}").json()]
        self.assertEqual(names, ["Acme truck"])
        for bad in (token.split(".")[1], "meltice." + token.split(".")[1], "nobody." + token.split(".")[1]):
            self.assertEqual(Client().get("/api/v1/devices/", HTTP_AUTHORIZATION=f"Token {bad}").status_code, 401, bad)


class SeparationTests(CompanyCase):
    def test_tracker_belongs_to_one_company(self):
        company, found, unsure = tenancy.company_for_imei(IMEI)
        self.assertEqual((company, found, unsure), (self.acme, True, False))
        self.assertEqual(tenancy.company_for_imei("356307042441001")[0].slug, "meltice")
        self.assertEqual(tenancy.company_for_imei("1"), (None, False, False))
        c, _ = self.sign_in("owner")
        r = c.post("/devices/", {"imei": IMEI, "name": "Stolen", "model": "FMC130", "group": "Default", "retention_days": 60, "enabled": "on"})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(Device.objects.filter(imei=IMEI).exists())

    def test_cache_and_transactions_follow_the_company(self):
        cache.set("x", "main")
        with tenancy.use(self.acme):
            self.assertIsNone(cache.get("x"))
            try:
                with tenancy.atomic():
                    Device.objects.create(imei="356307042441055", name="Half")
                    raise ValueError
            except ValueError:
                pass
            self.assertFalse(Device.objects.filter(name="Half").exists())
        self.assertEqual(cache.get("x"), "main")

    def test_page_ids_do_not_leak(self):
        with tenancy.use(self.acme):
            extra = Device.objects.create(imei="356307042441056", name="Acme only")
        c, _ = self.sign_in("owner")
        self.assertEqual(c.get(f"/devices/{extra.pk}/").status_code, 404)
        self.assertEqual(c.get(f"/api/vehicle/{extra.pk}/", HTTP_ACCEPT="application/json").status_code, 404)

    def test_migrate_command_updates_every_company(self):
        out = io.StringIO()
        call_command("migrate", verbosity=1, stdout=out)
        self.assertIn("acme: OK", out.getvalue())


class CompaniesPageTests(CompanyCase):
    def test_page_report_and_edit(self):
        c, _ = self.sign_in("owner")
        page = c.get("/companies/")
        self.assertContains(page, "Acme Transport")
        self.assertContains(page, "/login/acme/")
        self.assertContains(c.get("/reports/?report=companies"), "Acme Transport")
        r = c.post(f"/companies/{self.acme.pk}/", {"name": "Acme Logistics", "active": "on"})
        self.assertRedirects(r, "/companies/")
        self.assertEqual(Company.objects.get(slug="acme").name, "Acme Logistics")
        r = c.post("/companies/new/", {"name": "X", "slug": "ACME", "admin_username": "a", "admin_password": PW})
        self.assertEqual(r.status_code, 200)  # code taken

    def test_first_password_must_be_changed_and_is_not_kept(self):
        self.assertEqual(self.acme.first_admin, {})
        with tenancy.use(self.acme):
            UserProfile.objects.update(must_change_password=True)
        c, _ = self.sign_in("sara")
        self.assertRedirects(c.get("/fleet/"), "/account/password/")
        self.assertContains(c.get("/account/password/"), "Choose your own password")
        r = c.post("/account/password/", {"old_password": PW, "new_password1": "Quay-side-31", "new_password2": "Quay-side-31"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(c.get("/fleet/").status_code, 200)

    def test_administrator_of_the_main_company_is_not_the_owner(self):
        viewer("admin2", "Administrator")
        c, _ = self.sign_in("admin2", "pw-12345678")
        self.assertEqual(c.get("/users/").status_code, 200)
        self.assertEqual(c.get("/companies/").status_code, 403)
        self.assertNotContains(c.get("/fleet/"), "/companies/")


class LoginScreenTests(CompanyCase):
    def test_each_company_has_its_own_picture(self):
        c, _ = self.sign_in("sara")
        r = c.post("/settings/login-screen/", {"login_heading": "Acme on the road", "login_text": "Hello",
                                               "image_file": SimpleUploadedFile("a.png", PNG, "image/png")})
        self.assertRedirects(r, "/settings/login-screen/")
        page = Client().get("/login/acme/")
        self.assertContains(page, "Acme on the road")
        self.assertContains(page, "/login/acme/image/")
        img = Client().get("/login/acme/image/")
        self.assertEqual((img.status_code, img["Content-Type"], img.content), (200, "image/png", PNG))
        self.assertNotContains(Client().get("/login/"), "Acme on the road")
        self.assertContains(c.get("/settings/login-screen/"), "Acme on the road")
        c.post("/settings/login-screen/", {"login_heading": "", "login_text": "", "remove_image": "on"})
        self.assertEqual(Client().get("/login/acme/image/").status_code, 404)

    def test_login_page_remembers_the_company_of_this_device(self):
        c, _ = self.sign_in("sara")
        c.post("/logout/")
        self.assertContains(c.get("/login/"), "Acme Transport")
        self.assertNotContains(c.get("/login/?other=1"), "Acme Transport")

    def test_only_pictures(self):
        c, _ = self.sign_in("sara")
        for data in (b"<svg xmlns='http://www.w3.org/2000/svg' onload='alert(1)'/>", b"<html>"):
            r = c.post("/settings/login-screen/", {"image_file": SimpleUploadedFile("a.png", data, "image/png")})
            self.assertContains(r, "Use a JPG, PNG or WebP picture")

    def test_who_may_change_it(self):
        viewer()
        c, _ = self.sign_in("viewer", "pw-12345678")
        self.assertEqual(c.get("/settings/login-screen/").status_code, 403)
        c, _ = self.sign_in("owner")
        self.assertEqual(c.get(f"/companies/{self.acme.pk}/login-screen/").status_code, 200)
        c, _ = self.sign_in("sara")
        self.assertEqual(c.get(f"/companies/{Company.objects.get(is_host=True).pk}/login-screen/").status_code, 403)
        self.assertTrue(access.ALL)
