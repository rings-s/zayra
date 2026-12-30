"""The owner's data as a ZIP of CSV files, which open in Excel. Available after cancelling too."""

import csv
import io
import re
import tempfile
import zipfile

from audit.services import record
from bookings.models import Appointment, Service
from django.db import transaction
from django.db.models import OuterRef, Subquery
from finance.models import LedgerEntry
from growth.models import LoyaltyStamp, Offer
from inventory.models import BranchStock, PurchaseItem
from inventory.stock import to_packs
from reviews.models import Review
from staff.models import Staff

from .models import BusinessClient

IN_MEMORY = 5 * 1024 * 1024

YES_NO = {"en": ("no", "yes"), "ar": ("لا", "نعم")}
LABELS_AR = {
    "pending": "بانتظار التأكيد",
    "confirmed": "مؤكد",
    "checked_in": "وصل",
    "in_progress": "جارٍ",
    "completed": "مكتمل",
    "cancelled": "ملغى",
    "no_show": "لم يحضر",
    "app": "التطبيق",
    "reception": "الاستقبال",
}


def _label(field):
    def read(obj, language):
        value = getattr(obj, field)
        return LABELS_AR[value] if language == "ar" else value.replace("_", " ")

    return read


MONEY_TYPES = {
    "income": ("money in", "دخل"),
    "refund": ("refund", "مبلغ معاد"),
    "commission": ("commission earned", "عمولة مستحقة"),
    "consumable": ("products used", "منتجات مستخدمة"),
    "product_cost": ("cost of products sold", "تكلفة منتجات مباعة"),
    "purchase": ("paid for products", "دفع مقابل منتجات"),
    "payout": ("commission paid", "عمولة مدفوعة"),
    "waste": ("waste", "هدر"),
    "expense": ("expense", "مصروف"),
    "cash_difference": ("drawer difference", "فرق الصندوق"),
}


def _money_type(entry, language):
    return MONEY_TYPES[entry.type][language == "ar"]


def _undoes(entry, language):
    return YES_NO[language][entry.reverses_id is not None]


def _yes_no(field):
    return lambda obj, language: YES_NO[language][getattr(obj, field)]


def _local(field):
    """In the branch's own time, as the owner saw it."""

    def read(obj, language):
        value = getattr(obj, field)
        return f"{value.astimezone(obj.branch.zone):%Y-%m-%d %H:%M}" if value else ""

    return read


def _clients(business):
    return (
        BusinessClient.objects.filter(business=business, client__deleted_at=None)
        .select_related("client")
        .order_by("created_at")
    )


def _visits(business):
    known = BusinessClient.objects.filter(business=OuterRef("business"), client=OuterRef("client"))
    return (
        Appointment.objects.filter(business=business)
        .select_related("branch", "client", "staff", "service", "room")
        .annotate(client_label=Subquery(known.values("name")[:1]))
        .order_by("start_at")
    )


