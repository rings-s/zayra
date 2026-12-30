import hashlib
import hmac
import logging
import secrets
from datetime import timedelta
from urllib.parse import urlencode

from audit.services import record
from common.exceptions import DomainError
from common.locks import lock_name
from django.conf import settings
from django.contrib.auth.tokens import default_token_generator
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.db import IntegrityError, transaction
from django.utils import timezone, translation
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from notifications.sender import MessageError, send_sign_in_code

from .models import Client, ClientSession, Membership, PhoneCode, User, new_token, token_hash

logger = logging.getLogger(__name__)

CODE_LIFETIME = timedelta(minutes=5)
CODE_RESEND_AFTER = timedelta(seconds=60)
CODE_MAX_ATTEMPTS = 5
CODES_PER_HOUR = {"phone": 5, "ip": 20, "device": 10}
SESSION_LIFETIME = timedelta(days=90)
# On weak internet the app may never receive its new token, so the old one works a little longer.
ROTATION_GRACE = timedelta(seconds=60)


# --- Clients: phone codes ---------------------------------------------------------------


def _code_hash(phone, code):
    message = f"{phone}:{code}".encode()
    return hmac.new(settings.SECRET_KEY.encode(), message, hashlib.sha256).hexdigest()


def request_phone_code(phone, *, ip="", device="", language="ar"):
    """Send a sign-in code by WhatsApp, within the limits that stop cost abuse."""
    now = timezone.now()
    with transaction.atomic():
        # One request at a time per phone, so parallel calls cannot slip past the limits.
        lock_name(f"phone-code:{phone}")
        recent = PhoneCode.objects.filter(created_at__gt=now - timedelta(hours=1))
        latest = recent.filter(phone=phone).order_by("-created_at").first()
        if latest and latest.created_at > now - CODE_RESEND_AFTER:
            wait = int((latest.created_at + CODE_RESEND_AFTER - now).total_seconds()) + 1
            raise DomainError(
                "code_just_sent",
                "We just sent a code. Wait a moment before asking again.",
                status=429,
                fields={"retry_after": wait},
            )
        for field, value in (("phone", phone), ("ip", ip), ("device", device)):
            if value and recent.filter(**{field: value}).count() >= CODES_PER_HOUR[field]:
                raise DomainError(
                    "too_many_codes", "Too many codes. Try again in an hour.", status=429
                )
        sent_today = PhoneCode.objects.filter(created_at__gt=now - timedelta(days=1)).count()
        if sent_today >= settings.OTP_DAILY_LIMIT:
            logger.error("Daily limit for sign-in codes reached")
            raise _codes_unavailable()
        code = f"{secrets.randbelow(10**6):06}"
        row = PhoneCode.objects.create(
            phone=phone,
            code_hash=_code_hash(phone, code),
            ip=ip,
            device=device,
            expires_at=now + CODE_LIFETIME,
        )
    try:
        send_sign_in_code(phone, code, language)
    except MessageError as error:
        # Cancel the code but keep the row, so failures still count towards the limits.
        PhoneCode.objects.filter(pk=row.pk).update(expires_at=now)
        raise _codes_unavailable() from error


def _codes_unavailable():
    return DomainError(
        "codes_unavailable", "We can't send codes right now. Call the shop to book.", status=503
    )


def verify_phone_code(phone, code):
    """Check a code. Returns the verified client."""
    with transaction.atomic():
        row = (
            PhoneCode.objects.select_for_update()
            .filter(phone=phone, used_at=None, expires_at__gt=timezone.now())
            .order_by("-created_at")
            .first()
        )
        valid = False
        if row and row.attempts < CODE_MAX_ATTEMPTS:
            row.attempts += 1
            valid = hmac.compare_digest(row.code_hash, _code_hash(phone, code))
            if valid:
                row.used_at = timezone.now()
            row.save(update_fields=["attempts", "used_at"])
        if valid:
            client, _ = Client.objects.get_or_create(phone=phone)
            if client.phone_verified_at is None:
                client.phone_verified_at = timezone.now()
                client.save(update_fields=["phone_verified_at"])
            return client
    # Raised outside the transaction, so the failed attempt is saved.
    raise DomainError("wrong_code", "That code is wrong or has expired.", status=400)


# --- Clients: sessions ------------------------------------------------------------------


def start_session(client):
    """Return the new session and its refresh token."""
    token = new_token()
    session = ClientSession.objects.create(
        client=client, token_hash=token_hash(token), expires_at=timezone.now() + SESSION_LIFETIME
    )
    return session, f"{session.pk.hex}.{token}"


def refresh_session(refresh_token):
    """Swap a refresh token for a new one. An old token used again signs that phone out."""
    session_id, _, token = refresh_token.partition(".")
    now = timezone.now()
    reused = False
    with transaction.atomic():
        try:
            session = ClientSession.objects.select_for_update().get(
                pk=session_id, revoked_at=None, expires_at__gt=now
            )
        except ClientSession.DoesNotExist, ValueError, ValidationError:
            raise _signed_out() from None
        presented = token_hash(token)
        current = hmac.compare_digest(session.token_hash, presented)
        previous = hmac.compare_digest(session.previous_token_hash, presented)
        if not current and not previous:
            raise _signed_out()
        if previous and session.rotated_at < now - ROTATION_GRACE:
            session.revoked_at = now
            session.save(update_fields=["revoked_at"])
            reused = True
        else:
            fresh = new_token()
            if current:
                session.previous_token_hash = session.token_hash
                session.rotated_at = now
            session.token_hash = token_hash(fresh)
            session.expires_at = now + SESSION_LIFETIME
            session.save()
    if reused:
        raise _signed_out()
    return session, f"{session.pk.hex}.{fresh}"


