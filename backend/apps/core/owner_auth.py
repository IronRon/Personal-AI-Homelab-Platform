"""Single configured owner; no enrollment or implicit first-user selection."""
from django.conf import settings
from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.views import LoginView, LogoutView, redirect_to_login
from django.http import HttpResponseForbidden, JsonResponse
from django.urls import Resolver404, resolve
from django.utils.cache import patch_cache_control
from django.views.csrf import csrf_failure as django_csrf_failure


def is_owner(user):
    username = settings.HOMELAB_OWNER_USERNAME
    return bool(
        username and user.is_authenticated and user.is_active
        and user.get_username() == username
    )


def json_request(request):
    # Segment boundaries matter: similar prefixes are never public exemptions.
    segments = request.path_info.strip('/').split('/')
    return (
        segments[:2] in (['api', 'v1'], ['assistant', 'api'])
        or request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        or 'application/json' in request.headers.get('Accept', '').lower()
        or request.content_type == 'application/json'
        or getattr(request, 'owner_route_name', None) == 'video_guided_run_status'
    )


def private_response(response):
    patch_cache_control(response, private=True, no_store=True, no_cache=True, must_revalidate=True)
    response['X-Content-Type-Options'] = 'nosniff'
    return response


def access_error(status):
    code, message = (
        ('not_authenticated', 'Authentication is required.') if status == 401
        else ('permission_denied', 'Permission denied.')
    )
    response = JsonResponse(
        {'error': {'code': code, 'message': message, 'fields': {}}}, status=status,
    )
    if status == 401:
        response['WWW-Authenticate'] = 'Session'
    return private_response(response)


class OwnerAuthenticationForm(AuthenticationForm):
    def confirm_login_allowed(self, user):
        super().confirm_login_allowed(user)
        if not is_owner(user):
            # Use the same message as bad credentials; don't disclose configuration.
            raise self.get_invalid_login_error()


class OwnerLoginView(LoginView):
    template_name = 'admin/login.html'
    authentication_form = OwnerAuthenticationForm
    extra_context = {'site_header': 'Personal AI Homelab', 'site_title': 'Homelab'}


class OwnerLogoutView(LogoutView):
    next_page = 'owner_login'
    # Never accept a redirect target from an untrusted logout submission.
    def get_success_url(self):
        return self.get_default_redirect_url()


class OwnerRequiredMiddleware:
    """Gate before view/CSRF callbacks, including unresolved and future routes."""
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        try:
            match = resolve(request.path_info)
        except Resolver404:
            match = None
        request.owner_route_name = match.url_name if match else None
        public_login = bool(match and getattr(match.func, 'view_class', None) is OwnerLoginView)
        public_health = (
            request.path_info == '/api/v1/health/'
            and match and match.view_name == 'api_v1:health'
        )
        public_api_auth = bool(match and (
            (request.path_info == '/api/v1/auth/csrf/' and match.view_name == 'api_v1:auth-csrf')
            or (request.path_info == '/api/v1/auth/login/' and match.view_name == 'api_v1:auth-login')
        ))
        if not (public_login or public_health or public_api_auth) and not is_owner(request.user):
            if json_request(request):
                return access_error(403 if request.user.is_authenticated else 401)
            if request.user.is_authenticated:
                return private_response(HttpResponseForbidden('Access denied.'))
            return private_response(redirect_to_login(request.get_full_path(), settings.LOGIN_URL))
        return private_response(self.get_response(request))


def csrf_failure(request, reason=''):
    if json_request(request):
        return access_error(403)
    return private_response(django_csrf_failure(request, reason=reason))
