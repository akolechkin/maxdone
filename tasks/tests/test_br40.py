"""BR-40 (spec/11): quick task capture over HTTP — Bearer token auth + Claude parsing.

The Claude call is mocked everywhere: tests check the plumbing (auth, scoping, dates,
validation, limits), not the model.
"""
import json
from datetime import date, datetime, timedelta, timezone as dt_tz
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from tasks import quick_capture as qc
from tasks import services
from tasks.models import ApiToken, Task

URL = "/api/task/quick/"


def fake_llm(text, local_now, tz_name, api_key):
    """Stand-in for Claude: "tomorrow" resolves from the date the endpoint passes in."""
    if "tomorrow" in text:
        title = text.replace("tomorrow", "").strip()
        return qc.Parsed(title=title, due_date=local_now.date() + timedelta(days=1))
    return qc.Parsed(title=text, due_date=None)


@override_settings(API_REQUIRE_HTTPS=True, ANTHROPIC_API_KEY="test-key")
class QuickCaptureBase(TestCase):
    def setUp(self):
        cache.clear()
        self.alice = User.objects.create_user("alice", password="p")
        self.bob = User.objects.create_user("bob", password="p")
        self.alice_token = qc.generate_token(self.alice)
        self.bob_token = qc.generate_token(self.bob)
        patcher = mock.patch("tasks.quick_capture.parse_task_text", side_effect=fake_llm)
        self.llm = patcher.start()
        self.addCleanup(patcher.stop)

    def post(self, body, token=None, secure=True, raw=False, **extra):
        if token is not None:
            extra["HTTP_AUTHORIZATION"] = f"Bearer {token}"
        data = body if raw else json.dumps(body)
        return self.client.post(URL, data=data, content_type="application/json",
                                secure=secure, **extra)


class Auth(QuickCaptureBase):
    def test_valid_token_creates_task(self):
        r = self.post({"text": "buy milk"}, token=self.alice_token)
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.content.decode(), "Added: buy milk")
        self.assertTrue(r["Content-Type"].startswith("text/plain"))
        task = Task.objects.get(owner=self.alice)
        self.assertEqual(task.title, "buy milk")
        self.assertGreater(task.priority, 0)  # BR-4 via services.create_task

    def test_missing_token_rejected(self):
        r = self.post({"text": "buy milk"})
        self.assertEqual(r.status_code, 401)
        self.assertFalse(Task.objects.exists())
        self.llm.assert_not_called()

    def test_invalid_token_rejected(self):
        r = self.post({"text": "buy milk"}, token="mxd_not-a-real-token")
        self.assertEqual(r.status_code, 401)
        self.assertFalse(Task.objects.exists())

    def test_wrong_scheme_rejected(self):
        r = self.post({"text": "buy milk"}, HTTP_AUTHORIZATION=f"Token {self.alice_token}")
        self.assertEqual(r.status_code, 401)

    def test_session_alone_is_not_enough(self):
        self.client.login(username="alice", password="p")
        r = self.post({"text": "buy milk"})
        self.assertEqual(r.status_code, 401)
        self.assertFalse(Task.objects.exists())

    def test_token_scopes_task_to_its_owner(self):
        r = self.post({"text": "alice's task", "owner": self.bob.id}, token=self.alice_token)
        self.assertEqual(r.status_code, 201)
        self.assertEqual(Task.objects.filter(owner=self.alice).count(), 1)
        self.assertEqual(Task.objects.filter(owner=self.bob).count(), 0)
        # and bob's token only ever writes to bob
        self.post({"text": "bob's task"}, token=self.bob_token)
        self.assertEqual(list(Task.objects.filter(owner=self.bob).values_list("title", flat=True)),
                         ["bob's task"])

    def test_revoked_token_rejected(self):
        qc.revoke_token(self.alice)
        r = self.post({"text": "buy milk"}, token=self.alice_token)
        self.assertEqual(r.status_code, 401)

    def test_regenerated_token_invalidates_old(self):
        new = qc.generate_token(self.alice)
        self.assertEqual(self.post({"text": "a"}, token=self.alice_token).status_code, 401)
        self.assertEqual(self.post({"text": "a"}, token=new).status_code, 201)

    def test_inactive_user_rejected(self):
        self.alice.is_active = False
        self.alice.save()
        self.assertEqual(self.post({"text": "a"}, token=self.alice_token).status_code, 401)

    def test_plain_http_rejected(self):
        r = self.post({"text": "buy milk"}, token=self.alice_token, secure=False)
        self.assertEqual(r.status_code, 403)
        self.assertFalse(Task.objects.exists())

    def test_get_not_allowed(self):
        r = self.client.get(URL, secure=True, HTTP_AUTHORIZATION=f"Bearer {self.alice_token}")
        self.assertEqual(r.status_code, 405)

    def test_last_used_updated(self):
        self.post({"text": "a"}, token=self.alice_token)
        self.assertIsNotNone(ApiToken.objects.get(user=self.alice).last_used)


