from django.core.validators import RegexValidator
from django.db import models
from django.utils import timezone


class Company(models.Model):
    """
    One customer of this installation. Each company has a database of its own with its users, vehicles, tracker data and
    settings; this table (in the main database only) says which database belongs to which company, and holds what its
    sign-in screen looks like. The main company (is_host) lives in the main database.
    """
    STATUSES = [("creating", "Being set up"), ("ready", "Ready"), ("failed", "Needs attention")]

    slug = models.CharField("Company code", max_length=31, unique=True, validators=[
        RegexValidator(r"^[a-z][a-z0-9-]{1,30}$", "Use 2-31 small letters, digits or dashes, starting with a letter.")],
        help_text="Used in the sign-in address, /login/<code>/. It cannot be changed later.")
    name = models.CharField(max_length=120)
    is_host = models.BooleanField(default=False, editable=False)
    db_name = models.CharField(max_length=300, blank=True, editable=False, help_text="Database name (or SQLite file)")
    active = models.BooleanField(default=True, help_text="Off: nobody of this company can sign in. Tracker data is still stored.")
    status = models.CharField(max_length=10, choices=STATUSES, default="creating", editable=False)
    status_detail = models.TextField(blank=True, editable=False)
    status_utc = models.DateTimeField(default=timezone.now, editable=False)
    contact_name = models.CharField(max_length=120, blank=True)
    contact_email = models.EmailField(blank=True)
    contact_phone = models.CharField(max_length=30, blank=True)
    notes = models.TextField(blank=True)
    first_admin = models.JSONField(default=dict, blank=True, editable=False,
                                   help_text="First administrator (password hashed), until the database is ready")
    created_utc = models.DateTimeField(default=timezone.now, editable=False)
    created_by = models.CharField(max_length=150, blank=True, editable=False)

    # sign-in screen
    login_heading = models.CharField("Heading", max_length=80, blank=True)
    login_text = models.CharField("Text under the heading", max_length=200, blank=True)
    login_image = models.BinaryField(null=True, blank=True)
    login_image_type = models.CharField(max_length=20, blank=True, editable=False)
    logo = models.BinaryField(null=True, blank=True)
    logo_type = models.CharField(max_length=20, blank=True, editable=False)
    branding_version = models.PositiveIntegerField(default=1, editable=False)

    class Meta:
        ordering = ["-is_host", "name"]
        verbose_name_plural = "companies"

    def __str__(self):
        return self.name

    @property
    def usable(self) -> bool:
        return self.active and self.status == "ready"
