"""Every owner endpoint, called by another business and by roles without permission."""

import re
import uuid

import pyotp
import pytest
from accounts.models import Membership, User
from audit.models import AuditLog
from billing.models import Subscription
from businesses.models import Branch
from django.contrib.auth.tokens import default_token_generator
from django.db import DatabaseError, connection, transaction
from django.urls import URLPattern, get_resolver
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework.test import APIClient

from .conftest import at, make_client, make_staff, make_visit, member, signed_in, url


def owner_routes():
    def walk(patterns, prefix=""):
        for item in patterns:
            path = prefix + re.sub(r"^\^|\$$|\\Z$", "", str(item.pattern))
            if isinstance(item, URLPattern):
                actions = getattr(item.callback, "actions", None)
                if "<uuid:business_id>" in path:
                    methods = actions or item.callback.view_class.http_method_names
                    yield from ((path, method) for method in methods)
            else:
                yield from walk(item.url_patterns, path)

    return sorted(set(walk(get_resolver().url_patterns)))


def test_we_found_the_owner_routes():
    assert len(owner_routes()) > 35


@pytest.mark.parametrize(("path", "method"), owner_routes())
def test_another_business_gets_404(shop, other_shop, path, method):
    path = path.replace("<uuid:business_id>", str(shop.business.pk))
    path = re.sub(r"\(\?P<\w+>(\[[^\]]*\]\+?|[^)]*)(\{\d+\})?\)", str(uuid.uuid4()), path)
    assert "(" not in path and "<" not in path
    response = getattr(signed_in(other_shop.owner), method)(f"/{path}")
    assert response.status_code == 404
    assert getattr(APIClient(), method)(f"/{path}").status_code == 403


def test_foreign_keys_must_be_ours(shop, other_shop, owner_api):
    body = {
        "branch": shop.branch.pk,
        "service": other_shop.service.pk,
        "start_at": at(10),
        "client_name": "X",
    }
    response = owner_api.post(url(shop, "appointments"), body)
    assert response.status_code == 400 and "service" in response.data["fields"]
    body = {"name": "X", "branch": other_shop.branch.pk}
    assert "branch" in owner_api.post(url(shop, "staff"), body).data["fields"]
    foreign = url(shop, f"staff/{other_shop.staff.pk}")
    assert owner_api.get(foreign).status_code == 404


@pytest.mark.parametrize(
    ("role", "path", "allowed"),
    [
        ("manager", "staff", True),
        ("manager", "reviews", True),
        ("manager", "members", False),
        ("manager", "billing", False),
        ("manager", "activity", False),
        ("receptionist", "clients", True),
        ("receptionist", "reviews", False),
        ("receptionist", "billing", False),
        ("staff", "appointments", True),
        ("staff", "members", False),
    ],
)
def test_roles(shop, role, path, allowed):
    response = member(shop, role).get(url(shop, path))
    assert response.status_code == (200 if allowed else 403)


def test_branch_manager_stays_in_their_branch(shop, client):
    second = Branch.objects.create(business=shop.business, name="Malqa")
    far = make_staff(shop, "Far", branch=second)
    make_visit(shop, client)
    api = member(shop, "manager", branch=second)
    assert [row["id"] for row in api.get(url(shop, "staff")).data["results"]] == [str(far.pk)]
    assert api.get(url(shop, "appointments")).data["results"] == []
    assert api.get(url(shop, "clients")).data["results"] == []
    refused = api.post(url(shop, "staff"), {"name": "X", "branch": shop.branch.pk})
    assert "branch" in refused.data["fields"]
    # Services and prices are shared by every branch.
    body = {"name": "Color", "duration_minutes": 30, "price": 1}
    assert api.post(url(shop, "services"), body).status_code == 403


def test_removed_member_loses_access_at_once(shop, owner_api):
    api = member(shop, "receptionist")
    assert api.get(url(shop, "appointments")).status_code == 200
    found = Membership.objects.get(role="receptionist")
    assert owner_api.delete(url(shop, f"members/{found.pk}")).status_code == 204
    assert api.get(url(shop, "appointments")).status_code == 404
    last = Membership.objects.get()
    assert owner_api.delete(url(shop, f"members/{last.pk}")).data["code"] == "last_owner"