class Dates(QuickCaptureBase):
    def test_no_date_gives_dateless_inbox_task(self):
        self.post({"text": "buy milk"}, token=self.alice_token)
        task = Task.objects.get(owner=self.alice)
        self.assertIsNone(task.due_date)
        self.assertEqual(task.task_type, Task.Horizon.INBOX)  # BR-38: dateless → INBOX

    def _at(self, utc_dt):
        return mock.patch("django.utils.timezone.now", return_value=utc_dt)

    def test_relative_date_resolved_in_caller_timezone(self):
        # 02:00 UTC on Dec 21 is still Dec 20, 23:00 in Santiago (UTC-3 in December).
        now = datetime(2026, 12, 21, 2, 0, tzinfo=dt_tz.utc)
        with self._at(now):
            r1 = self.post({"text": "call mom tomorrow", "timezone": "America/Santiago"},
                           token=self.alice_token)
            r2 = self.post({"text": "call dad tomorrow", "timezone": "UTC"},
                           token=self.alice_token)
        self.assertEqual(r1.status_code, 201)
        self.assertEqual(r1.content.decode(), "Added: call mom — Mon Dec 21")
        self.assertEqual(r2.content.decode(), "Added: call dad — Tue Dec 22")
        mom = Task.objects.get(title="call mom")
        dad = Task.objects.get(title="call dad")
        self.assertEqual(mom.due_date.date(), date(2026, 12, 21))
        self.assertEqual(dad.due_date.date(), date(2026, 12, 22))
        # the model was given the caller's local "today"
        _, local_now, tz_name, _ = self.llm.call_args_list[0].args
        self.assertEqual((local_now.date(), tz_name), (date(2026, 12, 20), "America/Santiago"))

    def test_default_timezone_is_santiago(self):
        now = datetime(2026, 12, 21, 2, 0, tzinfo=dt_tz.utc)
        with self._at(now):
            self.post({"text": "call mom tomorrow"}, token=self.alice_token)
        _, local_now, tz_name, _ = self.llm.call_args.args
        self.assertEqual(tz_name, "America/Santiago")
        self.assertEqual(local_now.date(), date(2026, 12, 20))
        self.assertEqual(Task.objects.get().due_date.date(), date(2026, 12, 21))

    def test_dated_task_box_follows_date(self):
        self.post({"text": "call mom tomorrow"}, token=self.alice_token)
        task = Task.objects.get()
        self.assertEqual(task.task_type, services.horizon_for(task.due_date))  # BR-38

    def test_year_shown_when_not_this_year(self):
        self.assertEqual(qc.confirmation("x", date(2027, 1, 2), date(2026, 12, 30)),
                         "Added: x — Sat Jan 2, 2027")


