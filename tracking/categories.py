"""Vehicle categories (/categories/): group vehicles, and give users access to a whole category."""
from __future__ import annotations

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from companies import tenancy

from .access import audit
from .fleet import _Styled
from .models import Device, UserProfile, VehicleCategory

NO_CATEGORY = "Default"


class CategoryForm(_Styled, forms.ModelForm):
    vehicles = forms.ModelMultipleChoiceField(Device.objects.all(), required=False, widget=forms.CheckboxSelectMultiple)

    class Meta:
        model = VehicleCategory
        fields = ["name", "description", "color"]
        widgets = {"color": forms.TextInput(attrs={"type": "color", "class": "form-control form-control-sm form-control-color"})}

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.fields["vehicles"].queryset = Device.objects.exclude(model="SIMULATOR").select_related("category").order_by("name")
        self.fields["vehicles"].label_from_instance = lambda d: d.name + (f" · {d.plate}" if d.plate else "") + (
            f" (now in {d.category.name})" if d.category_id and d.category_id != self.instance.pk else "")
        if self.instance.pk:
            self.initial["vehicles"] = self.instance.devices.all()
        self._style()

    def save(self, commit=True):
        with tenancy.atomic():
            c = super().save()
            chosen = self.cleaned_data["vehicles"]
            c.devices.exclude(pk__in=[d.pk for d in chosen]).update(category=None, group=NO_CATEGORY)
            Device.objects.filter(pk__in=[d.pk for d in chosen]).update(category=c, group=c.name)
        return c


@login_required
def categories_page(request):
    users: dict[int, list] = {}
    for p in UserProfile.objects.filter(all_vehicles=False, user__is_active=True).select_related("user").prefetch_related("categories"):
        for c in p.categories.all():
            users.setdefault(c.pk, []).append(p.user.username)
    rows = [{"c": c, "vehicles": list(c.devices.exclude(model="SIMULATOR")), "users": users.get(c.pk, [])}
            for c in VehicleCategory.objects.all()]
    return render(request, "tracking/categories.html", {
        "nav": "categories", "rows": rows,
        "without": Device.objects.filter(category=None).exclude(model="SIMULATOR")})


@login_required
def category_edit(request, pk=None):
    c = get_object_or_404(VehicleCategory, pk=pk) if pk else None
    form = CategoryForm(request.POST or None, instance=c)
    if request.method == "POST" and form.is_valid():
        saved = form.save()
        audit(request, "change" if c else "create", "category", f"{saved.name}: {saved.devices.count()} vehicle(s)")
        messages.success(request, f"{saved.name} saved.")
        return redirect("categories")
    return render(request, "tracking/category_form.html", {"nav": "categories", "form": form, "c": c})


@login_required
@require_POST
def category_delete(request, pk):
    c = get_object_or_404(VehicleCategory, pk=pk)
    with tenancy.atomic():
        c.devices.update(group=NO_CATEGORY)
        c.delete()
    audit(request, "delete", "category", c.name)
    messages.success(request, f"{c.name} deleted. Its vehicles are now without a category.")
    return redirect("categories")
