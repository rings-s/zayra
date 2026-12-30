"""A smaller plan pauses the extra branches and people. It never deletes or stops a visit."""

import pytest
from audit.models import AuditLog
from billing import services
from billing.keep import fit_to_plan
from billing.models import Subscription
from bookings.tickets import make_ticket
from businesses.models import Branch, Room
from django.db import transaction
from staff.models import Staff

from .conftest import at, make_client, make_staff, make_visit, member, signed_in, url, visit_now
from .test_billing_polar import polar, sub  # noqa: F401
from .test_booking import run_together

PRODUCTS = {
    "prod_1": ("starter", "month"),
    "prod_2": ("pro", "month"),
    "prod_3": ("business", "month"),
}


@pytest.fixture(autouse=True)
def products(settings):
    settings.POLAR_PRODUCTS = PRODUCTS


@pytest.fixture
def pays_for(shop, polar, django_capture_on_commit_callbacks):  # noqa: F811
    def pay(plan):
        [product] = [key for key, value in PRODUCTS.items() if value[0] == plan]
        polar.has(shop.business, sub("active", product_id=product))
        with django_capture_on_commit_callbacks(execute=True):
            services.sync_subscription(shop.business.pk)

    return pay


@pytest.fixture
def team(shop):
    """8 people, as a Pro trial allows. The newest one has a visit."""
    people = [shop.staff, *(make_staff(shop, f"S{n}") for n in range(7))]
    make_visit(shop, make_client("+966500000070"), staff=people[-1])
    return people


def paused(model=Staff):
    return set(model.objects.filter(is_paused=True).values_list("name", flat=True))


def test_staff_over_the_limit_are_paused_and_the_owner_is_told(
    shop, team, pays_for, owner_api, mailoutbox
):
    shop.owner.language = "en"
    shop.owner.save()
    pays_for("starter")
    # The oldest stay, except that someone with visits goes before someone without.
    assert paused() == {"S3", "S4", "S5"}
    [mail] = mailoutbox
    assert "paused" in mail.subject and "5 staff" in mail.body
    pays_for("starter")
    assert len(mailoutbox) == 1
    assert owner_api.get(url(shop, "billing")).data["needs_choice"] is True


def test_nothing_happens_when_everyone_fits(shop, pays_for, owner_api, mailoutbox):
    pays_for("starter")
    assert paused() == set() and mailoutbox == []
    assert owner_api.get(url(shop, "billing")).data["needs_choice"] is False


def test_a_bigger_plan_brings_everyone_back(shop, team, pays_for):
    pays_for("starter")
    pays_for("pro")
    assert paused() == set()


def test_the_owner_chooses(shop, team, pays_for, owner_api):
    pays_for("starter")
    path = url(shop, "billing/keep")
    found = owner_api.get(path).data
    assert (found["limits"], len(found["staff"])) == ({"branches": 1, "staff": 5}, 8)
    assert {row["name"]: row["upcoming_visits"] for row in found["staff"]}["S6"] == 1
    body = {"branches": [shop.branch.pk], "staff": [person.pk for person in team[3:7]]}
    chosen = owner_api.put(path, body)
    assert chosen.status_code == 200, chosen.data
    assert paused() == {"Sara", "S0", "S1", "S6"} and chosen.data["needs_choice"] is False
    assert AuditLog.objects.get().action == "plan.kept_changed"
    # The nightly check respects the choice, and the place left free.
    pays_for("starter")
    assert paused() == {"Sara", "S0", "S1", "S6"}


def test_the_choice_has_rules(shop, other_shop, team, pays_for, owner_api):
    pays_for("starter")
    path = url(shop, "billing/keep")
    here = {"branches": [shop.branch.pk]}
    six = [person.pk for person in team[:6]]
    assert owner_api.put(path, {**here, "staff": six}).data["code"] == "plan_limit"
    theirs = owner_api.put(path, {**here, "staff": [other_shop.staff.pk]})
    assert theirs.status_code == 400 and "staff" in theirs.data["fields"]
    assert owner_api.put(path, {"branches": [], "staff": []}).status_code == 400
    assert member(shop, "manager").put(path, {**here, "staff": []}).status_code == 403


def test_a_paused_person_takes_nothing_new_but_finishes_their_visits(
    shop, team, pays_for, owner_api, client, client_api
):
    person = team[4]
    booked = visit_now(shop, client, staff=person)
    Staff.objects.filter(pk=person.pk).update(is_paused=True)
    names = [row["name"] for row in client_api.get("/v1/public/businesses/lamsa/staff").data]
    assert person.name not in names
    query = {"service": shop.service.pk, "date": at(12).date(), "staff": person.pk}
    free = client_api.get(f"/v1/public/branches/{shop.branch.pk}/availability", query)
    assert free.status_code == 404
    body = {
        "branch": shop.branch.pk,
        "service": shop.service.pk,
        "staff": person.pk,
        "start_at": at(12).isoformat(),
        "client_name": "Noura",
    }
    assert "staff" in owner_api.post(url(shop, "appointments"), body).data["fields"]
    path = url(shop, f"staff/{person.pk}")
    assert owner_api.patch(path, {"name": "New"}).data["code"] == "staff_paused"
    assert owner_api.put(f"{path}/schedule", [], format="json").data["code"] == "staff_paused"
    # The visit they already have goes on.
    scan = {"appointment": booked.pk}
    assert owner_api.post(url(shop, "check-ins"), scan).status_code == 200
    done = owner_api.post(url(shop, f"appointments/{booked.pk}/complete"))
    assert done.data["status"] == "completed"
    # Someone who left frees nothing and needs no place.
    assert owner_api.patch(path, {"is_active": False}).data["is_paused"] is False


