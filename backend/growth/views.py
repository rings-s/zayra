from datetime import datetime, timedelta

from accounts.views import ClientView, valid
from billing.access import has_access
from bookings.models import Appointment
from bookings.views import phone_match
from businesses.models import Branch, Business, BusinessClient
from businesses.views import PublicView
from common.viewsets import BusinessViewSet
from django.conf import settings
from django.db.models import Count, F, Q, Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from finance import ledger
from finance.models import LedgerEntry
from finance.reports import Scope, month_end, previous
from notifications.models import MessagePreference
from rest_framework import exceptions, mixins, serializers, status
from rest_framework.decorators import action
from rest_framework.response import Response
from staff.models import Staff

from . import campaigns, loyalty, offers, retention
from .models import Campaign, LoyaltyProgram, Offer, Referral, WinBackSettings
from .performance import performance, team
from .serializers import (
    AudiencePreviewSerializer,
    AudienceSerializer,
    CampaignSerializer,
    ClientDetailSerializer,
    ClientEditSerializer,
    ClientListSerializer,
    ClientQuerySerializer,
    ClientSummarySerializer,
    LoyaltyProgramSerializer,
    LoyaltySummarySerializer,
    MyCardSerializer,
    NewCampaignSerializer,
    OfferCheckSerializer,
    OfferMarginSerializer,
    OfferSerializer,
    PerformanceQuerySerializer,
    PerformanceSerializer,
    PublicOfferSerializer,
    QuietHourSerializer,
    ShareLinkRequestSerializer,
    ShareLinkSerializer,
    WinBackSettingsSerializer,
)


class GrowthViewSet(BusinessViewSet):
    def body(self, serializer_class):
        return valid(serializer_class, self.request, context=self.get_serializer_context())

    def asked(self, serializer_class):
        query = serializer_class(data=self.request.query_params)
        query.is_valid(raise_exception=True)
        return query.validated_data

    def month(self):
        """This month in the shop's time: (first moment, first moment of the next month)."""
        business = self.access.business
        first = ledger.month_of(ledger.local_today(business))
        after = month_end(first) + timedelta(days=1)
        return tuple(
            datetime.combine(day, datetime.min.time(), tzinfo=business.zone)
            for day in (first, after)
        )


class ClientViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, GrowthViewSet):
    """Clients who booked with this business, and only their visits here."""

    queryset = BusinessClient.objects.all()
    serializer_class = ClientListSerializer
    lookup_field = "client"
    any_branch_may_write = frozenset({"partial_update"})
    action_permissions = dict.fromkeys(
        ["list", "retrieve", "partial_update", "summary"], "clients.phone"
    )

    def get_queryset(self):
        queryset = super().get_queryset()
        if getattr(self, "swagger_fake_view", False):
            return queryset
        queryset = retention.clients(self.access.business)
        if not self.access.can("clients.phone", None):
            # One branch's desk sees only people who booked at that branch.
            visits = self.access.scope(
                Appointment.objects.filter(business=self.access.business), self.permission
            )
            queryset = queryset.filter(client__in=visits.values("client"))
        return queryset

    def filter_queryset(self, queryset):
        if self.action != "list":
            return queryset
        asked = self.asked(ClientQuerySerializer)
        if text := asked.get("q"):
            queryset = queryset.filter(Q(name__icontains=text) | phone_match(text, "client__phone"))
        if days := asked.get("inactive_days"):
            queryset = retention.quiet(queryset, days)
        if asked.get("segment") == "new":
            queryset = queryset.filter(created_at__gt=timezone.now() - retention.NEW)
        if staff := asked.get("staff"):
            queryset = queryset.filter(usual_staff=staff)
        return queryset

    def get_serializer_context(self):
        context = super().get_serializer_context()
        if self.action == "list" and not getattr(self, "swagger_fake_view", False):
            days = self.asked(ClientQuerySerializer).get("inactive_days")
            context["inactive_days"] = days or retention.QUIET_DAYS
        return context

    @extend_schema(parameters=[ClientQuerySerializer])
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    def details(self):
        business = self.access.business
        known = get_object_or_404(
            loyalty.with_stamps(self.get_queryset()), client=self.kwargs["client"]
        )
        program = loyalty.program_of(business)
        known.card = loyalty.card(program, known) if program else None
        known.weeks_apart = retention.weeks_apart(business, known.client_id)
        visits = Appointment.objects.filter(business=business, client=known.client_id)
        known.last_visits = (
            self.access.scope(visits, self.permission)
            .filter(status="completed")
            .select_related("service", "staff")
            .order_by("-start_at")[:10]
        )
        known.friends_sent = (
            Referral.objects.filter(business=business, referrer=known.client_id)
            .exclude(appointment=None)
            .count()
        )
        return Response(ClientDetailSerializer(known, context=self.get_serializer_context()).data)

    @extend_schema(responses=ClientDetailSerializer)
    def retrieve(self, request, *args, **kwargs):
        return self.details()

    @extend_schema(request=ClientEditSerializer, responses=ClientDetailSerializer)
    def partial_update(self, request, *args, **kwargs):
        """The name and note this shop keeps. Other shops never see them."""
        data = self.body(ClientEditSerializer)
        known = self.get_object()
        changes = {name: data[name] for name in ("name", "notes") if name in data}
        if "notes" in changes:
            changes.update(noted_by=request.user, noted_at=timezone.now())
        if changes:
            BusinessClient.objects.filter(pk=known.pk).update(**changes)
        if data.get("stop_messages"):
            MessagePreference.objects.filter(
                business=self.access.business, client=known.client_id
            ).update(marketing_allowed=False, updated_at=timezone.now())
        return self.details()

    @extend_schema(responses=ClientSummarySerializer)
    @action(detail=False, methods=["get"], pagination_class=None)
    def summary(self, request, *args, **kwargs):
        business, everyone = self.access.business, self.get_queryset()
        lost = retention.quiet(everyone, retention.QUIET_DAYS)
        visits = self.access.scope(Appointment.objects.filter(business=business), self.permission)
        first, after = self.month()
        before = first - timedelta(days=1)
        before = before.replace(day=1)
        now_count = retention.come_back(visits, first, after)[None]
        then_count = retention.come_back(visits, before, first)[None]
        return Response(
            ClientSummarySerializer(
                {
                    "clients": everyone.count(),
                    "new": everyone.filter(created_at__gt=timezone.now() - retention.NEW).count(),
                    "quiet": lost.count(),
                    "agreed_to_messages": everyone.filter(agreed=True).count(),
                    "come_back_percent": retention.percent(*now_count[::-1]),
                    "come_back_percent_before": retention.percent(*then_count[::-1]),
                    "write_first_to": campaigns.ready(
                        lost.filter(visits__gte=retention.REGULAR_VISITS)
                    ).count(),
                }
            ).data
        )


class LoyaltyViewSet(GrowthViewSet):
    """The shop's stamp card. Stamps come from finished visits, never by hand."""

    queryset = LoyaltyProgram.objects.select_related("reward_service")
    serializer_class = LoyaltyProgramSerializer
    feature = "loyalty"
    action_permissions = {
        "retrieve": "growth.view",
        "update": "growth.manage",
        "summary": "growth.manage",
    }

    def retrieve(self, request, *args, **kwargs):
        return Response(self.get_serializer(get_object_or_404(self.get_queryset())).data)

    def update(self, request, *args, **kwargs):
        """Create or change it. Stamps already collected stay."""
        program = self.get_queryset().first()
        serializer = self.get_serializer(program, data=request.data)
        serializer.is_valid(raise_exception=True)
        program, _ = LoyaltyProgram.objects.update_or_create(
            business=self.access.business, defaults=serializer.validated_data
        )
        return Response(self.get_serializer(program).data)

    @extend_schema(responses=LoyaltySummarySerializer)
    def summary(self, request, *args, **kwargs):
        business = self.access.business
        program = get_object_or_404(self.get_queryset())
        found = loyalty.with_stamps(retention.clients(business)).filter(stamps__gt=0)
        cards = [(known, loyalty.card(program, known)) for known in found]
        cards = [(known, card) for known, card in cards if card["stamps"]]
        near = [
            known
            for known, card in cards
            if card["stamps"] % program.visits_needed == program.visits_needed - 1
        ]
        near.sort(key=lambda known: known.last_visit_at or known.created_at, reverse=True)
        first, after = self.month()
        used = Appointment.objects.filter(
            business=business,
            is_reward=True,
            status="completed",
            completed_at__gte=first,
            completed_at__lt=after,
        )
        cost = None
        if self.access.has("money.view"):
            cost = LedgerEntry.objects.filter(
                appointment__in=used.values("pk"), type__in=["commission", "consumable"]
            ).aggregate(n=Sum("amount", default=0))["n"]
        visits = Appointment.objects.filter(business=business)
        holders = [known.client_id for known, _ in cards]
        rates = [
            retention.percent(*retention.come_back(group, first, after)[None][::-1])
            for group in (
                visits.filter(client__in=holders),
                visits.exclude(client__in=holders),
            )
        ]
        return Response(
            LoyaltySummarySerializer(
                {
                    "collecting": len(cards),
                    "one_visit_away": len(near),
                    "rewards_ready": sum(card["rewards_ready"] > 0 for _, card in cards),
                    "nearest": [
                        {
                            "client": known.client_id,
                            "name": known.name,
                            "stamps": known.stamps,
                            "last_visit_at": known.last_visit_at,
                            "next_visit_at": known.next_visit_at,
                        }
                        for known in near[:20]
                    ],
                    **used.aggregate(rewards_used=Count("pk"), worth=Sum("full_price", default=0)),
                    "cost": cost,
                    "friends_came": Referral.objects.filter(
                        business=business,
                        appointment__completed_at__gte=first,
                        appointment__completed_at__lt=after,
                    ).count(),
                    "come_back_percent_with_card": rates[0],
                    "come_back_percent_without": rates[1],
                }
            ).data
        )


