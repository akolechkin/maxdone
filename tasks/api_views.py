"""BR-40 (spec/11): the one non-session endpoint — quick task capture by Bearer token.

Session cookies are deliberately ignored here: the user comes ONLY from the token.
"""
import json
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.http import HttpResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from . import anthropic_keys
from . import quick_capture as qc
from . import services

MAX_BODY = 4096
MAX_TEXT = 1000


def _text(body: str, status: int) -> HttpResponse:
    return HttpResponse(body, status=status, content_type="text/plain; charset=utf-8")


def _client_ip(request) -> str:
    # nginx overwrites X-Real-IP with the peer address; directly exposed dev runs fall back.
    return request.META.get("HTTP_X_REAL_IP") or request.META.get("REMOTE_ADDR", "")


def _parse_body(request):
    """(text, tz_name, None) on success, or (None, None, error message)."""
    if len(request.body) > MAX_BODY:
        return None, None, "body too large"
    try:
        data = json.loads(request.body or b"")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None, None, "body must be JSON"
    if not isinstance(data, dict):
        return None, None, "body must be a JSON object"
    text = data.get("text")
    if not isinstance(text, str) or not text.strip():
        return None, None, '"text" is required'
    if len(text) > MAX_TEXT:
        return None, None, f'"text" is longer than {MAX_TEXT} characters'
    tz_name = data.get("timezone")
    if tz_name is None or tz_name == "":
        tz_name = settings.QUICK_CAPTURE_DEFAULT_TZ
    if not isinstance(tz_name, str):
        return None, None, '"timezone" must be a string'
    try:
        ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        return None, None, f'unknown timezone "{tz_name}"'
    return text.strip(), tz_name, None


@csrf_exempt          # token auth, no cookies: CSRF doesn't apply to this view only
@require_POST
def api_task_quick(request):
    if settings.API_REQUIRE_HTTPS and not request.is_secure():
        return _text("HTTPS required", 403)

    ip = _client_ip(request)
    if qc.ip_blocked(ip):
        return _text("Too many requests, try again later", 429)
    token = qc.resolve_token(qc.token_from_header(request))
    if token is None:
        qc.record_failed_auth(ip)
        return _text("Unauthorized", 401)
    if not qc.token_allowed(token.id):
        return _text("Too many requests, try again later", 429)

    text, tz_name, error = _parse_body(request)
    if error:
        return _text(f"Bad request: {error}", 400)

    user = token.user
    # BR-41: the user's own stored key, else the env key. An unreadable stored key is a 503,
    # never a silent fallback to the env key.
    try:
        api_key = anthropic_keys.key_for_user(user)
    except anthropic_keys.KeyUnreadable:
        api_key = None
    if not api_key:
        return _text("Quick capture is not configured", 503)

    local_now = timezone.now().astimezone(ZoneInfo(tz_name))
    try:
        parsed = qc.parse_task_text(text, local_now, tz_name, api_key)
    except qc.ParseFailed:
        return _text("Couldn't understand that, try again", 502)

    due = qc.due_datetime(parsed.due_date)
    # BR-38: dated → box from the date; dateless → INBOX (an external call has no tab).
    services.create_task(user, parsed.title, due_date=due, task_type=services.horizon_for(due))
    token.last_used = timezone.now()
    token.save(update_fields=["last_used"])
    return _text(qc.confirmation(parsed.title, parsed.due_date, local_now.date()), 201)
