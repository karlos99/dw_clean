"""Idle session enforcement: log out after inactivity (client + server)."""

from __future__ import annotations

import time

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import logout
from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import reverse

from users.middleware import _is_api_or_partial_request

SESSION_LAST_ACTIVITY_KEY = 'last_user_activity_epoch'

_SESSION_TOUCH_PATH = '/users/session-touch/'


def _idle_timeout_seconds() -> int:
    return int(getattr(settings, 'IDLE_SESSION_TIMEOUT_SECONDS', 300))


def touch_session_activity(request) -> None:
    """Record user activity in the session (used by touch view and login)."""
    request.session[SESSION_LAST_ACTIVITY_KEY] = time.time()
    request.session.modified = True


def _is_session_touch_path(request) -> bool:
    return (getattr(request, 'path', '') or '').rstrip('/') == _SESSION_TOUCH_PATH.rstrip('/')


def _should_bump_on_navigation(request) -> bool:
    if _is_session_touch_path(request):
        return False
    if request.method != 'GET':
        return False
    if _is_api_or_partial_request(request):
        return False
    path = (getattr(request, 'path', '') or '')
    if path.startswith('/accounts/'):
        return False
    if path.startswith('/static/') or path.startswith('/media/'):
        return False
    return True


def _post_idle_redirect_url() -> str:
    """Where to send the user after an inactivity logout (public home)."""
    configured = getattr(settings, 'LOGOUT_REDIRECT_URL', None)
    if configured:
        return configured
    try:
        return reverse('landing:index')
    except Exception:
        return '/'


def _idle_logout_response(request):
    logout(request)
    home_url = _post_idle_redirect_url()

    if _is_session_touch_path(request) or _is_api_or_partial_request(request):
        response = JsonResponse(
            {'error': 'session_expired', 'login_url': home_url, 'redirect_url': home_url},
            status=401,
        )
        if request.headers.get('HX-Request') == 'true':
            response['HX-Redirect'] = home_url
        return response

    messages.info(
        request,
        'You were signed out due to inactivity.',
        fail_silently=True,
    )
    return redirect(home_url)


class IdleSessionMiddleware:
    """Expire Django sessions after IDLE_SESSION_TIMEOUT_SECONDS without activity."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, 'user', None)
        if user is not None and user.is_authenticated:
            now = time.time()
            last_raw = request.session.get(SESSION_LAST_ACTIVITY_KEY)
            timeout = _idle_timeout_seconds()

            if last_raw is None:
                touch_session_activity(request)
            else:
                elapsed = now - float(last_raw)
                if elapsed > timeout:
                    return _idle_logout_response(request)

            if _should_bump_on_navigation(request):
                touch_session_activity(request)

        return self.get_response(request)