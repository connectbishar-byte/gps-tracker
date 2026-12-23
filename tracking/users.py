"""Users and roles of the current company (/users/). Who may see which vehicles is set per user."""
from __future__ import annotations

from django import forms
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.contrib.auth.password_validation import validate_password
from django.db.models import Count
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST
from rest_framework.authtoken.models import Token

from companies import tenancy

from . import access
from .access import audit
from .fleet import _Styled
from .models import Device, Role, UserProfile, VehicleCategory


def _role_permissions(role: Role) -> frozenset:
    return access.ALL if role.is_admin else access.ALL & set(role.permissions)


def _grantable_roles(actor) -> list[int]:
    """Nobody can hand out more than they have themselves."""
    mine = access.permissions_of(actor)
    return [r.pk for r in Role.objects.all() if _role_permissions(r) <= mine]


def may_edit(actor, target) -> bool:
    if target.is_superuser and not actor.is_superuser:
        return False
    return access.permissions_of(target) <= access.permissions_of(actor)


class UserForm(_Styled, forms.ModelForm):
    phone = forms.CharField(max_length=30, required=False)
    role = forms.ModelChoiceField(Role.objects.all(), empty_label="Choose a role")
    all_vehicles = forms.TypedChoiceField(
        label="Vehicle access", choices=[("1", "All vehicles"), ("0", "Only the categories and vehicles ticked below")],
        coerce=lambda v: v == "1", widget=forms.RadioSelect, initial="1")
    categories = forms.ModelMultipleChoiceField(VehicleCategory.objects.all(), required=False, widget=forms.CheckboxSelectMultiple)
    vehicles = forms.ModelMultipleChoiceField(Device.objects.all(), required=False, widget=forms.CheckboxSelectMultiple)
    password = forms.CharField(label="First password", max_length=128, strip=False,
                               widget=forms.TextInput(attrs={"autocomplete": "off"}),
                               help_text="At least 8 characters. They choose their own password when they first sign in.")

    class Meta:
        model = get_user_model()
        fields = ["username", "first_name", "last_name", "email", "is_active"]
        labels = {"is_active": "Can sign in"}
        help_texts = {"username": "", "is_active": ""}

    def __init__(self, *a, actor=None, **kw):
        super().__init__(*a, **kw)
        self.actor = actor
        self.fields["vehicles"].queryset = Device.objects.exclude(model="SIMULATOR").order_by("name")
        self.fields["vehicles"].label_from_instance = lambda d: f"{d.name} · {d.plate}" if d.plate else d.name
        self.fields["role"].queryset = Role.objects.filter(pk__in=_grantable_roles(actor))
        if self.instance.pk:
            del self.fields["password"]
            p = access.profile_of(self.instance)
            if p:
                self.initial.update(phone=p.phone, role=p.role_id, all_vehicles="1" if p.all_vehicles else "0",
                                    categories=p.categories.all(), vehicles=p.vehicles.all())
            else:
                self.initial["all_vehicles"] = "1" if access.sees_all_vehicles(self.instance) else "0"
            if self.instance.is_superuser:
                for n in ("role", "all_vehicles", "categories", "vehicles", "is_active"):
                    del self.fields[n]
        else:
            del self.fields["is_active"]
        self._style()
        if "all_vehicles" in self.fields:
            self.fields["all_vehicles"].widget.attrs["class"] = "form-check-input"

    def clean_password(self):
        pw = self.cleaned_data["password"]
        validate_password(pw)
        return pw

    def clean(self):
        c = super().clean()
        if c.get("all_vehicles") is False and not c.get("categories") and not c.get("vehicles"):
            self.add_error("all_vehicles", "Tick at least one category or vehicle, or choose All vehicles.")
        if self.instance.pk and self.instance.pk == self.actor.pk and not self.actor.is_superuser:
            p = access.profile_of(self.actor)
            if (not c.get("is_active", True) or c.get("all_vehicles") is False
                    or (c.get("role") and p and c["role"].pk != p.role_id)):
                raise forms.ValidationError("You cannot take away your own access. Ask another administrator.")
        return c

    def save(self, commit=True):
        c = self.cleaned_data
        with tenancy.atomic():
            u = super().save(commit=False)
            new = not u.pk
            if new:
                u.set_password(c["password"])
            role = c.get("role")
            if role and not role.is_admin:
                u.is_staff = False  # left over from before roles existed: opened the Django admin site
            u.save()
            p, _ = UserProfile.objects.get_or_create(user=u, defaults={"created_by": self.actor.get_username(),
                                                                       "all_vehicles": u.is_superuser})
            p.phone = c.get("phone", "")
            if role:
                p.role, p.all_vehicles = role, c["all_vehicles"]
            if new:
                p.must_change_password = True
            p.save()
            if role:
                p.categories.set([] if p.all_vehicles else c["categories"])
                p.vehicles.set([] if p.all_vehicles else c["vehicles"])
            if not u.is_active:
                Token.objects.filter(user=u).delete()
        access.forget(u)
        return u