def _signed_out():
    return DomainError("signed_out", "Sign in again.", status=401)


def sign_out_everywhere(client):
    client.sessions.filter(revoked_at=None).update(revoked_at=timezone.now())


@transaction.atomic
def delete_client(client):
    """Remove personal details. Visits stay, without them, so the shop's records still add up."""
    from bookings.services import cancel_all_for_client
    from businesses.models import BusinessClient
    from growth.models import ReferralCode
    from notifications.models import MessagePreference

    cancel_all_for_client(client)
    PhoneCode.objects.filter(phone=client.phone).delete()
    client.devices.all().delete()
    sign_out_everywhere(client)
    BusinessClient.objects.filter(client=client).update(name="", notes="")
    MessagePreference.objects.filter(client=client).delete()
    ReferralCode.objects.filter(client=client).delete()
    client.phone = None
    client.name = ""
    client.phone_verified_at = None
    client.deleted_at = timezone.now()
    client.save()


# --- Owners and staff -------------------------------------------------------------------


def use_two_step_code(user, code):
    """Spend a code. Two requests with the same code cannot both succeed."""
    step = user.match_two_step_code(code)
    if step is None:
        return False
    spent = User.objects.filter(pk=user.pk, two_step_last_used__lt=step).update(
        two_step_last_used=step
    )
    return bool(spent)


def send_password_link(user, *, invited_to=None):
    query = urlencode(
        {
            "uid": urlsafe_base64_encode(force_bytes(user.pk)),
            "token": default_token_generator.make_token(user),
        }
    )
    link = f"{settings.DASHBOARD_URL}/set-password?{query}"
    arabic = user.language == "ar"
    if invited_to:
        subject = f"دعوة للانضمام إلى {invited_to}" if arabic else f"Join {invited_to} on Zayra"
        body = "اختر كلمة مرور لتبدأ:" if arabic else "Choose a password to start:"
    else:
        subject = "كلمة مرور جديدة" if arabic else "Choose a new password"
        body = "استخدم هذا الرابط:" if arabic else "Use this link:"
    with translation.override(user.language):
        send_mail(" ".join(subject.split()), f"{body}\n{link}", None, [user.email])


def add_member(*, access, email, name, role, branch=None, staff=None, sees_money=False):
    """Give someone access. New people get an email with a link to choose a password."""
    user = User.objects.filter(email__iexact=email).first()
    if user and user.email_confirmed_at is None:
        # Anyone can sign up with an address they do not own. Prove it before opening a business.
        send_password_link(user)
        raise DomainError(
            "email_not_confirmed",
            "We emailed this person a link. Add them again after they open it.",
        )
    return _add_member(
        access=access,
        user=user,
        email=email,
        name=name,
        role=role,
        branch=branch,
        staff=staff,
        sees_money=sees_money,
    )


@transaction.atomic
def _add_member(*, access, user, email, name, role, branch, staff, sees_money):
    invited = user is None
    if invited:
        user = User.objects.create_user(email, None, name=name, language=access.user.language)
    try:
        with transaction.atomic():
            member = Membership.objects.create(
                user=user,
                business=access.business,
                branch=branch,
                role=role,
                sees_money=sees_money,
            )
    except IntegrityError:
        raise DomainError("already_member", "This person already has access here.") from None
    if staff:
        if staff.user_id and staff.user_id != user.pk:
            raise DomainError("staff_linked", "This staff member already has a sign-in.")
        staff.user = user
        staff.save(update_fields=["user"])
    record(
        access,
        "member.added",
        member,
        after={"role": role, "branch": branch and branch.pk, "sees_money": sees_money},
    )
    if invited:
        transaction.on_commit(lambda: send_password_link(user, invited_to=access.business.name))
    return member


@transaction.atomic
def change_member(*, access, member, role, branch, sees_money=False):
    before = {
        "role": member.role,
        "branch": member.branch_id,
        "sees_money": member.sees_money,
    }
    if member.role == Membership.Role.OWNER and role != Membership.Role.OWNER:
        _require_another_owner(member)
    member.role, member.branch, member.sees_money = role, branch, sees_money
    try:
        with transaction.atomic():
            member.save(update_fields=["role", "branch", "sees_money"])
    except IntegrityError:
        raise DomainError("already_member", "This person already has access here.") from None
    record(
        access,
        "member.changed",
        member,
        before=before,
        after={"role": role, "branch": branch and branch.pk, "sees_money": sees_money},
    )
    return member


@transaction.atomic
def remove_member(*, access, member):
    """Access ends at once: every request reads memberships again."""
    if member.role == Membership.Role.OWNER:
        _require_another_owner(member)
    record(access, "member.removed", member, before={"role": member.role, "user": member.user_id})
    member.delete()


def _require_another_owner(member):
    owners = Membership.objects.select_for_update().filter(
        business=member.business_id, role=Membership.Role.OWNER
    )
    if len(owners) < 2:
        raise DomainError("last_owner", "A business needs at least one owner.")