class OfferViewSet(
    mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.CreateModelMixin, GrowthViewSet
):
    """Lower prices in quiet hours. Stop one instead of changing it."""

    queryset = Offer.objects.select_related("business").prefetch_related("services")
    serializer_class = OfferSerializer
    feature = "offers"
    action_permissions = {
        "list": "growth.view",
        "retrieve": "growth.view",
        "create": "growth.manage",
        "stop": "growth.manage",
        "check": "money.view",
        "quiet_hours": "growth.manage",
    }

    def perform_create(self, serializer):
        serializer.save(business=self.access.business)

    @extend_schema(request=None)
    @action(detail=True, methods=["post"])
    def stop(self, request, *args, **kwargs):
        """New visits pay the full price. Visits already booked keep theirs."""
        return Response(self.get_serializer(offers.stop(self.get_object())).data)

    @extend_schema(request=OfferCheckSerializer, responses=OfferMarginSerializer(many=True))
    @action(detail=False, methods=["post"], pagination_class=None)
    def check(self, request, *args, **kwargs):
        """What one visit would leave, before the offer exists."""
        data = self.body(OfferCheckSerializer)
        return Response(OfferMarginSerializer(offers.check(self.access, **data), many=True).data)

    @extend_schema(responses=QuietHourSerializer(many=True))
    @action(detail=False, methods=["get"], url_path="quiet-hours", pagination_class=None)
    def quiet_hours(self, request, *args, **kwargs):
        """The emptiest times of the last four weeks, as ideas for an offer."""
        return Response(QuietHourSerializer(offers.quiet_hours(self.access), many=True).data)


class CampaignViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, GrowthViewSet):
    """Messages to clients who agreed, and the visits they brought."""

    queryset = Campaign.objects.select_related("offer", "business")
    serializer_class = CampaignSerializer
    feature = "offers"
    action_permissions = dict.fromkeys(["list", "retrieve", "create", "preview"], "growth.manage")

    @extend_schema(request=NewCampaignSerializer, responses={201: CampaignSerializer})
    def create(self, request, *args, **kwargs):
        """Goes out from 10:00 to 21:00. Each client gets at most one a month from the shop."""
        campaign = campaigns.start(self.access, **self.body(NewCampaignSerializer))
        return Response(self.get_serializer(campaign).data, status=status.HTTP_201_CREATED)

    @extend_schema(request=AudienceSerializer, responses=AudiencePreviewSerializer)
    @action(detail=False, methods=["post"], pagination_class=None)
    def preview(self, request, *args, **kwargs):
        """Who would get it, before anything is sent."""
        found = campaigns.preview(self.access.business, **self.body(AudienceSerializer))
        return Response(AudiencePreviewSerializer(found).data)


