import datetime

from django.db import migrations


def add_saudi_vat(apps, schema_editor):
    VatRate = apps.get_model("finance", "VatRate")
    for rate, start in ((5, datetime.date(2018, 1, 1)), (15, datetime.date(2020, 7, 1))):
        VatRate.objects.get_or_create(valid_from=start, defaults={"rate": rate})


class Migration(migrations.Migration):
    """Money and stock history is final, and a finished month takes no new rows."""

    dependencies = [("finance", "0002_initial"), ("inventory", "0001_initial")]

    operations = [
        migrations.RunPython(add_saudi_vat, migrations.RunPython.noop),
        migrations.RunSQL(
            """
            CREATE FUNCTION refuse_history_change() RETURNS trigger AS $$
            BEGIN
                RAISE EXCEPTION 'Money and stock history cannot be changed. Add a reversing row.';
            END;
            $$ LANGUAGE plpgsql;
            CREATE TRIGGER ledger_is_final BEFORE UPDATE OR DELETE ON finance_ledgerentry
            FOR EACH ROW EXECUTE FUNCTION refuse_history_change();
            CREATE TRIGGER payments_are_final BEFORE UPDATE OR DELETE ON finance_payment
            FOR EACH ROW EXECUTE FUNCTION refuse_history_change();
            CREATE TRIGGER stock_history_is_final BEFORE UPDATE OR DELETE ON inventory_stockmovement
            FOR EACH ROW EXECUTE FUNCTION refuse_history_change();

            CREATE FUNCTION refuse_closed_month() RETURNS trigger AS $$
            BEGIN
                -- Closing takes the exclusive side of this lock (finance.services.close_month).
                PERFORM pg_advisory_xact_lock_shared(
                    hashtextextended('period:' || NEW.business_id, 0));
                IF EXISTS (
                    SELECT 1 FROM finance_accountingperiod
                    WHERE business_id = NEW.business_id
                    AND month = date_trunc('month', NEW.date)::date
                ) THEN
                    RAISE EXCEPTION 'This month is finished and takes no new rows.';
                END IF;
                RETURN NEW;
            END;
            $$ LANGUAGE plpgsql;
            CREATE TRIGGER ledger_month_is_open BEFORE INSERT ON finance_ledgerentry
            FOR EACH ROW EXECUTE FUNCTION refuse_closed_month();
            """,
            """
            DROP TRIGGER ledger_month_is_open ON finance_ledgerentry;
            DROP FUNCTION refuse_closed_month();
            DROP TRIGGER stock_history_is_final ON inventory_stockmovement;
            DROP TRIGGER payments_are_final ON finance_payment;
            DROP TRIGGER ledger_is_final ON finance_ledgerentry;
            DROP FUNCTION refuse_history_change();
            """,
        ),
    ]
