from django.core.exceptions import PermissionDenied
from django.http import Http404
from rest_framework import exceptions
from rest_framework.views import exception_handler as drf_exception_handler


class DomainError(exceptions.APIException):
    """A business rule said no. Apps translate by `code`; `message` is a fallback."""

    def __init__(self, code, message, *, status=409, fields=None):
        super().__init__(detail=message, code=code)
        self.code = code
        self.status_code = status
        self.fields = fields or {}


def exception_handler(exc, context):
    """Give every error one shape: {"code", "message", "fields"}."""
    response = drf_exception_handler(exc, context)
    if response is None:
        return None
    fields = {}
    if isinstance(exc, DomainError):
        code, message, fields = exc.code, str(exc.detail), exc.fields
    elif isinstance(exc, exceptions.ValidationError):
        code, message = "invalid", "Some fields need another look."
        fields = exc.detail if isinstance(exc.detail, dict) else {"non_field_errors": exc.detail}
    elif isinstance(exc, Http404):
        code, message = "not_found", "Not found."
    elif isinstance(exc, PermissionDenied):
        code, message = "permission_denied", "You do not have access to this."
    else:
        code, message = getattr(exc.detail, "code", exc.default_code), str(exc.detail)
        if isinstance(exc, exceptions.Throttled) and exc.wait:
            fields = {"retry_after": int(exc.wait) + 1}
    response.data = {"code": code, "message": message, "fields": fields}
    return response
