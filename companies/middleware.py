from django.contrib.auth import SESSION_KEY
from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import reverse

from . import tenancy
from .models import Company

SESSION_COMPANY = "company"
COOKIE = "fc_company"


def split_token(value: str) -> tuple[str, str]:
    """"acme.0123abc" -> ("acme", "0123abc"). The main company's tokens have no company part."""
    company, dot, key = value.partition(".")
    return (company, key) if dot else ("", value)


class CompanyMiddleware:
    """
    Works out which company a request belongs to and points the database at it: from the API token when there is one,
    otherwise from the session written at sign-in (kept on the server, so a visitor cannot change it).
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request.api_token = ""
        auth = request.META.get("HTTP_AUTHORIZATION", "")
        if request.path_info.startswith("/api/") and auth[:6].lower() == "token ":
            slug, key = split_token(auth[6:].strip())
            company = self._find(slug)
            if slug and (company is None or not company.usable):
                return JsonResponse({"detail": "Invalid token."}, status=401)
            request.api_token = key
            request.META["HTTP_AUTHORIZATION"] = f"Token {key}"
        else:
            slug = request.session.get(SESSION_COMPANY, "")
            company = self._find(slug)
            if slug and (company is None or not company.usable):
                request.session.flush()
                if request.path_info.startswith("/api/"):
                    return JsonResponse({"detail": "Sign in again."}, status=401)
                return redirect(reverse("login") + "?unavailable=1")
            if company is None and SESSION_KEY in request.session:
                company = self._host()
        request.company = company
        token = tenancy.activate(company)
        try:
            return self.get_response(request)
        finally:
            tenancy.deactivate(token)

    @staticmethod
    def _find(slug):
        if not slug:
            return None
        return Company.objects.filter(slug=slug).defer("login_image", "logo").first()

    @staticmethod
    def _host():
        return Company.objects.filter(is_host=True).defer("login_image", "logo").first()
