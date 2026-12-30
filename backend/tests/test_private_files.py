"""A receipt shows what a shop spends. Its address must not work for whoever finds it."""

import io

import pytest
from django.core import signing
from finance.models import Expense
from PIL import Image
from rest_framework.test import APIClient

from .conftest import at, signed_in, url


@pytest.fixture
def receipt(shop, owner_api, settings, tmp_path):
    from django.core.files.storage import storages

    settings.MEDIA_ROOT = tmp_path / "media"
    settings.STORAGES = {
        **settings.STORAGES,
        "private": {
            "BACKEND": "common.private_files.PrivateStorage",
            "OPTIONS": {"location": str(tmp_path / "private")},
        },
    }
    field = Expense._meta.get_field("receipt_photo")
    before, field.storage = field.storage, storages["private"]
    photo = io.BytesIO()
    Image.new("RGB", (4, 4)).save(photo, "PNG")
    photo.seek(0)
    photo.name = "my name.png"
    category = owner_api.post(url(shop, "expense-categories"), {"name": "Taxi"}).data["id"]
    made = owner_api.post(
        url(shop, "expenses"),
        {
            "amount": "50",
            "category": category,
            "paid_from": "bank",
            "date": f"{at(10, days=0):%Y-%m-%d}",
            "receipt_photo": photo,
        },
        format="multipart",
    )
    assert made.status_code == 201, made.data
    yield made.data["receipt_photo"], tmp_path, made.data["id"]
    field.storage = before


def test_the_link_opens_the_photo_and_is_not_public(receipt):
    link, folder, _ = receipt
    answer = APIClient().get(link)
    assert answer.status_code == 200 and answer["Content-Type"] == "image/png"
    assert "no-store" in answer["Cache-Control"]
    assert len(list((folder / "private").rglob("*.png"))) == 1
    assert not list((folder / "media").rglob("*.png"))
    assert "my name" not in link and "receipts" not in link


def test_the_link_ends(receipt, monkeypatch):
    import time

    link, *_ = receipt
    later = time.time() + 11 * 60
    monkeypatch.setattr("django.core.signing.time.time", lambda: later)
    assert APIClient().get(link).status_code == 404


@pytest.mark.parametrize("name", ["../../settings.py", "receipts/nothing.png"])
def test_made_up_links_fail(receipt, name):
    assert APIClient().get(f"/v1/files/{signing.dumps(name)}").status_code == 404
    token = signing.dumps("receipts/nothing.png", salt="private-file")
    assert APIClient().get(f"/v1/files/{token}").status_code == 404


def test_another_business_gets_no_link(receipt, shop, other_shop):
    *_, expense = receipt
    found = signed_in(other_shop.owner).get(url(shop, f"expenses/{expense}"))
    assert found.status_code == 404
