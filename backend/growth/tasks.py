import logging

from billing.access import has_access
from billing.plans import has_feature
from celery import shared_task

from .campaigns import send_automatic
from .models import WinBackSettings

logger = logging.getLogger(__name__)


@shared_task
def send_win_backs():
    """Once a day, for shops that turned it on."""
    for settings in WinBackSettings.objects.filter(is_on=True).select_related(
        "business__subscription"
    ):
        try:
            if has_access(settings.business) and has_feature(settings.business, "offers"):
                send_automatic(settings)
        except Exception:  # one shop's problem must not stop the others
            logger.exception("Could not send win-backs")
