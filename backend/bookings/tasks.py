from celery import shared_task

from . import services


@shared_task
def expire_holds():
    services.expire_holds()


@shared_task
def expire_requests():
    services.expire_requests()