def access_text(user) -> str:
    """"All vehicles", or what a limited user was given."""
    if access.sees_all_vehicles(user):
        return "All vehicles"
    p = access.profile_of(user)
    if p is None:
        return "No vehicles"
    names = [c.name for c in p.categories.all()] + [d.name for d in p.vehicles.all()]
    return ", ".join(names) or "No vehicles"


@login_required
def users_page(request):
    rows = [{"u": u, "role": access.role_name(u), "access": access_text(u), "editable": may_edit(request.user, u)}
            for u in get_user_model().objects.order_by("-is_active", "username")]
    return render(request, "tracking/users.html", {"nav": "users", "tab": "users", "rows": rows})


@login_required
def user_edit(request, pk=None):
    u = get_object_or_404(get_user_model(), pk=pk) if pk else None
    if u and not may_edit(request.user, u):
        return access.denied(request, "users.manage")
    form = UserForm(request.POST or None, instance=u, actor=request.user)
    if request.method == "POST" and form.is_valid():
        saved = form.save()
        audit(request, "change" if u else "create", "user",
              f"{saved.username}: {access.role_name(saved)}, {access_text(saved)}{'' if saved.is_active else ', cannot sign in'}")
        messages.success(request, f"{saved.username} saved.")
        return redirect("users")
    return render(request, "tracking/user_form.html", {"nav": "users", "form": form, "u": u})


@login_required
@require_POST
def user_password(request, pk):
    u = get_object_or_404(get_user_model(), pk=pk)
    if not may_edit(request.user, u):
        return access.denied(request, "users.manage")
    if u.pk == request.user.pk:
        return redirect("password_change")
    pw = request.POST.get("password") or ""
    try:
        validate_password(pw, u)
    except forms.ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
        return redirect("user_edit", pk=pk)
    u.set_password(pw)
    u.save(update_fields=["password"])
    Token.objects.filter(user=u).delete()
    p, created = UserProfile.objects.get_or_create(user=u, defaults={
        "role": access.admin_role() if u.is_staff else None, "all_vehicles": access.sees_all_vehicles(u)})
    p.must_change_password = True
    p.save(update_fields=["must_change_password"])
    audit(request, "change", "user password", u.username)
    messages.success(request, f"New password set for {u.username}. They must change it when they next sign in.")
    return redirect("users")


# ---------------------------------------------------------------------------
# Roles
# ---------------------------------------------------------------------------
class RoleForm(_Styled, forms.ModelForm):
    class Meta:
        model = Role
        fields = ["name", "description"]

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._style()


@login_required
def roles_page(request):
    mine = access.permissions_of(request.user)
    rows = []
    for r in Role.objects.annotate(n=Count("profiles")):
        have = _role_permissions(r)
        rows.append({"r": r, "n": r.n, "count": len(have), "total": len(access.ALL),
                     "labels": [label for key, label in access.LABELS.items() if key in have],
                     "editable": not r.is_admin and have <= mine})
    return render(request, "tracking/roles.html", {"nav": "users", "tab": "roles", "rows": rows})


@login_required
def role_edit(request, pk=None):
    role = get_object_or_404(Role, pk=pk) if pk else None
    mine = access.permissions_of(request.user)
    if role and (role.is_admin or not _role_permissions(role) <= mine):
        return access.denied(request, "users.manage")
    form = RoleForm(request.POST or None, instance=role)
    chosen = set(request.POST.getlist("permissions")) if request.method == "POST" else set(role.permissions if role else [])
    if request.method == "POST" and form.is_valid():
        r = form.save(commit=False)
        keys = chosen & mine
        keys |= {k.rsplit(".", 1)[0] + ".view" for k in keys if k.rsplit(".", 1)[0] + ".view" in access.ALL}
        own = access.profile_of(request.user)
        if role and own and own.role_id == role.pk and "users.manage" not in keys and not request.user.is_superuser:
            form.add_error(None, "This is your own role. Without “Users and roles” you would lock yourself out.")
        else:
            r.permissions = sorted(keys)
            r.save()
            audit(request, "change" if role else "create", "role", f"{r.name}: {', '.join(r.permissions)}")
            messages.success(request, f"Role {r.name} saved.")
            return redirect("roles")
    sections = [{"name": name, "items": [{"key": k, "label": label, "on": k in chosen, "allowed": k in mine,
                                          "wide": k in access.COMPANY_WIDE} for k, label in items]}
                for name, items in access.PERMISSIONS]
    return render(request, "tracking/role_form.html", {"nav": "users", "form": form, "r": role, "sections": sections})


@login_required
@require_POST
def role_delete(request, pk):
    role = get_object_or_404(Role, pk=pk)
    if role.is_admin or not _role_permissions(role) <= access.permissions_of(request.user):
        return access.denied(request, "users.manage")
    if role.profiles.exists():
        messages.error(request, f"{role.name} is still used by {role.profiles.count()} user(s). Give them another role first.")
    else:
        role.delete()
        audit(request, "delete", "role", role.name)
        messages.success(request, f"Role {role.name} deleted.")
    return redirect("roles")