class MalformedInput(QuickCaptureBase):
    def assert_400(self, r):
        self.assertEqual(r.status_code, 400)
        self.assertTrue(r.content.decode().startswith("Bad request:"))
        self.assertFalse(Task.objects.exists())
        self.llm.assert_not_called()

    def test_not_json(self):
        self.assert_400(self.post("not json{", token=self.alice_token, raw=True))

    def test_empty_body(self):
        self.assert_400(self.post("", token=self.alice_token, raw=True))

    def test_not_an_object(self):
        self.assert_400(self.post(["buy milk"], token=self.alice_token))

    def test_missing_text(self):
        self.assert_400(self.post({"timezone": "UTC"}, token=self.alice_token))

    def test_blank_text(self):
        self.assert_400(self.post({"text": "   "}, token=self.alice_token))

    def test_text_not_string(self):
        self.assert_400(self.post({"text": 42}, token=self.alice_token))

    def test_text_too_long(self):
        self.assert_400(self.post({"text": "a" * 1001}, token=self.alice_token))

    def test_unknown_timezone(self):
        self.assert_400(self.post({"text": "a", "timezone": "Mars/Base"}, token=self.alice_token))

    def test_timezone_path_traversal(self):
        self.assert_400(self.post({"text": "a", "timezone": "../etc/passwd"}, token=self.alice_token))

    def test_timezone_not_string(self):
        self.assert_400(self.post({"text": "a", "timezone": 3}, token=self.alice_token))

    def test_body_too_large(self):
        self.assert_400(self.post({"text": "a", "pad": "x" * 5000}, token=self.alice_token))


class FailuresAndLimits(QuickCaptureBase):
    def test_parse_failure_creates_nothing(self):
        self.llm.side_effect = qc.ParseFailed("refusal")
        r = self.post({"text": "a"}, token=self.alice_token)
        self.assertEqual(r.status_code, 502)
        self.assertFalse(Task.objects.exists())

    @override_settings(ANTHROPIC_API_KEY="")
    def test_not_configured(self):
        # no stored key (BR-41) and no env key → 503, and the LLM is never called
        self.assertEqual(self.post({"text": "a"}, token=self.alice_token).status_code, 503)
        self.llm.assert_not_called()

    def test_env_key_passed_to_llm(self):
        self.post({"text": "a"}, token=self.alice_token)
        self.assertEqual(self.llm.call_args.args[3], "test-key")

    def test_token_rate_limit(self):
        limit = qc.TOKEN_LIMITS[0][0]
        for _ in range(limit):
            self.assertEqual(self.post({"text": "a"}, token=self.alice_token).status_code, 201)
        r = self.post({"text": "a"}, token=self.alice_token)
        self.assertEqual(r.status_code, 429)
        self.assertEqual(self.llm.call_count, limit)  # the LLM isn't called when limited
        # limits are per token: bob is unaffected
        self.assertEqual(self.post({"text": "b"}, token=self.bob_token).status_code, 201)

    def test_failed_auth_rate_limit_per_ip(self):
        limit = qc.FAILED_AUTH_LIMIT[0]
        for _ in range(limit):
            self.assertEqual(self.post({"text": "a"}, token="mxd_bad").status_code, 401)
        # once blocked, even a valid token from that IP waits out the window
        self.assertEqual(self.post({"text": "a"}, token=self.alice_token).status_code, 429)


