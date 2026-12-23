"""Sign-in screens (one per company, with its own picture), and the Companies page of the main company."""
from __future__ import annotations

from datetime import timedelta

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth import views as auth_views
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.hashers import make_password
from django.contrib.auth.password_validation import validate_password
from django.core.cache import cache
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from tracking import scope
from tracking.access import audit
from tracking.fleet import _Styled
from tracking.models import Device
from tracking.views import _client_ip

from . import provision, signin, tenancy
from .middleware import COOKIE, SESSION_COMPANY
from .models import Company

MAX_IMAGE_BYTES = 4 * 1024 * 1024


# ---------------------------------------------------------------------------
# Sign in / out
# ---------------------------------------------------------------------------
class SignInForm(AuthenticationForm):
    company = forms.CharField(max_length=31, required=False)
    company_choice = ""  # set by the view: the company of a /login/<code>/ page
    prefer = ""

    def clean(self):
        c = self.cleaned_data
        if c.get("username") and c.get("password"):
            try:
                self.company_found, self.user_cache = signin.find(
                    self.request, c["username"], c["password"], self.company_choice or c.get("company", ""), self.prefer)
            except signin.SignInError as exc:
                raise forms.ValidationError(str(exc), code=exc.code) from exc
        return c


class SignInView(auth_views.LoginView):
    """
    /login/<code>/ is a company's own sign-in screen. /login/ finds the company from the username and password, and
    looks like the company that signed in last on this device. Locks out after repeated failures (per username and IP).
    """
    template_name = "tracking/login.html"
    authentication_form = SignInForm
    redirect_authenticated_user = True

    def setup(self, request, *args, **kwargs):
        super().setup(request, *args, **kwargs)
        self.fixed = None
        if kwargs.get("company"):
            self.fixed = signin.company_by_code(kwargs["company"])
        remembered = "" if "other" in request.GET else request.COOKIES.get(COOKIE, "")
        self.prefer = remembered
        self.shown = self.fixed or (signin.company_by_code(remembered) if remembered else None)
        if self.shown is None and "other" not in request.GET:
            self.shown = tenancy.host()

    def dispatch(self, request, *args, **kwargs):
        if kwargs.get("company") and self.fixed is None:
            return redirect("login")
        return super().dispatch(request, *args, **kwargs)

    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        form.company_choice = self.fixed.slug if self.fixed else ""
        form.prefer = self.prefer
        return form

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        return ctx | {"ask_company": ctx["form"].has_error("__all__", "company") if ctx["form"].is_bound else False,
            "login_company": self.shown, "fixed": self.fixed, "unavailable": "unavailable" in self.request.GET,
            "typed_company": self.request.POST.get("company", ""), "other": "other" in self.request.GET}

    def _keys(self):
        user = (self.request.POST.get("username") or "").strip().lower()[:100]
        code = self.fixed.slug if self.fixed else (self.request.POST.get("company") or "").strip().lower()[:31]
        return [f"login-fail:user:{code + '/' if code else ''}{user}", f"login-fail:ip:{_client_ip(self.request)}"]

    def post(self, request, *args, **kwargs):
        limit = settings.LOGIN_MAX_FAILURES
        if any((cache.get(k) or 0) >= limit * (3 if ":ip:" in k else 1) for k in self._keys()):
            form = self.get_form()
            form.errors.clear()
            return self.render_to_response(self.get_context_data(
                form=form, locked=True, lockout_minutes=settings.LOGIN_LOCKOUT_MINUTES))
        return super().post(request, *args, **kwargs)

    def form_invalid(self, form):
        ttl = settings.LOGIN_LOCKOUT_MINUTES * 60
        for k in self._keys():
            try:
                cache.add(k, 0, ttl)
                cache.incr(k)
            except ValueError:
                cache.set(k, 1, ttl)
        company = self.fixed or signin.company_by_code(self.request.POST.get("company", ""))
        with tenancy.use(company):
            audit(self.request, "login_failed", user=(self.request.POST.get("username") or "").strip())
        return super().form_invalid(form)

    def form_valid(self, form):
        cache.delete_many(self._keys()[:1])
        company, user = form.company_found, form.get_user()
        tenancy.activate(company)  # for the rest of this request; CompanyMiddleware puts it back
        self.request.company = company
        response = super().form_valid(form)
        slug = company.slug if company else ""
        if slug and not company.is_host:
            self.request.session[SESSION_COMPANY] = slug
        else:
            self.request.session.pop(SESSION_COMPANY, None)
        audit(self.request, "login", user=user.get_username())
        if slug:
            response.set_cookie(COOKIE, slug, max_age=365 * 24 * 3600, httponly=True, samesite="Lax",
                                secure=self.request.is_secure())
        return response