# File name -> (rows, columns). A column is its English title, Arabic title and value.
FILES = {
    "clients": (
        _clients,
        [
            ("Name", "الاسم", lambda c, _: c.name),
            ("Phone", "الجوال", lambda c, _: c.client.phone),
            ("Visits", "الزيارات", lambda c, _: c.visits),
            ("No-shows", "مرات عدم الحضور", lambda c, _: c.no_shows),
            (
                "Last visit",
                "آخر زيارة",
                lambda c, _: f"{c.last_visit_at:%Y-%m-%d}" if c.last_visit_at else "",
            ),
        ],
    ),
    "visits": (
        _visits,
        [
            ("Start", "البداية", _local("start_at")),
            ("End", "النهاية", _local("end_at")),
            ("Branch", "الفرع", lambda v, _: v.branch.name),
            ("Client", "العميل", lambda v, _: v.client_label),
            ("Phone", "الجوال", lambda v, _: v.client.phone),
            ("Service", "الخدمة", lambda v, _: v.service.name),
            ("Staff", "الموظف", lambda v, _: v.staff.name),
            ("Room", "الغرفة", lambda v, _: v.room and v.room.name),
            ("Status", "الحالة", _label("status")),
            ("Price", "السعر", lambda v, _: v.price),
            ("Price before offer", "السعر قبل العرض", lambda v, _: v.full_price),
            ("Free with stamps", "مجانية بالأختام", _yes_no("is_reward")),
            ("Currency", "العملة", lambda v, _: v.currency),
            ("Booked from", "مصدر الحجز", _label("source")),
            ("Arrived", "وقت الوصول", _local("checked_in_at")),
            ("Finished", "وقت الانتهاء", _local("completed_at")),
            ("Cancel reason", "سبب الإلغاء", lambda v, _: v.cancel_reason),
        ],
    ),
    "services": (
        lambda business: Service.objects.filter(business=business).order_by("created_at"),
        [
            ("Name", "الاسم", lambda s, _: s.name),
            ("Description", "الوصف", lambda s, _: s.description),
            ("Minutes", "الدقائق", lambda s, _: s.duration_minutes),
            ("Price", "السعر", lambda s, _: s.price),
            ("Active", "متاحة", _yes_no("is_active")),
        ],
    ),
    "team": (
        lambda business: (
            Staff.objects.filter(business=business).select_related("branch").order_by("created_at")
        ),
        [
            ("Name", "الاسم", lambda s, _: s.name),
            ("Branch", "الفرع", lambda s, _: s.branch.name),
            ("Phone", "الجوال", lambda s, _: s.phone),
            ("Commission %", "نسبة العمولة %", lambda s, _: s.commission_rate),
            ("Active", "نشط", _yes_no("is_active")),
        ],
    ),
    "products": (
        lambda business: (
            BranchStock.objects.filter(business=business)
            .select_related("product", "branch")
            .order_by("product__name", "branch__name")
        ),
        [
            ("Product", "المنتج", lambda s, _: s.product.name),
            ("Branch", "الفرع", lambda s, _: s.branch.name),
            ("On the shelf", "على الرف", lambda s, _: to_packs(s.product, s.units)),
            ("Unit", "الوحدة", lambda s, _: s.product.pack_unit),
            ("Cost", "التكلفة", lambda s, _: s.product.average_cost),
            ("Sale price", "سعر البيع", lambda s, _: s.product.sale_price),
        ],
    ),
    "purchases": (
        lambda business: (
            PurchaseItem.objects.filter(business=business)
            .select_related("product", "purchase__supplier", "purchase__branch")
            .order_by("purchase__created_at", "pk")
        ),
        [
            ("Date", "التاريخ", lambda i, _: f"{i.purchase.created_at:%Y-%m-%d}"),
            (
                "Bought from",
                "اشتُري من",
                lambda i, _: i.purchase.supplier and i.purchase.supplier.name,
            ),
            ("Branch", "الفرع", lambda i, _: i.purchase.branch.name),
            ("Product", "المنتج", lambda i, _: i.product.name),
            ("Ordered", "المطلوب", lambda i, _: i.quantity),
            ("Arrived", "ما وصل", lambda i, _: i.quantity_received),
            ("Returned", "المعاد", lambda i, _: i.quantity_returned),
            ("Cost each", "تكلفة الوحدة", lambda i, _: i.unit_cost),
        ],
    ),
    "money": (
        lambda business: (
            LedgerEntry.objects.filter(business=business)
            .select_related("branch", "staff", "expense")
            .order_by("date", "created_at")
        ),
        [
            ("Date", "التاريخ", lambda e, _: e.date),
            ("What", "البيان", _money_type),
            ("Amount", "المبلغ", lambda e, _: e.amount),
            ("VAT inside", "الضريبة ضمنه", lambda e, _: e.vat_amount),
            ("Branch", "الفرع", lambda e, _: e.branch and e.branch.name),
            ("Staff", "الموظف", lambda e, _: e.staff and e.staff.name),
            ("Note", "ملاحظة", lambda e, _: e.expense and e.expense.note),
            ("Undoes an earlier row", "عكس لسطر سابق", _undoes),
        ],
    ),
    "stamps": (
        lambda business: (
            LoyaltyStamp.objects.filter(business=business, client__deleted_at=None)
            .select_related("client")
            .order_by("created_at")
        ),
        [
            ("Date", "التاريخ", lambda s, _: f"{s.created_at:%Y-%m-%d}"),
            ("Phone", "الجوال", lambda s, _: s.client.phone),
            ("From a friend", "من صديق", lambda s, lang: YES_NO[lang][s.reason == "friend"]),
            ("Used", "مستخدم", lambda s, lang: YES_NO[lang][s.redemption_id is not None]),
            (
                "Ended or taken back",
                "منتهٍ أو مسحوب",
                lambda s, lang: YES_NO[lang][s.is_void or s.ended_at is not None],
            ),
        ],
    ),
    "offers": (
        lambda business: Offer.objects.filter(business=business).order_by("created_at"),
        [
            ("Name", "الاسم", lambda o, _: o.name),
            ("Percent off", "نسبة الخصم", lambda o, _: o.percent),
            ("First day", "أول يوم", lambda o, _: o.start_on),
            ("Last day", "آخر يوم", lambda o, _: o.end_on),
            (
                "Stopped",
                "أُوقف في",
                lambda o, _: f"{o.stopped_at:%Y-%m-%d}" if o.stopped_at else "",
            ),
        ],
    ),
    "reviews": (
        lambda business: (
            Review.objects.filter(business=business)
            .select_related("client", "staff")
            .order_by("created_at")
        ),
        [
            ("Date", "التاريخ", lambda r, _: f"{r.created_at:%Y-%m-%d}"),
            # A first name only, as on the page itself.
            ("Client", "العميل", lambda r, _: r.client.name.split(" ")[0]),
            ("Staff", "الموظف", lambda r, _: r.staff.name),
            ("Shop rating", "تقييم الصالون", lambda r, _: r.business_rating),
            ("Staff rating", "تقييم الموظف", lambda r, _: r.staff_rating),
            ("Comment", "التعليق", lambda r, _: r.comment),
        ],
    ),
}


def safe_cell(value):
    """Clients type some of these. Excel must never run their text as a formula."""
    text = "" if value is None else str(value)
    if text[:1] in ("=", "+", "-", "@", "\t", "\r") and not re.fullmatch(r"[+-]?[\d.]+", text):
        return f"'{text}"
    return text


@transaction.atomic
def export_business(access, language):
    """Returns an open file. Every export is in the activity log."""
    record(access, "data.exported", access.business)
    column = 1 if language == "ar" else 0
    output = tempfile.SpooledTemporaryFile(max_size=IN_MEMORY)
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, (rows, columns) in FILES.items():
            with (
                archive.open(f"{name}.csv", "w", force_zip64=True) as raw,
                # The byte order mark makes Excel read Arabic correctly.
                io.TextIOWrapper(raw, encoding="utf-8-sig", newline="") as text,
            ):
                writer = csv.writer(text)
                writer.writerow([titles[column] for titles in columns])
                for row in rows(access.business).iterator(chunk_size=2000):
                    writer.writerow([safe_cell(read(row, language)) for *_, read in columns])
    output.seek(0)
    return output
