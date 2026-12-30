from common.private_files import private_file
from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import include, path
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView

v1 = [
    path("", include("accounts.urls")),
    path("", include("businesses.urls")),
    path("", include("staff.urls")),
    path("", include("bookings.urls")),
    path("", include("notifications.urls")),
    path("", include("reviews.urls")),
    path("", include("billing.urls")),
    path("", include("audit.urls")),
    path("", include("finance.urls")),
    path("", include("inventory.urls")),
    path("", include("growth.urls")),
    path("files/<str:token>", private_file, name="private-file"),
]

urlpatterns = [path("admin/", admin.site.urls), path("v1/", include(v1))]

if settings.DEBUG:
    urlpatterns += [
        path("v1/schema", SpectacularAPIView.as_view(), name="schema"),
        path("v1/docs", SpectacularSwaggerView.as_view(url_name="schema"), name="docs"),
        *static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT),
    ]