class SignOutView(auth_views.LogoutView):
    def post(self, request, *args, **kwargs):
        company = request.company
        if request.user.is_authenticated:
            audit(request, "logout")
        super().post(request, *args, **kwargs)
        if company is not None and not company.is_host:
            return redirect("login_company", company=company.slug)
        return redirect("login")


def login_image(request, company, kind):
    """The picture or logo of a sign-in screen (public: it is shown before signing in)."""
    c = get_object_or_404(Company, slug=company)
    data, mime = getattr(c, kind), getattr(c, f"{kind}_type")
    if not data or mime not in ("image/jpeg", "image/png", "image/webp"):
        raise Http404
    resp = HttpResponse(bytes(data), content_type=mime)
    resp["Cache-Control"] = "public, max-age=31536000, immutable" if request.GET.get("v") else "public, max-age=300"
    return resp


# ---------------------------------------------------------------------------
# What the sign-in screen looks like
# ---------------------------------------------------------------------------
def image_type(data: bytes) -> str:
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return ""


class LoginScreenForm(_Styled, forms.ModelForm):
    image_file = forms.FileField(label="Picture", required=False)
    logo_file = forms.FileField(label="Logo", required=False)
    remove_image = forms.BooleanField(label="Use the standard picture", required=False)
    remove_logo = forms.BooleanField(label="No logo", required=False)

    class Meta:
        model = Company
        fields = ["login_heading", "login_text"]

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        for n in ("image_file", "logo_file"):
            self.fields[n].widget.attrs["accept"] = "image/png,image/jpeg,image/webp"
        self._style()

    def _image(self, name):
        f = self.cleaned_data.get(name)
        if not f:
            return None
        if f.size > MAX_IMAGE_BYTES:
            raise forms.ValidationError("The file is larger than 4 MB.")
        data = f.read()
        if not image_type(data):
            raise forms.ValidationError("Use a JPG, PNG or WebP picture.")
        return data

    def clean_image_file(self):
        return self._image("image_file")

    def clean_logo_file(self):
        return self._image("logo_file")

    def save(self, commit=True):
        c, d = self.instance, self.cleaned_data
        for field, new, remove in (("login_image", d.get("image_file"), d.get("remove_image")),
                                   ("logo", d.get("logo_file"), d.get("remove_logo"))):
            if new:
                setattr(c, field, new)
                setattr(c, f"{field}_type", image_type(new))
            elif remove:
                setattr(c, field, None)
                setattr(c, f"{field}_type", "")
        c.branding_version += 1
        c.save(update_fields=["login_heading", "login_text", "login_image", "login_image_type", "logo", "logo_type",
                              "branding_version"])
        return c


@login_required
def login_screen(request, pk=None):
    """A company's administrator changes their own screen; the owner of the main company can change every one (pk)."""
    if pk:
        company = get_object_or_404(Company, pk=pk)
    else:
        company = Company.objects.filter(pk=request.company.pk).first() if request.company else tenancy.host()
    if company is None:
        raise Http404
    form = LoginScreenForm(request.POST or None, request.FILES or None, instance=company)
    if request.method == "POST" and form.is_valid():
        form.save()
        audit(request, "change", "sign-in screen", company.name)
        messages.success(request, "Sign-in screen saved.")
        return redirect(request.path)
    return render(request, "companies/login_screen.html", {
        "nav": "companies" if pk else "settings", "c": company, "form": form, "own": not pk,
        "address": request.build_absolute_uri(reverse("login_company", args=[company.slug]))})


