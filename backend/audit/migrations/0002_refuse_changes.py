from django.db import migrations


class Migration(migrations.Migration):
    """Nobody can edit the activity log, not even from the admin or a shell."""

    dependencies = [("audit", "0001_initial")]

    operations = [
        migrations.RunSQL(
            """
            CREATE FUNCTION refuse_audit_change() RETURNS trigger AS $$
            BEGIN
                RAISE EXCEPTION 'The activity log cannot be changed.';
            END;
            $$ LANGUAGE plpgsql;
            CREATE TRIGGER audit_log_is_final BEFORE UPDATE OR DELETE ON audit_auditlog
            FOR EACH ROW EXECUTE FUNCTION refuse_audit_change();
            """,
            """
            DROP TRIGGER audit_log_is_final ON audit_auditlog;
            DROP FUNCTION refuse_audit_change();
            """,
        )
    ]
