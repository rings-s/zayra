import pyotp
from bookings.services import confirm_first_booking
from common.exceptions import DomainError
from common.viewsets import BusinessViewSet
from django.contrib.auth import authenticate, login, logout, update_session_auth_hash
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.tokens import default_token_generator
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.middleware.csrf import get_token
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.encoding import force_str
from django.utils.http import urlsafe_base64_decode
from django.views.decorators.csrf import csrf_protect
from drf_spectacular.utils import extend_schema
from rest_framework import mixins, serializers, status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import BaseThrottle, ScopedRateThrottle
from rest_framework.views import APIView

from . import services
from .authentication import ClientAuthentication, IsClient, make_access_token
from .models import Membership, User
from .serializers import (
    ClientSerializer,
    CsrfSerializer,
    EmailSerializer,
    LoginSerializer,
    MemberSerializer,
    NewMemberSerializer,
    PhoneCodeRequestSerializer,
    PhoneCodeVerifySerializer,
    RefreshSerializer,
    SetPasswordSerializer,
    SignUpSerializer,
    TokensSerializer,
    TwoStepCodeSerializer,
    TwoStepSetupSerializer,
    UserSerializer,
)
from .throttles import LoginEmailThrottle


def valid(serializer_class, request, **kwargs):
    serializer = serializer_class(data=request.data, **kwargs)
    serializer.is_valid(raise_exception=True)
    return serializer.validated_data


# --- Owners and staff: session cookie ---------------------------------------------------


class CsrfView(APIView):
    """The dashboard sends this value back as X-CSRFToken."""

    permission_classes = [AllowAny]

    @extend_schema(responses=CsrfSerializer)
    def get(self, request):
        return Response({"csrf_token": get_token(request)})


@method_decorator(csrf_protect, name="dispatch")
class SignUpView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "sign_up"

    @extend_schema(request=SignUpSerializer, responses={201: UserSerializer})
    def post(self, request):
        data = valid(SignUpSerializer, request)
        try:
            user = User.objects.create_user(**data)
        except IntegrityError:
            raise serializers.ValidationError(
                {"email": ["This email already has an account."]}
            ) from None
        login(request, user)
        return Response(UserSerializer(user).data, status=status.HTTP_201_CREATED)


@method_decorator(csrf_protect, name="dispatch")
class LoginView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle, LoginEmailThrottle]
    throttle_scope = "login"

    @extend_schema(request=LoginSerializer, responses=UserSerializer)
    def post(self, request):
        data = valid(LoginSerializer, request)
        user = authenticate(request, username=data["email"], password=data["password"])
        if user is None:
            raise DomainError("wrong_login", "Wrong email or password.", status=400)
        if user.two_step_enabled:
            if not data.get("code"):
                raise DomainError(
                    "two_step_code_needed", "Enter the code from your app.", status=400
                )
            if not services.use_two_step_code(user, data["code"]):
                raise DomainError("wrong_code", "That code is wrong or has expired.", status=400)
        login(request, user)
        return Response(UserSerializer(user).data)


class LogoutView(APIView):
    @extend_schema(request=None, responses={204: None})
    def post(self, request):
        logout(request)
        return Response(status=status.HTTP_204_NO_CONTENT)


class CurrentUserView(APIView):
    @extend_schema(responses=UserSerializer)
    def get(self, request):
        return Response(UserSerializer(request.user).data)

    @extend_schema(request=UserSerializer, responses=UserSerializer)
    def patch(self, request):
        serializer = UserSerializer(request.user, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)


class TwoStepView(APIView):
    """POST starts the setup. PUT proves the app works and turns it on."""

    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "login"

    @extend_schema(request=None, responses=TwoStepSetupSerializer)
    def post(self, request):
        user = request.user
        if user.two_step_enabled:
            raise DomainError("two_step_already_on", "Two-step sign-in is already on.")
        secret = user.set_two_step_secret()
        user.save(update_fields=["two_step_secret"])
        uri = pyotp.TOTP(secret).provisioning_uri(user.email, issuer_name="Zayra")
        return Response({"secret": secret, "uri": uri})

    @extend_schema(request=TwoStepCodeSerializer, responses=UserSerializer)
    def put(self, request):
        code = valid(TwoStepCodeSerializer, request)["code"]
        if not services.use_two_step_code(request.user, code):
            raise DomainError("wrong_code", "That code is wrong or has expired.", status=400)
        User.objects.filter(pk=request.user.pk).update(two_step_enabled=True)
        request.user.refresh_from_db()
        return Response(UserSerializer(request.user).data)