# ---------------------------------------------------------------------------
# Companies (owner of the main company only, see URL_PERMISSIONS)
# ---------------------------------------------------------------------------
class CompanyForm(_Styled, forms.ModelForm):
    admin_username = forms.CharField(label="Username", max_length=150, validators=[get_user_model().username_validator])
    admin_name = forms.CharField(label="Name", max_length=150, required=False)
    admin_email = forms.EmailField(label="Email", required=False)
    admin_password = forms.CharField(label="First password", max_length=128, strip=False,
                                     widget=forms.TextInput(attrs={"autocomplete": "off"}),
                                     help_text="They must choose their own password when they first sign in.")
    ADMIN = ("admin_username", "admin_name", "admin_email", "admin_password")

    class Meta:
        model = Company
        fields = ["name", "slug", "active", "contact_name", "contact_email", "contact_phone", "notes"]
        labels = {"name": "Company name", "active": "Users can sign in"}
        widgets = {"notes": forms.Textarea(attrs={"rows": 2})}

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        if self.instance.pk:
            for n in ("slug", *self.ADMIN):
                del self.fields[n]
            if self.instance.is_host:
                del self.fields["active"]
        else:
            del self.fields["active"]
        self._style()

    def clean_slug(self):
        return self.cleaned_data["slug"].strip().lower()

    def clean_admin_password(self):
        pw = self.cleaned_data["admin_password"]
        validate_password(pw)
        return pw

    @property
    def company_fields(self):
        return [f for f in self if f.name not in self.ADMIN]

    @property
    def admin_fields(self):
        return [f for f in self if f.name in self.ADMIN]


def company_stats(company) -> dict:
    """Numbers from the company's own database."""
    if company.status != "ready":
        return {}
    with tenancy.use(company), scope.use(None):
        try:
            vehicles = Device.objects.exclude(model="SIMULATOR")
            fresh = timezone.now() - timedelta(seconds=settings.FLEET["STALE_AFTER_SECONDS"])
            newest = vehicles.exclude(last_packet_utc=None).order_by("-last_packet_utc").values_list("last_packet_utc", flat=True).first()
            return {"users": get_user_model().objects.filter(is_active=True).count(), "vehicles": vehicles.count(),
                    "online": vehicles.filter(last_packet_utc__gte=fresh).count(), "last": newest}
        except Exception as exc:  # noqa: BLE001 - one broken database must not hide the others
            tenancy.log.exception("cannot read the database of %s", company)
            return {"error": type(exc).__name__}


@login_required
def companies_page(request):
    rows = [{"c": c, "stats": company_stats(c),
             "stuck": c.status == "creating" and timezone.now() - c.status_utc > timedelta(minutes=10),
             "address": request.build_absolute_uri(reverse("login_company", args=[c.slug]))}
            for c in Company.objects.defer("login_image", "logo")]
    return render(request, "companies/companies.html", {
        "nav": "companies", "rows": rows, "creating": any(r["c"].status == "creating" and not r["stuck"] for r in rows)})


@login_required
def company_edit(request, pk=None):
    company = get_object_or_404(Company, pk=pk) if pk else None
    form = CompanyForm(request.POST or None, instance=company)
    if request.method == "POST" and form.is_valid():
        c = form.save(commit=False)
        if company is None:
            d = form.cleaned_data
            c.db_name = provision.database_name(c.slug)
            c.created_by = request.user.get_username()
            c.first_admin = {"username": d["admin_username"], "name": d["admin_name"], "email": d["admin_email"],
                             "password": make_password(d["admin_password"])}
            c.save()
            audit(request, "create", "company", c.name)
            provision.start(c)
            messages.success(request, f"{c.name} was added. Its database is being set up, which takes about a minute.")
        else:
            c.save()
            audit(request, "change", "company", c.name)
            messages.success(request, f"{c.name} saved.")
        return redirect("companies")
    return render(request, "companies/company_form.html", {"nav": "companies", "form": form, "c": company})


@login_required
@require_POST
def company_retry(request, pk):
    c = get_object_or_404(Company, pk=pk, is_host=False)
    if c.status != "ready":
        provision.start(c)
        messages.info(request, f"Setting up {c.name} again.")
    return redirect("companies")
