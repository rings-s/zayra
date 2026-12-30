from businesses.models import Branch, Business
from rest_framework.test import APIClient

from .conftest import at


def find(**filters):
    response = APIClient().get("/v1/public/search", filters)
    assert response.status_code == 200, response.data
    return [row["slug"] for row in response.data]


def test_filters(shop, other_shop):
    Branch.objects.filter(pk=shop.branch.pk).update(latitude=24.7, longitude=46.7)
    Branch.objects.filter(pk=other_shop.branch.pk).update(latitude=24.8, longitude=46.7)
    Business.objects.filter(pk=other_shop.business.pk).update(category=["spa"], serves=["men"])
    here = {"lat": 24.7, "lng": 46.7}
    assert find(**here) == ["lamsa", "rival"]
    assert find(**here, radius=5) == ["lamsa"]
    assert find(type="spa") == ["rival"]
    assert find(**{"for": "women"}) == ["lamsa"]
    assert find(q="riv") == ["rival"]
    assert find(max_price=100) == []


def test_rating_needs_ten_reviews(shop):
    Business.objects.update(avg_rating=4.9, total_reviews=9)
    assert find(min_rating="4.5") == []
    Business.objects.update(total_reviews=10)
    assert find(min_rating="4.5") == ["lamsa"]


def test_only_listed_shops_that_take_bookings(shop, other_shop):
    Business.objects.filter(pk=shop.business.pk).update(is_listed=False)
    other_shop.business.subscription.trial_ends_at = at(0, days=-1)
    other_shop.business.subscription.save()
    assert find() == []


def test_day_and_part(shop):
    day = at(0).date()
    [found] = APIClient().get("/v1/public/search", {"date": day, "part": "afternoon"}).data
    assert found["next_free_at"].startswith(f"{day}T09:00")  # noon in Riyadh, in UTC
    assert find(date=day, part="evening") == []
    assert isinstance(find(open_now="true"), list)
