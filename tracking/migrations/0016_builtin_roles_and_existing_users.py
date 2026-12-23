from django.conf import settings
from django.db import migrations

VIEW = ["map.view", "history.view", "drive.view", "reports.view", "scores.view", "vehicles.view", "maintenance.view",
        "dispatch.view", "geofences.view", "alerts.view", "incidents.view", "records.view", "connectivity.view"]
ROLES = [
    ("Administrator", "Everything in this company", True, []),
    ("Fleet manager", "Runs the fleet: vehicles, drivers, maintenance, jobs, zones and alerts", False,
     VIEW + ["history.manage", "drive.manage", "vehicles.manage", "drivers.manage", "categories.manage", "maintenance.manage",
             "dispatch.manage", "geofences.manage", "alerts.manage", "incidents.manage"]),
    ("Dispatcher", "Live map, jobs and incidents", False,
     ["map.view", "history.view", "reports.view", "vehicles.view", "dispatch.view", "dispatch.manage", "geofences.view",
      "incidents.view", "incidents.manage"]),
    ("Viewer", "Looks at everything, changes nothing", False, VIEW),
    ("Driver", "Car view and own jobs", False, ["drive.view", "dispatch.view"]),
]
RAW = ("Viewer with raw data", "Viewer who may also open raw data and the port terminal", False, VIEW + ["raw.view"])
COLOURS = ["#0ea5e9", "#14b8a6", "#f59e0b", "#8b5cf6", "#ef4444", "#22c55e", "#ec4899", "#64748b"]


def forwards(apps, schema_editor):
    db = schema_editor.connection.alias
    Role = apps.get_model("tracking", "Role").objects.using(db)
    Profile = apps.get_model("tracking", "UserProfile").objects.using(db)
    User = apps.get_model(*settings.AUTH_USER_MODEL.split(".")).objects.using(db)
    roles = {}
    for name, text, admin, keys in ROLES:
        roles[name] = Role.create(name=name, description=text, is_admin=admin, permissions=sorted(keys))
    # Staff ran the site; the others could look at every vehicle (and close incidents, which now needs a role that allows it)
    for u in User.all():
        if u.is_staff or u.is_superuser:
            role = roles["Administrator"]
        elif u.groups.filter(name="raw_data").exists():
            role = roles.get(RAW[0]) or Role.create(name=RAW[0], description=RAW[1], is_admin=False, permissions=sorted(RAW[3]))
            roles[RAW[0]] = role
        else:
            role = roles["Viewer"]
        Profile.create(user_id=u.pk, role=role, all_vehicles=True)
    # The free-text vehicle groups become categories
    Device = apps.get_model("tracking", "Device").objects.using(db)
    Category = apps.get_model("tracking", "VehicleCategory").objects.using(db)
    made = {}
    for d in Device.exclude(model="SIMULATOR").order_by("group"):
        name = (d.group or "").strip()
        if name.lower() in ("", "default"):
            continue
        cat = made.get(name.lower())
        if cat is None:
            cat = made[name.lower()] = Category.create(name=name, color=COLOURS[len(made) % len(COLOURS)])
        Device.filter(pk=d.pk).update(category_id=cat.pk, group=cat.name)


class Migration(migrations.Migration):
    dependencies = [("tracking", "0015_roles_categories_access"), ("auth", "0012_alter_user_first_name_max_length")]
    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
