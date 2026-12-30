"""Receipts and purchase photos. Only a link that ends after ten minutes opens one."""

import mimetypes

from django.core import signing
from django.core.files.storage import FileSystemStorage, storages
from django.http import FileResponse, Http404
from django.urls import reverse

LINK_SECONDS = 10 * 60
SALT = "private-file"


class PrivateStorage(FileSystemStorage):
    """Kept outside MEDIA_ROOT, so no web server rule can publish these by accident."""

    def url(self, name):
        return reverse("private-file", args=[signing.dumps(name, salt=SALT, compress=True)])


def private_storage():
    return storages["private"]


def private_file(request, token):
    """The link itself is the permission: only people who may see the record are given one."""
    try:
        name = signing.loads(token, salt=SALT, max_age=LINK_SECONDS)
        file = private_storage().open(name)
    except signing.BadSignature, FileNotFoundError:
        raise Http404 from None
    kind = mimetypes.guess_type(name)[0] or "application/octet-stream"
    return FileResponse(
        file,
        content_type=kind,
        headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        },
    )