def test_a_new_person_waits_for_a_free_place(shop, team, pays_for, owner_api):
    pays_for("starter")
    body = {"name": "Ninth", "branch": shop.branch.pk}
    assert owner_api.post(url(shop, "staff"), body).data["code"] == "plan_limit"
    owner_api.patch(url(shop, f"staff/{shop.staff.pk}"), {"is_active": False})
    assert owner_api.post(url(shop, "staff"), body).status_code == 201


@pytest.fixture
def second(shop):
    """A second branch with one person and more visits than the first."""
    branch = Branch.objects.create(business=shop.business, name="Malqa")
    person = make_staff(shop, "Huda")
    Staff.objects.filter(pk=person.pk).update(branch=branch)
    make_visit(shop, make_client("+966500000071"))
    return branch


def test_a_paused_branch_takes_nothing_new(shop, second, pays_for, owner_api, client, client_api):
    pays_for("business")
    pays_for("pro")
    assert paused(Branch) == {"Malqa"} and paused() == {"Huda"}
    page = client_api.get("/v1/public/businesses/lamsa").data
    assert [row["name"] for row in page["branches"]] == ["Olaya"]
    assert "is_paused" not in page["branches"][0]
    query = {"service": shop.service.pk, "date": at(12).date()}
    free = client_api.get(f"/v1/public/branches/{second.pk}/availability", query)
    assert free.data["code"] == "not_taking_bookings"
    for path, body in (
        ("staff", {"name": "New"}),
        ("rooms", {"name": "New"}),
        ("expenses", {"amount": 5, "date": "2026-01-01"}),
        ("purchases", {"items": []}),
    ):
        answer = owner_api.post(url(shop, path), {**body, "branch": second.pk})
        assert answer.data["code"] == "branch_paused", path
    answer = owner_api.patch(url(shop, f"branches/{second.pk}"), {"name": "New"})
    assert answer.data["code"] == "branch_paused"
    room = Room.objects.create(business=shop.business, branch=second, name="Room")
    answer = owner_api.patch(url(shop, f"rooms/{room.pk}"), {"name": "New"})
    assert answer.data["code"] == "branch_paused"


def test_a_visit_in_a_paused_branch_is_finished_and_paid(shop, second, pays_for, owner_api, client):
    person = Staff.objects.get(name="Huda")
    make_staff(shop, "Mona")
    visit = visit_now(shop, client, branch=second, staff=person)
    pays_for("pro")
    assert paused(Branch) == {"Malqa"}
    scan = {"token": make_ticket(visit), "branch": second.pk}
    assert owner_api.post(url(shop, "check-ins"), scan).status_code == 200
    assert owner_api.post(url(shop, f"appointments/{visit.pk}/complete")).status_code == 200
    paid = owner_api.post(
        url(shop, f"appointments/{visit.pk}/payments"), {"method": "cash", "amount": 200}
    )
    assert paid.status_code == 201, paid.data


def test_moving_someone_out_of_a_paused_branch(shop, second, pays_for, owner_api):
    pays_for("pro")
    person = Staff.objects.get(name="Huda")
    path = url(shop, "billing/keep")
    body = {"branches": [shop.branch.pk], "staff": [shop.staff.pk, person.pk]}
    assert owner_api.put(path, body).data["code"] == "staff_in_paused_branch"
    moved = owner_api.patch(url(shop, f"staff/{person.pk}"), {"branch": shop.branch.pk})
    assert moved.status_code == 200, moved.data
    assert owner_api.put(path, body).status_code == 200 and paused() == set()


def test_search_hides_a_paused_branch(shop, client_api):
    path = "/v1/public/search"
    assert len(client_api.get(path, {"sort": "best_rated"}).data) == 1
    Branch.objects.update(is_paused=True)
    assert client_api.get(path, {"sort": "best_rated"}).data == []
    assert Subscription.objects.get().has_access


@pytest.mark.django_db(transaction=True)
def test_nobody_slips_in_while_the_plan_shrinks(shop, owner_api):
    for n in range(4):
        make_staff(shop, f"S{n}")
    owner = shop.owner

    def shrink():
        with transaction.atomic():
            subscription = Subscription.objects.select_for_update().get()
            subscription.plan = "starter"
            subscription.save()
            fit_to_plan(subscription, plan_changed=True)

    def add(n):
        body = {"name": f"New {n}", "branch": shop.branch.pk}
        return signed_in(owner).post(url(shop, "staff"), body).status_code

    run_together([shrink, *(lambda n=n: add(n) for n in range(5))])
    assert Staff.objects.bookable().count() == 5
