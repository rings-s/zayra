from businesses.models import Branch
from common.fields import BusinessRelatedField
from common.phone import PhoneField
from django.conf import settings
from django.contrib.auth.password_validation import validate_password
from rest_framework import serializers
from staff.models import Staff

from .models import Client, Membership, User


class MembershipSummarySerializer(serializers.ModelSerializer):
    business_name = serializers.CharField(source="business.name")

    class Meta:
        model = Membership
        fields = ["business", "business_name", "branch", "role", "sees_money"]


class UserSerializer(serializers.ModelSerializer):
    memberships = MembershipSummarySerializer(many=True, read_only=True)

    class Meta:
        model = User
        fields = ["id", "email", "name", "language", "two_step_enabled", "memberships"]
        read_only_fields = ["email", "two_step_enabled"]


class SignUpSerializer(serializers.Serializer):
    email = serializers.EmailField()
    name = serializers.CharField(max_length=120)
    password = serializers.CharField(write_only=True, max_length=128)
    language = serializers.ChoiceField(choices=settings.LANGUAGES, default="ar")

    def validate(self, attrs):
        validate_password(attrs["password"], User(email=attrs["email"], name=attrs["name"]))
        if User.objects.filter(email__iexact=attrs["email"]).exists():
            raise serializers.ValidationError({"email": ["This email already has an account."]})
        return attrs


class LoginSerializer(serializers.Serializer):
    email = serializers.EmailField()
    password = serializers.CharField(max_length=128)
    code = serializers.CharField(
        required=False, max_length=6, help_text="Two-step code, when it is turned on."
    )


class EmailSerializer(serializers.Serializer):
    email = serializers.EmailField()


class SetPasswordSerializer(serializers.Serializer):
    uid = serializers.CharField(max_length=100)
    token = serializers.CharField(max_length=200)
    password = serializers.CharField(max_length=128)


class TwoStepCodeSerializer(serializers.Serializer):
    code = serializers.CharField(max_length=6)


class TwoStepSetupSerializer(serializers.Serializer):
    secret = serializers.CharField()
    uri = serializers.CharField()


class CsrfSerializer(serializers.Serializer):
    csrf_token = serializers.CharField()


class MemberSerializer(serializers.ModelSerializer):
    email = serializers.EmailField(source="user.email", read_only=True)
    name = serializers.CharField(source="user.name", read_only=True)
    branch = BusinessRelatedField(queryset=Branch.objects.all(), allow_null=True, required=False)

    class Meta:
        model = Membership
        fields = ["id", "email", "name", "role", "branch", "sees_money", "created_at"]

    def validate(self, attrs):
        current = self.instance
        role = attrs.setdefault("role", current and current.role)
        attrs.setdefault("branch", current and current.branch)
        attrs.setdefault("sees_money", bool(current and current.sees_money))
        if attrs["sees_money"] and role != Membership.Role.MANAGER:
            attrs["sees_money"] = False  # owners always do, and nobody else can
        if role == Membership.Role.OWNER and attrs["branch"]:
            raise serializers.ValidationError({"branch": ["An owner covers every branch."]})
        return attrs


class NewMemberSerializer(MemberSerializer):
    email = serializers.EmailField()
    name = serializers.CharField(max_length=120)
    staff = BusinessRelatedField(
        queryset=Staff.objects.all(),
        required=False,
        allow_null=True,
        help_text="Link this sign-in to a staff member, so they see their own visits.",
    )

    class Meta(MemberSerializer.Meta):
        fields = ["email", "name", "role", "branch", "sees_money", "staff"]


class PhoneCodeRequestSerializer(serializers.Serializer):
    phone = PhoneField()
    device = serializers.CharField(max_length=100, required=False, default="")
    language = serializers.ChoiceField(choices=settings.LANGUAGES, default="ar")


class PhoneCodeVerifySerializer(serializers.Serializer):
    phone = PhoneField()
    code = serializers.RegexField(r"^\d{6}$")


class RefreshSerializer(serializers.Serializer):
    refresh = serializers.CharField(max_length=200)


class ClientSerializer(serializers.ModelSerializer):
    class Meta:
        model = Client
        fields = ["id", "phone", "name", "language"]
        read_only_fields = ["phone"]


class TokensSerializer(serializers.Serializer):
    access = serializers.CharField()
    refresh = serializers.CharField()
    client = ClientSerializer()