@method_decorator(csrf_protect, name="dispatch")
class PasswordLinkView(APIView):
    """Always answers the same, so nobody can test which emails have an account."""

    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "email"

    @extend_schema(request=EmailSerializer, responses={202: None})
    def post(self, request):
        email = valid(EmailSerializer, request)["email"]
        user = User.objects.filter(email__iexact=email, is_active=True).first()
        if user:
            services.send_password_link(user)
        return Response(status=status.HTTP_202_ACCEPTED)


@method_decorator(csrf_protect, name="dispatch")
class SetPasswordView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "login"

    @extend_schema(request=SetPasswordSerializer, responses={204: None})
    def post(self, request):
        data = valid(SetPasswordSerializer, request)
        try:
            user = User.objects.get(
                pk=force_str(urlsafe_base64_decode(data["uid"])), is_active=True
            )
        except User.DoesNotExist, ValueError, ValidationError:
            user = None
        if user is None or not default_token_generator.check_token(user, data["token"]):
            raise DomainError(
                "link_expired", "This link has expired. Ask for a new one.", status=400
            )
        try:
            validate_password(data["password"], user)
        except ValidationError as error:
            raise serializers.ValidationError({"password": error.messages}) from error
        user.set_password(data["password"])
        user.email_confirmed_at = user.email_confirmed_at or timezone.now()
        user.save(update_fields=["password", "email_confirmed_at"])
        if request.user == user:
            update_session_auth_hash(request, user)
        return Response(status=status.HTTP_204_NO_CONTENT)


class MemberViewSet(
    mixins.ListModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    BusinessViewSet,
):
    """Who can open this business, and what they may do (OPS-2)."""

    queryset = Membership.objects.select_related("user", "branch")
    serializer_class = MemberSerializer
    http_method_names = ["get", "post", "patch", "delete"]
    action_permissions = dict.fromkeys(
        ["list", "create", "partial_update", "destroy"], "members.manage"
    )
    # Removing someone's access must work even when the plan has ended.
    allowed_when_ended = frozenset({"destroy"})

    @extend_schema(request=NewMemberSerializer, responses={201: MemberSerializer})
    def create(self, request, *args, **kwargs):
        data = valid(NewMemberSerializer, request, context=self.get_serializer_context())
        member = services.add_member(access=self.access, **data)
        return Response(self.get_serializer(member).data, status=status.HTTP_201_CREATED)

    def perform_update(self, serializer):
        services.change_member(
            access=self.access,
            member=serializer.instance,
            role=serializer.validated_data["role"],
            branch=serializer.validated_data["branch"],
            sees_money=serializer.validated_data["sees_money"],
        )

    def perform_destroy(self, instance):
        services.remove_member(access=self.access, member=instance)


# --- Clients: phone code and tokens -----------------------------------------------------


class ClientView(APIView):
    """Base for the client app's private routes."""

    authentication_classes = [ClientAuthentication]
    permission_classes = [IsClient]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "client"


class PhoneCodeRequestView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "otp"

    @extend_schema(request=PhoneCodeRequestSerializer, responses={202: None})
    def post(self, request):
        data = valid(PhoneCodeRequestSerializer, request)
        services.request_phone_code(ip=BaseThrottle().get_ident(request) or "", **data)
        return Response(status=status.HTTP_202_ACCEPTED)


def token_response(session, refresh):
    return Response(
        {
            "access": make_access_token(session),
            "refresh": refresh,
            "client": ClientSerializer(session.client).data,
        }
    )


class PhoneCodeVerifyView(APIView):
    """Signs the client in, and confirms the time held for their first booking."""

    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "login"

    @extend_schema(request=PhoneCodeVerifySerializer, responses=TokensSerializer)
    def post(self, request):
        client = services.verify_phone_code(**valid(PhoneCodeVerifySerializer, request))
        confirm_first_booking(client)
        return token_response(*services.start_session(client))


class RefreshView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "client"

    @extend_schema(request=RefreshSerializer, responses=TokensSerializer)
    def post(self, request):
        return token_response(
            *services.refresh_session(valid(RefreshSerializer, request)["refresh"])
        )


class ClientMeView(ClientView):
    @extend_schema(responses=ClientSerializer)
    def get(self, request):
        return Response(ClientSerializer(request.user).data)

    @extend_schema(request=ClientSerializer, responses=ClientSerializer)
    def patch(self, request):
        serializer = ClientSerializer(request.user, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)

    @extend_schema(responses={204: None})
    def delete(self, request):
        services.delete_client(request.user)
        return Response(status=status.HTTP_204_NO_CONTENT)


class ClientSignOutView(ClientView):
    """Signs out every phone, for a lost device."""

    @extend_schema(request=None, responses={204: None})
    def post(self, request):
        services.sign_out_everywhere(request.user)
        return Response(status=status.HTTP_204_NO_CONTENT)