class WinBackViewSet(GrowthViewSet):
    """The automatic message to clients who stopped coming."""

    queryset = WinBackSettings.objects.all()
    serializer_class = WinBackSettingsSerializer
    feature = "offers"
    action_permissions = {"retrieve": "growth.manage", "update": "growth.manage"}

    def retrieve(self, request, *args, **kwargs):
        found = self.get_queryset().first() or WinBackSettings()
        return Response(self.get_serializer(found).data)

    def update(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        found, _ = WinBackSettings.objects.update_or_create(
            business=self.access.business, defaults=serializer.validated_data
        )
        return Response(self.get_serializer(found).data)


class PerformanceViewSet(GrowthViewSet):
    queryset = Staff.objects.all()
    branch_lookup = "branch"
    action_permissions = {"retrieve": "performance.view"}

    @extend_schema(parameters=[PerformanceQuerySerializer], responses=PerformanceSerializer)
    def retrieve(self, request, *args, **kwargs):
        """Each person's visits, clients who return, and workload. Staff see only themselves."""
        asked, business, branch = self.asked(PerformanceQuerySerializer), self.access.business, None
        people = self.access.scope_visits(
            Staff.objects.filter(business=business), self.permission, own="user"
        )
        if "branch" in asked:
            branch = get_object_or_404(Branch, pk=asked["branch"], business=business)
            people = people.filter(branch=branch)
        today = ledger.local_today(business, branch)
        start = asked.get("start") or ledger.month_of(asked.get("end") or today)
        end = asked.get("end") or month_end(start)
        if end < start or (end - start).days > 366:
            raise serializers.ValidationError({"end": ["Choose up to one year."]})
        zone = (branch or business).zone
        with_money = self.access.has("money.view")
        scope = Scope(self.access, self.permission, start, end, branch)
        rows = performance(business, people, start, end, zone, with_money=with_money)
        answer = {"start": start, "end": end, "people": rows, "team": None, "before": None}
        if self.access.has("reports.view"):
            visits = Appointment.objects.filter(business=business, staff__in=people)
            earlier = previous(scope)
            answer["team"] = team(rows, self.returned(visits, start, end, zone))
            answer["before"] = team(
                performance(business, people, *earlier, zone, with_money=with_money),
                self.returned(visits, *earlier, zone),
            )
        return Response(PerformanceSerializer(answer).data)

    def returned(self, visits, start, end, zone):
        first, after = (
            datetime.combine(day, datetime.min.time(), tzinfo=zone)
            for day in (start, end + timedelta(days=1))
        )
        return retention.come_back(visits, first, after)[None]


# --- Client app -------------------------------------------------------------------------


class PublicOffersView(PublicView):
    @extend_schema(responses=PublicOfferSerializer(many=True))
    def get(self, request, slug):
        business = get_object_or_404(Business.objects.select_related("subscription"), slug=slug)
        running = offers.live(business) if has_access(business) else []
        return Response(PublicOfferSerializer(running, many=True).data)


class MyLoyaltyView(ClientView):
    @extend_schema(responses=MyCardSerializer(many=True))
    def get(self, request):
        """One stamp card per shop the client has been to."""
        mine = loyalty.with_stamps(
            BusinessClient.objects.filter(
                client=request.user, business__in=LoyaltyProgram.objects.values("business")
            )
        ).select_related("business__subscription")
        answer = []
        for known in mine.order_by(F("last_visit_at").desc(nulls_last=True)):
            program = loyalty.program_of(known.business)
            if program and (known.visits or known.stamps):
                answer.append(
                    {
                        **loyalty.card(program, known),
                        "business": known.business_id,
                        "business_name": known.business.name,
                        "business_slug": known.business.slug,
                        "friend_stamp": program.friend_stamp,
                    }
                )
        return Response(MyCardSerializer(answer, many=True).data)


class ShareLinkView(ClientView):
    @extend_schema(request=ShareLinkRequestSerializer, responses=ShareLinkSerializer)
    def post(self, request):
        """The client's own link to a shop. A new client who books with it counts as a friend."""
        data = valid(ShareLinkRequestSerializer, request)
        business = Business.objects.filter(pk=data["business"]).first()
        if business is None:
            raise exceptions.NotFound()
        code = loyalty.share_code(business, request.user)
        link = f"{settings.PUBLIC_URL}/{business.slug}?from={code}"
        return Response(ShareLinkSerializer({"code": code, "link": link}).data)
