from .models import Subscription


def takes_bookings(branch):
    return not branch.is_paused and has_access(branch.business)


def has_access(business):
    """May this shop take new bookings and make changes?"""
    try:
        return business.subscription.has_access
    except Subscription.DoesNotExist:
        return False
