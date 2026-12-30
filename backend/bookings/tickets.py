from uuid import UUID

from django.core.signing import BadSignature, Signer

_signer = Signer(salt="zayra.ticket")


def make_ticket(appointment):
    """The QR value: appointment ID and ticket version, signed. No name, phone or price."""
    return _signer.sign(f"{appointment.pk.hex}.{appointment.ticket_version}")


def read_ticket(value):
    """Return (appointment ID, version), or None if we did not sign it."""
    try:
        appointment_id, version = _signer.unsign(value).split(".")
        return UUID(appointment_id), int(version)
    except BadSignature, ValueError:
        return None
