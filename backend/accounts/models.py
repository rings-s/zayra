import base64
import hashlib
import secrets

import pyotp
from common.models import BaseModel
from django.conf import settings
from django.contrib.auth.base_user import AbstractBaseUser, BaseUserManager
from django.contrib.auth.models import PermissionsMixin
from django.db import models
from django.db.models.functions import Lower
from django.utils import timezone
from nacl.secret import SecretBox


class UserManager(BaseUserManager):
    def get_by_natural_key(self, username):
        return self.get(email__iexact=username)

    def create_user(self, email, password=None, **extra):
        user = self.model(email=self.normalize_email(email).lower(), **extra)
        user.set_password(password)
        user.save()
        return user

    def create_superuser(self, email, password=None, **extra):
        return self.create_user(email, password, is_staff=True, is_superuser=True, **extra)


class User(BaseModel, AbstractBaseUser, PermissionsMixin):
    """Owners, managers, receptionists and staff. Clients are `Client`, never users."""

    email = models.EmailField(unique=True)
    name = models.CharField(max_length=120)
    language = models.CharField(max_length=2, choices=settings.LANGUAGES, default="ar")
    # Set when someone uses a link we emailed. Unconfirmed accounts cannot be given access.
    email_confirmed_at = models.DateTimeField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    is_staff = models.BooleanField("can open the Zayra admin", default=False)

    # Two-step sign-in. The secret is encrypted; the last step stops a code being used twice.
    two_step_secret = models.BinaryField(null=True, editable=False)
    two_step_enabled = models.BooleanField(default=False)
    two_step_last_used = models.BigIntegerField(default=0, editable=False)

    objects = UserManager()

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = ["name"]

    class Meta:
        constraints = [models.UniqueConstraint(Lower("email"), name="unique_user_email")]

    def __str__(self):
        return self.email

    @staticmethod
    def _box():
        return SecretBox(hashlib.sha256(b"two-step:" + settings.SECRET_KEY.encode()).digest())

    def set_two_step_secret(self):
        secret = pyotp.random_base32()
        self.two_step_secret = self._box().encrypt(secret.encode())
        return secret

    def match_two_step_code(self, code):
        """Return the time step the code belongs to, or None if it is wrong or already used."""
        if not self.two_step_secret or not code:
            return None
        totp = pyotp.TOTP(self._box().decrypt(bytes(self.two_step_secret)).decode())
        now = int(timezone.now().timestamp()) // totp.interval
        for step in (now - 1, now, now + 1):
            if step > self.two_step_last_used and secrets.compare_digest(
                totp.generate_otp(step), code
            ):
                return step
        return None


class Client(BaseModel):
    """A person who books. One phone number is one client across all shops."""

    phone = models.CharField(max_length=16, unique=True, null=True, blank=True)
    name = models.CharField(max_length=120, blank=True)
    language = models.CharField(max_length=2, choices=settings.LANGUAGES, default="ar")
    phone_verified_at = models.DateTimeField(null=True, blank=True)
    # Set when Meta says this number has no WhatsApp, so we stop paying to try.
    whatsapp_unavailable_at = models.DateTimeField(null=True, blank=True)
    deleted_at = models.DateTimeField(null=True, blank=True)

    is_authenticated = True  # lets DRF permissions treat a signed-in client like a user

    def __str__(self):
        return f"Client {self.pk}"


class ClientSession(BaseModel):
    """One signed-in phone. Refresh tokens rotate; only their hashes are stored."""

    client = models.ForeignKey(Client, on_delete=models.CASCADE, related_name="sessions")
    token_hash = models.CharField(max_length=64)
    previous_token_hash = models.CharField(max_length=64, blank=True)
    rotated_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"Session {self.pk}"


class PhoneCode(BaseModel):
    phone = models.CharField(max_length=16)
    code_hash = models.CharField(max_length=64)
    ip = models.CharField(max_length=64, blank=True)
    device = models.CharField(max_length=100, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["phone", "-created_at"]),
            models.Index(fields=["created_at"]),
        ]

    def __str__(self):
        return f"Code {self.pk}"


class Membership(BaseModel):
    """What a user may do in one business. An empty branch means every branch."""

    class Role(models.TextChoices):
        OWNER = "owner"
        MANAGER = "manager"
        RECEPTIONIST = "receptionist"
        STAFF = "staff"

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="memberships")
    business = models.ForeignKey(
        "businesses.Business", on_delete=models.CASCADE, related_name="memberships"
    )
    branch = models.ForeignKey(
        "businesses.Branch", on_delete=models.CASCADE, null=True, blank=True, related_name="+"
    )
    role = models.CharField(max_length=12, choices=Role)
    # Owners always see expenses, profit and margins. A manager does only if the owner allows it.
    sees_money = models.BooleanField(default=False, db_default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "business", "branch"],
                nulls_distinct=False,
                name="one_membership_per_branch",
            ),
            models.CheckConstraint(
                condition=~models.Q(role="owner") | models.Q(branch=None),
                name="owner_covers_every_branch",
            ),
        ]

    def __str__(self):
        return f"{self.user_id} {self.role}"


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def new_token():
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")