class Tokens(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("u", password="p")

    def test_stored_as_hash_only(self):
        raw = qc.generate_token(self.user)
        tok = ApiToken.objects.get(user=self.user)
        self.assertTrue(raw.startswith("mxd_"))
        self.assertNotEqual(tok.key_hash, raw)
        self.assertNotIn(raw, tok.key_hash)
        self.assertEqual(len(tok.key_hash), 64)
        self.assertEqual(tok.prefix, raw[:12])

    def test_one_token_per_user(self):
        qc.generate_token(self.user)
        qc.generate_token(self.user)
        self.assertEqual(ApiToken.objects.filter(user=self.user).count(), 1)

    def test_profile_generate_shows_token_once(self):
        self.client.login(username="u", password="p")
        r = self.client.post(reverse("api_token_generate"))
        self.assertEqual(r.status_code, 200)
        raw = r.context["new_token"]
        self.assertContains(r, raw)
        self.assertEqual(r["Cache-Control"], "no-store")
        r2 = self.client.get(reverse("profile"))
        self.assertNotContains(r2, raw)
        self.assertContains(r2, raw[:12])

    def test_profile_revoke(self):
        qc.generate_token(self.user)
        self.client.login(username="u", password="p")
        r = self.client.post(reverse("api_token_revoke"))
        self.assertRedirects(r, reverse("profile"))
        self.assertFalse(ApiToken.objects.filter(user=self.user).exists())

    def test_profile_requires_login(self):
        self.assertEqual(self.client.get(reverse("profile")).status_code, 302)
        self.assertEqual(self.client.post(reverse("api_token_generate")).status_code, 302)
        self.assertFalse(ApiToken.objects.exists())


def _response(text, stop_reason="end_turn"):
    return SimpleNamespace(stop_reason=stop_reason, _request_id="req_test",
                           content=[SimpleNamespace(type="text", text=text)])


@override_settings(ANTHROPIC_API_KEY="test-key", ANTHROPIC_MODEL="claude-opus-5-5")
class ClaudeCall(TestCase):
    """parse_task_text against a fake Anthropic client: request shape + response handling."""
    now = datetime(2026, 12, 21, 9, 0, tzinfo=dt_tz.utc)

    def _call(self, response):
        fake = mock.MagicMock()
        fake.beta.messages.create.return_value = response
        with mock.patch("anthropic.Anthropic", return_value=fake) as ctor:
            result = qc.parse_task_text("call the doctor friday", self.now, "UTC", "sk-ant-user-key")
        return result, fake.beta.messages.create.call_args.kwargs, ctor

    def test_request_shape(self):
        result, kwargs, ctor = self._call(_response('{"title": "call the doctor", "due_date": "2026-12-25"}'))
        self.assertEqual(result, qc.Parsed("call the doctor", date(2026, 12, 25)))
        self.assertEqual(ctor.call_args.kwargs["api_key"], "sk-ant-user-key")
        self.assertEqual(kwargs["model"], "claude-opus-5-5")
        self.assertEqual(kwargs["system"], qc.SYSTEM_PROMPT)
        self.assertEqual(kwargs["output_config"]["format"],
                         {"type": "json_schema", "schema": qc.OUTPUT_SCHEMA})
        user_msg = kwargs["messages"][0]["content"]
        self.assertIn("2026-12-21 (Monday)", user_msg)
        self.assertIn("Time zone: UTC", user_msg)
        self.assertIn("<text>call the doctor friday</text>", user_msg)

    def test_null_date(self):
        result, _, _ = self._call(_response('{"title": "buy milk", "due_date": null}'))
        self.assertEqual(result, qc.Parsed("buy milk", None))

    def test_refusal_raises(self):
        with self.assertRaises(qc.ParseFailed):
            self._call(_response("", stop_reason="refusal"))

    def test_invalid_output_raises(self):
        for bad in ('not json', '{"title": "", "due_date": null}',
                    '{"title": "x", "due_date": "next friday"}'):
            with self.subTest(bad=bad), self.assertRaises(qc.ParseFailed):
                self._call(_response(bad))

    def test_api_error_raises(self):
        import anthropic
        fake = mock.MagicMock()
        fake.beta.messages.create.side_effect = anthropic.APIConnectionError(request=mock.MagicMock())
        with mock.patch("anthropic.Anthropic", return_value=fake), self.assertRaises(qc.ParseFailed):
            qc.parse_task_text("a", self.now, "UTC", "sk-ant-k")