def test_invite_and_choose_password(
    shop, owner_api, mailoutbox, django_capture_on_commit_callbacks
):
    body = {
        "email": "desk@lamsa.test",
        "name": "Desk",
        "role": "receptionist",
        "branch": shop.branch.pk,
    }
    with django_capture_on_commit_callbacks(execute=True):
        assert owner_api.post(url(shop, "members"), body).status_code == 201
    [email] = mailoutbox
    uid, token = re.search(r"uid=([^&]+)&token=(\S+)", email.body).groups()
    api = APIClient()
    answer = {"uid": uid, "token": token, "password": "correct-horse-9"}
    assert api.post("/v1/auth/set-password", answer).status_code == 204
    assert api.post("/v1/auth/set-password", answer).data["code"] == "link_expired"
    login = {"email": "Desk@Lamsa.test", "password": "correct-horse-9"}
    assert api.post("/v1/auth/login", login).status_code == 200


def test_unconfirmed_account_cannot_be_given_access(shop, owner_api, mailoutbox):
    User.objects.create_user("victim@x.test", "attacker-pass-1", name="Attacker")
    body = {"email": "victim@x.test", "name": "V", "role": "manager"}
    assert owner_api.post(url(shop, "members"), body).data["code"] == "email_not_confirmed"
    assert Membership.objects.count() == 1 and len(mailoutbox) == 1


def test_two_step_sign_in(shop, settings):
    settings.REQUIRE_OWNER_TWO_STEP = True
    api = APIClient()
    login = {"email": shop.owner.email, "password": "long-pass-123"}
    assert api.post("/v1/auth/login", login).status_code == 200
    assert api.get(url(shop, "billing")).data["code"] == "two_step_required"
    secret = api.post("/v1/auth/two-step").data["secret"]
    code = pyotp.TOTP(secret).now()
    assert api.put("/v1/auth/two-step", {"code": code}).data["two_step_enabled"]
    assert api.get(url(shop, "billing")).status_code == 200
    fresh = APIClient()
    assert fresh.post("/v1/auth/login", login).data["code"] == "two_step_code_needed"
    # The setup already spent this code.
    assert fresh.post("/v1/auth/login", {**login, "code": code}).data["code"] == "wrong_code"
    User.objects.update(two_step_last_used=0)
    assert fresh.post("/v1/auth/login", {**login, "code": code}).status_code == 200


def test_sign_in_needs_csrf(shop):
    api = APIClient(enforce_csrf_checks=True)
    login = {"email": shop.owner.email, "password": "long-pass-123"}
    assert api.post("/v1/auth/login", login).status_code == 403
    token = api.get("/v1/auth/csrf").data["csrf_token"]
    assert api.post("/v1/auth/login", login, headers={"X-CSRFToken": token}).status_code == 200


def test_client_token_does_not_open_the_dashboard(shop, client_api):
    assert client_api.get(url(shop, "appointments")).status_code == 403
    assert signed_in(shop.owner).get("/v1/me").status_code == 401


def test_plan_limits(shop, owner_api):
    Subscription.objects.update(plan="starter")
    extra = {"name": "Second", "timezone": "Asia/Riyadh"}
    assert owner_api.post(url(shop, "branches"), extra).data["code"] == "plan_limit"
    for n in range(4):
        make_staff(shop, f"S{n}")
    body = {"name": "Sixth", "branch": shop.branch.pk}
    assert owner_api.post(url(shop, "staff"), body).data["code"] == "plan_limit"


