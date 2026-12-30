from celery import shared_task
from django.utils import timezone

from . import services
from .models import Notification, TelnyxEvent


@shared_task
def send_notification(notification_id):
    services.send(notification_id)


@shared_task
def send_due():
    """Reminders whose time has come, and anything the queue missed."""
    due = Notification.objects.filter(
        status=Notification.Status.QUEUED, send_after__lte=timezone.now()
    ).order_by("send_after")
    for pk in due.values_list("pk", flat=True)[:500]:
        send_notification.delay(str(pk))


@shared_task
def check_push_delivery():
    services.check_push_delivery()


@shared_task(bind=True, max_retries=5)
def process_telnyx_event(self, event_id):
    event = TelnyxEvent.objects.filter(event_id=event_id, processed_at=None).first()
    if event is None:
        return
    known = services.apply_delivery_update(event.data)
    if not known and self.request.retries < self.max_retries:
        # The update can arrive before we saved the message ID.
        raise self.retry(countdown=10 * 2**self.request.retries)
    event.processed_at = timezone.now()
    event.save(update_fields=["processed_at"])
