from django.db import migrations


def move_trials_to_pro(apps, schema_editor):
    apps.get_model("billing", "Subscription").objects.filter(
        status="trialing", plan="starter", polar_subscription_id=""
    ).update(plan="pro")


class Migration(migrations.Migration):
    """The free trial includes Pro. Trials already running get it too."""

    dependencies = [("billing", "0002_owner_notices")]

    operations = [migrations.RunPython(move_trials_to_pro, migrations.RunPython.noop)]