def test_activity_log_is_recorded_and_final(shop, owner_api):
    owner_api.patch(url(shop, f"services/{shop.service.pk}"), {"price": "250.00"})
    owner_api.patch(url(shop, f"staff/{shop.staff.pk}"), {"commission_rate": "30.00"})
    rows = owner_api.get(url(shop, "activity")).data["results"]
    assert {row["action"] for row in rows} == {"service.price_changed", "staff.commission_changed"}
    with pytest.raises(DatabaseError, match="cannot be changed"), transaction.atomic():
        AuditLog.objects.update(action="nothing")
    with pytest.raises(DatabaseError), transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("DELETE FROM audit_auditlog")


def test_first_run_setup(db):
    api = APIClient()
    person = {"email": "new@x.test", "name": "Mona", "password": "correct-horse-9"}
    assert api.post("/v1/auth/sign-up", person).status_code == 201
    body = {"name": "Glow", "slug": "app", "branch": {"name": "Main"}}
    assert "slug" in api.post("/v1/businesses", body).data["fields"]
    made = api.post("/v1/businesses", {"name": "صالون لمسة", "branch": {"name": "Main"}})
    assert made.status_code == 201, made.data
    base = f"/v1/businesses/{made.data['id']}"
    branch = api.get(f"{base}/branches").data["results"][0]["id"]
    service = api.post(
        f"{base}/services", {"name": "Cut", "duration_minutes": 30, "price": 90}
    ).data["id"]
    staff = api.post(
        f"{base}/staff", {"name": "Huda", "branch": branch, "services": [service]}
    ).data["id"]
    week = [
        {"day_of_week": day, "start_time": "10:00", "end_time": "14:00", "buffer_minutes": 0}
        for day in range(7)
    ]
    assert len(api.put(f"{base}/staff/{staff}/schedule", week).data["schedule"]) == 7
    clash = [*week, {"day_of_week": 1, "start_time": "13:00", "end_time": "15:00"}]
    assert api.put(f"{base}/staff/{staff}/schedule", clash).data["code"] == "shifts_overlap"
    free = api.get(
        f"/v1/public/branches/{branch}/availability",
        {"service": service, "date": at(0).date()},
    )
    assert len(free.data) == 15


def test_public_pages_never_leak(shop, client):
    make_visit(shop, client)
    api, slug = APIClient(), shop.business.slug
    pages = [
        api.get(f"/v1/public/businesses/{slug}{part}")
        for part in ("", "/services", "/staff", "/reviews")
    ]
    pages.append(api.get("/v1/public/search"))
    for page in pages:
        assert page.status_code == 200
        for secret in ("commission", "no_shows", "cost", client.phone, "vat_number"):
            assert secret not in page.content.decode()
    code = api.get(f"/v1/public/businesses/by-code/{shop.business.code.lower()}")
    assert code.data["slug"] == slug


def test_password_link_does_not_reveal_accounts(shop, mailoutbox):
    api = APIClient()
    known = api.post("/v1/auth/password-link", {"email": shop.owner.email})
    unknown = api.post("/v1/auth/password-link", {"email": "nobody@x.test"})
    assert known.status_code == unknown.status_code == 202
    assert len(mailoutbox) == 1


def test_old_password_link_dies_with_the_password(shop):
    uid = urlsafe_base64_encode(force_bytes(shop.owner.pk))
    token = default_token_generator.make_token(shop.owner)
    shop.owner.set_password("something-else-1")
    shop.owner.last_login = timezone.now()
    shop.owner.save()
    body = {"uid": uid, "token": token, "password": "correct-horse-9"}
    assert APIClient().post("/v1/auth/set-password", body).status_code == 400


def test_deleting_a_client_keeps_the_visit(shop, client, client_api):
    visit = make_visit(shop, client, at(10, days=3))
    client_api.put("/v1/me/devices", {"push_token": "ExponentPushToken[abc]", "platform": "ios"})
    assert client.devices.count() == 1
    assert client_api.delete("/v1/me").status_code == 204
    client.refresh_from_db()
    visit.refresh_from_db()
    assert (client.phone, client.name, client.devices.count()) == (None, "", 0)
    assert visit.status == "cancelled"
    assert client_api.get("/v1/me").status_code == 401
    assert make_client().pk != client.pk  # the number can start again
