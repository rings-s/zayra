from datetime import timedelta

import jwt
from django.conf import settings
from django.utils import timezone
from drf_spectacular.extensions import OpenApiAuthenticationExtension
from rest_framework import authentication, exceptions, permissions

from .models import Client, ClientSession

ACCESS_LIFETIME = timedelta(minutes=15)
AUDIENCE = "zayra-client"


def make_access_token(session):
    now = timezone.now()
    claims = {"sid": str(session.pk), "aud": AUDIENCE, "iat": now, "exp": now + ACCESS_LIFETIME}
    return jwt.encode(claims, settings.SECRET_KEY, algorithm="HS256")


class ClientAuthentication(authentication.BaseAuthentication):
    """Short-lived access token for the client app. A signed-out session stops working at once."""

    def authenticate_header(self, request):
        return "Bearer"

    def authenticate(self, request):
        header = authentication.get_authorization_header(request).split()
        if not header or header[0].lower() != b"bearer":
            return None
        if len(header) != 2:
            raise exceptions.AuthenticationFailed()
        try:
            claims = jwt.decode(
                header[1], settings.SECRET_KEY, algorithms=["HS256"], audience=AUDIENCE
            )
        except jwt.InvalidTokenError as error:
            raise exceptions.AuthenticationFailed() from error
        session = (
            ClientSession.objects.select_related("client")
            .filter(pk=claims["sid"], revoked_at=None, client__deleted_at=None)
            .first()
        )
        if session is None:
            raise exceptions.AuthenticationFailed()
        return session.client, session


class ClientAuthenticationScheme(OpenApiAuthenticationExtension):
    target_class = ClientAuthentication
    name = "clientToken"

    def get_security_definition(self, auto_schema):
        return {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"}


class IsClient(permissions.BasePermission):
    def has_permission(self, request, view):
        return isinstance(request.user, Client)
