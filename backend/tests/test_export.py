"""The owner can take their data and leave, whatever the plan says."""

import csv
import io
import zipfile

import pytest
from accounts.services import delete_client
from audit.models import AuditLog
from billing.models import Subscription
from businesses.models import BusinessClient
from django.utils import timezone

from .conftest import at, make_client, make_visit, member, url


def export(api, shop):
    answer = api.post(url(shop, "export"))
    assert answer.status_code == 200
    assert answer["Content-Disposition"].startswith('attachment; filename="zayra-lamsa-')
    with zipfile.ZipFile(io.BytesIO(b"".join(answer.streaming_content))) as archive:
        assert archive.testzip() is None
        return {
            name.removesuffix(".csv"): list(
                csv.reader(io.StringIO(archive.read(name).decode("utf-8-sig")))
            )
            for name in archive.namelist()
        }


@pytest.fixture
def english(shop):
    shop.owner.language = "en"
    shop.owner.save()


def test_everything_is_there_in_local_time(shop, english, owner_api, client):
    make_visit(shop, client, at(10))
    files = export(owner_api, shop)
    assert set(files) == {
        *("clients", "visits", "services", "team", "reviews", "products", "purchases", "money"),
        *("stamps", "offers"),
    }
    assert files["clients"][1][:2] == ["Noura Ali", "+966500000001"]
    visit = dict(zip(*files["visits"], strict=True))
    assert visit["Start"] == f"{at(10):%Y-%m-%d} 10:00"
    assert (visit["Client"], visit["Status"], visit["Price"]) == (
        "Noura Ali",
        "confirmed",
        "200.00",
    )
    assert files["team"][1][0] == "Sara" and files["services"][1][0] == "Haircut"


def test_arabic_owner_gets_arabic(shop, owner_api, client):
    make_visit(shop, client)
    visits = export(owner_api, shop)["visits"]
    assert dict(zip(*visits, strict=True))["الحالة"] == "مؤكد"


def test_works_after_the_plan_ends_and_is_logged(shop, owner_api):
    Subscription.objects.update(trial_ends_at=timezone.now())
    export(owner_api, shop)
    assert AuditLog.objects.get().action == "data.exported"


@pytest.mark.parametrize("role", ["manager", "receptionist", "staff"])
def test_only_the_owner(shop, role):
    assert member(shop, role).post(url(shop, "export")).status_code == 403
    assert not AuditLog.objects.exists()


def test_no_other_shop_and_no_deleted_client(shop, other_shop, english, owner_api, client):
    make_visit(shop, client)
    make_visit(other_shop, make_client("+966500000002", "Rival Client"))
    delete_client(client)
    files = export(owner_api, shop)
    assert len(files["clients"]) == 1  # titles only
    visit = dict(zip(*files["visits"], strict=True))
    assert (visit["Client"], visit["Phone"]) == ("", "")
    assert "Rival" not in str(files)


def test_a_client_name_never_runs_as_a_formula(shop, owner_api, client):
    make_visit(shop, client)
    BusinessClient.objects.update(name='=HYPERLINK("http://x")')
    assert export(owner_api, shop)["clients"][1][0].startswith("'=")
