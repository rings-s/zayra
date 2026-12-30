from django.urls import include, path
from rest_framework.routers import SimpleRouter

from . import views

router = SimpleRouter(trailing_slash=False)
router.register("members", views.MemberViewSet, basename="member")

urlpatterns = [
    path("auth/csrf", views.CsrfView.as_view()),
    path("auth/sign-up", views.SignUpView.as_view()),
    path("auth/login", views.LoginView.as_view()),
    path("auth/logout", views.LogoutView.as_view()),
    path("auth/user", views.CurrentUserView.as_view()),
    path("auth/two-step", views.TwoStepView.as_view()),
    path("auth/password-link", views.PasswordLinkView.as_view()),
    path("auth/set-password", views.SetPasswordView.as_view()),
    path("auth/otp/request", views.PhoneCodeRequestView.as_view()),
    path("auth/otp/verify", views.PhoneCodeVerifyView.as_view()),
    path("auth/refresh", views.RefreshView.as_view()),
    path("me", views.ClientMeView.as_view()),
    path("me/sign-out", views.ClientSignOutView.as_view()),
    path("businesses/<uuid:business_id>/", include(router.urls)),
]
