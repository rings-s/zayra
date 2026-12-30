from django.conf import settings
from django.core.checks import Error, Tags, register


@register(Tags.security, deploy=True)
def polar_is_ready(app_configs, **kwargs):
    """`check --deploy` refuses a server where owners could not pay."""
    problems = []
    if settings.POLAR_ENVIRONMENT not in ("sandbox", "production"):
        problems.append(("E001", "POLAR_ENVIRONMENT must be sandbox or production."))
    if not settings.POLAR_ACCESS_TOKEN:
        problems.append(("E002", "POLAR_ACCESS_TOKEN is empty, so no owner can subscribe."))
    if not settings.POLAR_WEBHOOK_SECRET:
        problems.append(("E003", "POLAR_WEBHOOK_SECRET is empty, so every webhook is refused."))
    sold = set(settings.POLAR_PRODUCTS.values())
    for plan in settings.SELLABLE_PLANS:
        for interval in ("month", "year"):
            if (plan, interval) not in sold:
                name = f"POLAR_PRODUCT_{plan}_{interval}".upper()
                problems.append(("E004", f"{plan} is on sale, but {name} is empty."))
    return [Error(message, id=f"billing.{code}") for code, message in problems]
