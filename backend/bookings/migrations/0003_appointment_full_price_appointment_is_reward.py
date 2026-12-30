from django.db import migrations, models

HELP = "Before an offer or a reward."


class Migration(migrations.Migration):
    dependencies = [("bookings", "0002_alter_appointment_branch")]

    operations = [
        migrations.AddField(
            model_name="appointment",
            name="full_price",
            field=models.DecimalField(
                decimal_places=2, help_text=HELP, max_digits=10, null=True
            ),
        ),
        # No visit had an offer before this, so its price was the full one.
        migrations.RunSQL(
            "UPDATE bookings_appointment SET full_price = price", migrations.RunSQL.noop
        ),
        migrations.AlterField(
            model_name="appointment",
            name="full_price",
            field=models.DecimalField(decimal_places=2, help_text=HELP, max_digits=10),
        ),
        migrations.AddField(
            model_name="appointment",
            name="is_reward",
            field=models.BooleanField(default=False, editable=False),
        ),
    ]
