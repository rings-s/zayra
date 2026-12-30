from django.db import connection


def lock_name(name):
    """Hold a name until the transaction ends, when there is no row to lock yet."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", [name])
