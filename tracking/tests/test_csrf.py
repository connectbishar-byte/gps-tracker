from django.contrib.auth.models import User
from django.test import Client, TestCase


class CsrfFailureTests(TestCase):
    def setUp(self):
        self.c = Client(enforce_csrf_checks=True)

    def test_stale_login_post_redirects_to_fresh_login(self):
        r = self.c.post("/login/", {"username": "a", "password": "b", "next": "/devices/"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(r["Location"], "/login/?next=/devices/")
        r = self.c.get(r["Location"])
        self.assertContains(r, "sign-in page had expired")
        self.assertContains(r, "csrfmiddlewaretoken")

    def test_offsite_next_is_dropped(self):
        r = self.c.post("/login/", {"next": "https://evil.example/"})
        self.assertEqual(r["Location"], "/login/")

    def test_signed_in_user_with_stale_login_lands_on_dashboard(self):
        User.objects.create_user("u", password="pw-123456")
        self.c.login(username="u", password="pw-123456")
        r = self.c.post("/login/", {"username": "u", "password": "x"}, follow=True)
        self.assertEqual(r.redirect_chain[-1][0], "/")

    def test_other_form_gets_friendly_page(self):
        User.objects.create_user("u", password="pw-123456")
        self.c.login(username="u", password="pw-123456")
        r = self.c.post("/account/password/", {})
        self.assertEqual(r.status_code, 403)
        self.assertContains(r, "This page had expired", status_code=403)


class LoginPageTests(TestCase):
    def test_page_markup_is_intact(self):
        html = self.client.get("/login/").content.decode()
        self.assertIn('<body class="login">', html)      # hides the side menu and top bar
        self.assertIn('<main class="">', html)
        self.assertEqual(html.count('addEventListener("pageshow"'), 1)
        self.assertNotIn("<script", html[html.index("<title>"):html.index("</title>")])
