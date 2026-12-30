import secrets
from zoneinfo import ZoneInfo, available_timezones

from common.models import BaseModel, BusinessModel
from common.uploads import RandomName, validate_image
from django.contrib.postgres.fields import ArrayField
from django.core.exceptions import ValidationError
from django.core.validators import (
    MaxValueValidator,
    MinValueValidator,
    RegexValidator,
    URLValidator,
)
from django.db import models

RESERVED_SLUGS = {
    *("about", "admin", "api", "app", "assets", "blog", "clients", "contact", "docs", "download"),
    *("for-clients", "for-owners", "help", "legal", "login", "logout", "media", "owners"),
    *("pricing", "privacy", "settings", "sign-up", "signup", "static", "support", "t", "terms"),
    *("v1", "webhooks", "www", "zayra"),
}
CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"  # no letters that look like numbers


def new_code():
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(6))


def validate_slug(value):
    if value in RESERVED_SLUGS:
        raise ValidationError("This link is not available.", code="reserved")


def validate_timezone(value):
    if value not in available_timezones():
        raise ValidationError("Unknown time zone.", code="timezone")


class Business(BaseModel):
    class Category(models.TextChoices):
        HAIR = "hair"
        NAILS = "nails"
        SPA = "spa"
        BARBER = "barber"

    class Serves(models.TextChoices):
        WOMEN = "women"
        MEN = "men"
        CHILDREN = "children"

    name = models.CharField(max_length=120)
    slug = models.CharField(
        max_length=60,
        unique=True,
        validators=[
            RegexValidator(r"^[a-z0-9]+(-[a-z0-9]+)*$", "Use small letters, numbers and dashes."),
            validate_slug,
        ],
    )
    # Typed by a client who installed the app from the salon's link.
    code = models.CharField(max_length=6, unique=True, default=new_code, editable=False)
    category = ArrayField(models.CharField(max_length=10, choices=Category), default=list)
    serves = ArrayField(models.CharField(max_length=10, choices=Serves), default=list)
    logo = models.ImageField(upload_to=RandomName("logos"), blank=True, validators=[validate_image])
    description = models.TextField(max_length=1000, blank=True)
    phone = models.CharField(max_length=16, blank=True)
    currency = models.CharField(max_length=3, default="SAR", editable=False)
    charges_vat = models.BooleanField(default=False)
    vat_number = models.CharField(max_length=15, blank=True)
    is_listed = models.BooleanField(default=True, help_text="Shown in Find a salon.")
    change_limit_hours = models.PositiveSmallIntegerField(
        default=2,
        validators=[MaxValueValidator(168)],
        help_text="How late clients may move or cancel by themselves.",
    )
    avg_rating = models.DecimalField(max_digits=3, decimal_places=2, default=0, editable=False)
    total_reviews = models.PositiveIntegerField(default=0, editable=False)

    class Meta:
        verbose_name_plural = "businesses"

    def __str__(self):
        return self.name

    @property
    def zone(self):
        """The first branch's time zone, for what belongs to the whole shop."""
        branch = self.branches.order_by("created_at").first()
        return branch.zone if branch else ZoneInfo("Asia/Riyadh")


class SocialLink(BusinessModel):
    class Platform(models.TextChoices):
        INSTAGRAM = "instagram"
        TIKTOK = "tiktok"
        SNAPCHAT = "snapchat"
        X = "x"

    business = models.ForeignKey(Business, on_delete=models.CASCADE, related_name="social_links")
    platform = models.CharField(max_length=10, choices=Platform)
    url = models.URLField(validators=[URLValidator(schemes=["https"])])

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["business", "platform"], name="one_link_per_platform")
        ]

    def __str__(self):
        return self.platform


class Branch(BusinessModel):
    business = models.ForeignKey(Business, on_delete=models.CASCADE, related_name="branches")
    name = models.CharField(max_length=120)
    address = models.CharField(max_length=250, blank=True)
    district = models.CharField(max_length=80, blank=True)
    city = models.CharField(max_length=80, blank=True)
    latitude = models.DecimalField(
        max_digits=9,
        decimal_places=6,
        null=True,
        blank=True,
        validators=[MinValueValidator(-90), MaxValueValidator(90)],
    )
    longitude = models.DecimalField(
        max_digits=9,
        decimal_places=6,
        null=True,
        blank=True,
        validators=[MinValueValidator(-180), MaxValueValidator(180)],
    )
    timezone = models.CharField(
        max_length=50, default="Asia/Riyadh", validators=[validate_timezone]
    )
    # Set by billing/keep.py when the plan has fewer places. Never set it by hand.
    is_paused = models.BooleanField(default=False, editable=False)

    class Meta:
        verbose_name_plural = "branches"

    def __str__(self):
        return self.name

    @property
    def zone(self):
        return ZoneInfo(self.timezone)


class Room(BusinessModel):
    """A room, chair or bed. Shops without rooms never see this."""

    branch = models.ForeignKey(Branch, on_delete=models.CASCADE, related_name="rooms")
    name = models.CharField(max_length=80)
    is_active = models.BooleanField(default=True)

    def __str__(self):
        return self.name


class BusinessClient(BusinessModel):
    """What one business knows about a client. Never shared with another business."""

    client = models.ForeignKey("accounts.Client", on_delete=models.CASCADE, related_name="+")
    name = models.CharField(max_length=120, blank=True)
    visits = models.PositiveIntegerField(default=0)
    no_shows = models.PositiveIntegerField(default=0)
    last_visit_at = models.DateTimeField(null=True, blank=True)
    notes = models.TextField(max_length=1000, blank=True)
    noted_by = models.ForeignKey(
        "accounts.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    noted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["business", "client"], name="one_record_per_business_client"
            )
        ]

    def __str__(self):
        return self.name
