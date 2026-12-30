from django.urls import path

from .views import ActivityViewSet

urlpatterns = [
    path("businesses/<uuid:business_id>/activity", ActivityViewSet.as_view({"get": "list"})),
]
