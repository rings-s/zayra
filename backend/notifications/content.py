"""Words for each message (docs/marketing/messages.md). The shop's name comes first."""

from django.utils import translation
from django.utils.formats import date_format

from .models import Notification

Kind = Notification.Kind

PUSH = {
    Kind.BOOKING_CONFIRMED: {
        "en": "You're booked at {shop}, {day} {time}. Show your QR ticket when you arrive.",
        "ar": "تم حجزك في {shop}، {day} {time}. أظهر تذكرة QR عند وصولك.",
    },
    Kind.VISIT_REMINDER: {
        "en": "{shop} tomorrow at {time}. Still good?",
        "ar": "موعدك في {shop} غدًا {time}. هل يناسبك؟",
    },
    Kind.VISIT_TODAY: {
        "en": "See you at {time}, {shop}.",
        "ar": "نراك الساعة {time} في {shop}.",
    },
    Kind.VISIT_CHANGED: {
        "en": "{shop} moved your visit to {day} {time}. Doesn't suit you? Pick another time.",
        "ar": "غيّر {shop} موعدك إلى {day} {time}. لا يناسبك؟ اختر وقتًا آخر.",
    },
    Kind.VISIT_CANCELLED: {
        "en": "Your visit to {shop} is cancelled. Book again any time.",
        "ar": "أُلغي موعدك في {shop}. يمكنك الحجز مجددًا متى شئت.",
    },
    Kind.TIME_OFFERED: {
        "en": "{shop} has a time for you: {day} {time}. We're holding it for 10 minutes.",
        "ar": "لدى {shop} وقت لك: {day} {time}. نحجزه لك 10 دقائق.",
    },
    Kind.REQUEST_DECLINED: {
        "en": "{shop} can't do the change you asked for. Open the app to see why.",
        "ar": "لا يستطيع {shop} تنفيذ طلبك. افتح التطبيق لمعرفة السبب.",
    },
    Kind.REVIEW_REQUEST: {
        "en": "How was your visit to {shop}?",
        "ar": "كيف كانت زيارتك إلى {shop}؟",
    },
    Kind.WIN_BACK: {
        "en": "It's been a while. {shop} has free times this week.",
        "ar": "اشتقنا لك. لدى {shop} أوقات متاحة هذا الأسبوع.",
    },
    Kind.OFFER: {
        "en": "{shop}: {percent}% off {service} until {day}. See the times in the app.",
        "ar": "{shop}: خصم {percent}% على {service} حتى {day}. شاهد الأوقات في التطبيق.",
    },
}

# Every message that needs consent says how to stop it. On WhatsApp, the template's footer does.
STOP = {
    "en": "To stop these, open Profile, then Messages.",
    "ar": "لإيقاف هذه الرسائل، افتح حسابي ثم الرسائل.",
}
SELECTED_SERVICES = {"en": "selected services", "ar": "خدمات مختارة"}
# What a client may answer on WhatsApp to stop them.
STOP_WORDS = {"stop", "unsubscribe", "إيقاف", "ايقاف", "أوقف", "اوقف", "الغاء", "إلغاء"}

# Body parameters of each approved WhatsApp template, in order: {{1}}, {{2}}, {{3}}.
# A kind that is not listed is never sent by WhatsApp.
WHATSAPP_PARAMETERS = {
    Kind.BOOKING_CONFIRMED: ["shop", "day", "time"],
    Kind.VISIT_REMINDER: ["shop", "time"],
    Kind.VISIT_TODAY: ["shop", "time"],
    Kind.VISIT_CHANGED: ["shop", "day", "time"],
    Kind.VISIT_CANCELLED: ["shop"],
    Kind.TIME_OFFERED: ["shop", "day", "time"],
    Kind.WIN_BACK: ["shop"],
    Kind.OFFER: ["shop", "percent", "service", "day"],
}


def values(notification, language):
    found = {"shop": notification.business.name}
    appointment = notification.appointment
    if appointment:
        local = appointment.start_at.astimezone(appointment.branch.zone)
        with translation.override(language):
            found["day"] = date_format(local, "l j F")
            found["time"] = date_format(local, "g:i A")
    offer = notification.campaign and notification.campaign.offer
    if offer:
        services = list(offer.services.all()[:2])
        found["percent"] = str(offer.percent)
        found["service"] = services[0].name if len(services) == 1 else SELECTED_SERVICES[language]
        with translation.override(language):
            found["day"] = date_format(offer.end_on, "l j F")
    return found


def push_text(notification, language):
    text = PUSH[notification.kind][language].format(**values(notification, language))
    if notification.kind in Notification.MARKETING:
        text += f"\n{STOP[language]}"
    return text


def whatsapp_template(name, language, parameters, *, button=None):
    components = [
        {"type": "body", "parameters": [{"type": "text", "text": text} for text in parameters]}
    ]
    if button:
        components.append(
            {
                "type": "button",
                "sub_type": "url",
                "index": 0,
                "parameters": [{"type": "text", "text": button}],
            }
        )
    return {
        "type": "template",
        "template": {"name": name, "language": {"code": language}, "components": components},
    }


def visit_template(notification, language):
    found = values(notification, language)
    parameters = [found[name] for name in WHATSAPP_PARAMETERS[notification.kind]]
    # The button opens the visit, or the shop's page when there is no visit.
    button = str(notification.appointment_id or notification.business.slug)
    return whatsapp_template(notification.kind, language, parameters, button=button)
