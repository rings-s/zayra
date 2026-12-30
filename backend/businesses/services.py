from accounts.models import Membership
from billing.plans import check_limit
from billing.services import start_trial
from common.exceptions import DomainError
from django.db import transaction
from django.utils.text import slugify

from .models import RESERVED_SLUGS, Branch, Business, new_code


def _free_slug(name):
    base = slugify(name)[:50].strip("-") or f"salon-{new_code().lower()}"
    slug = base
    while slug in RESERVED_SLUGS or Business.objects.filter(slug=slug).exists():
        slug = f"{base}-{new_code().lower()}"
    return slug


@transaction.atomic
def create_business(*, owner, branch, slug=None, **fields):
    """First-run setup: the business, its first branch, its owner and a 14-day trial."""
    if Membership.objects.filter(user=owner, role=Membership.Role.OWNER).count() >= 5:
        raise DomainError("too_many_businesses", "Contact us to add another business.")
    business = Business.objects.create(slug=slug or _free_slug(fields["name"]), **fields)
    Branch.objects.create(business=business, **branch)
    Membership.objects.create(user=owner, business=business, role=Membership.Role.OWNER)
    start_trial(business)
    return business


@transaction.atomic
def add_branch(business, **fields):
    check_limit(business, "branches", business.branches.filter(is_paused=False).count)
    from inventory.models import BranchStock, Product

    branch = Branch.objects.create(business=business, **fields)
    BranchStock.objects.bulk_create(
        BranchStock(business=business, branch=branch, product=product)
        for product in Product.objects.filter(business=business)
    )
    return branch
