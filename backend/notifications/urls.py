from django.urls import path

from . import views

urlpatterns = [
    path("me/devices", views.ClientDeviceView.as_view()),
    path("me/message-preferences", views.MessagePreferenceView.as_view()),
    path("webhooks/telnyx", views.TelnyxWebhookView.as_view()),
]
