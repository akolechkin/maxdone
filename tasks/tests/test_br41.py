"""BR-41 (spec/11): the user's own Anthropic key, saved encrypted from the profile page.

Anthropic is mocked: the key check (models.list) and the parse call never leave the process.
"""
import json
from unittest import mock

from cryptography.fernet import Fernet
from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from tasks import anthropic_keys as ak
from tasks import quick_capture as qc
from tasks.models import AnthropicCredential, Task

KEY1 = Fernet.generate_key().decode()
KEY2 = Fernet.generate_key().decode()
USER_KEY = "sk-ant-api03-" + "a" * 40 + "WXYZ"


def ok_check(key):
    return None


@override_settings(FIELD_ENCRYPTION_KEY=KEY1, ANTHROPIC_API_KEY="")
class SaveKey(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("u", password="p")
        self.client.login(username="u", password="p")

    def save(self, key, check=ok_check):
        with mock.patch("tasks.anthropic_keys.verify_with_anthropic", side_effect=check) as m:
            r = self.client.post(reverse("anthropic_key_save"), {"anthropic_key": key})
        return r, m

    def test_saved_encrypted_and_shown_masked(self):
        r, check = self.save(USER_KEY)
        self.assertEqual(r.status_code, 200)
        check.assert_called_once_with(USER_KEY)
        cred = AnthropicCredential.objects.get(user=self.user)
        self.assertNotIn(USER_KEY, cred.encrypted_key)
        self.assertEqual(cred.last4, "WXYZ")
        self.assertEqual(ak.key_for_user(self.user), USER_KEY)
        # the full key is never rendered back, on save or later
        self.assertNotContains(r, USER_KEY)
        self.assertContains(r, "sk-ant-…WXYZ")
        self.assertNotContains(self.client.get(reverse("profile")), USER_KEY)

    def test_replace(self):
        self.save(USER_KEY)
        other = "sk-ant-api03-" + "b" * 40 + "QRST"
        self.save(other)
        self.assertEqual(AnthropicCredential.objects.filter(user=self.user).count(), 1)
        self.assertEqual(ak.key_for_user(self.user), other)

    def test_bad_format_not_saved_and_not_checked(self):
        for bad in ("", "hello", "sk-ant-short", "sk-ant-has space in it 123456", "sk-" + "a" * 40):
            with self.subTest(bad=bad):
                r, check = self.save(bad)
                self.assertEqual(r.status_code, 422)
                check.assert_not_called()
        self.assertFalse(AnthropicCredential.objects.exists())

    def test_rejected_key_not_saved(self):
        def reject(key):
            raise ak.KeyRejected()
        r, _ = self.save(USER_KEY, check=reject)
        self.assertEqual(r.status_code, 422)
        self.assertContains(r, "отклонил", status_code=422)
        self.assertFalse(AnthropicCredential.objects.exists())

    def test_unverifiable_key_not_saved(self):
        def down(key):
            raise ak.KeyCheckFailed()
        r, _ = self.save(USER_KEY, check=down)
        self.assertEqual(r.status_code, 422)
        self.assertFalse(AnthropicCredential.objects.exists())

    @override_settings(FIELD_ENCRYPTION_KEY="")
    def test_no_encryption_key_cannot_save(self):
        r, check = self.save(USER_KEY)
        self.assertEqual(r.status_code, 422)
        check.assert_not_called()
        self.assertFalse(AnthropicCredential.objects.exists())
        self.assertContains(self.client.get(reverse("profile")), "FIELD_ENCRYPTION_KEY")

    @override_settings(FIELD_ENCRYPTION_KEY="not-a-fernet-key")
    def test_malformed_encryption_key_cannot_save(self):
        r, _ = self.save(USER_KEY)
        self.assertEqual(r.status_code, 422)
        self.assertFalse(AnthropicCredential.objects.exists())

    def test_delete(self):
        self.save(USER_KEY)
        r = self.client.post(reverse("anthropic_key_delete"))
        self.assertRedirects(r, reverse("profile"))
        self.assertFalse(AnthropicCredential.objects.exists())

    def test_requires_login(self):
        self.client.logout()
        r, check = self.save(USER_KEY)
        self.assertEqual(r.status_code, 302)
        check.assert_not_called()
        self.assertEqual(self.client.post(reverse("anthropic_key_delete")).status_code, 302)
        self.assertFalse(AnthropicCredential.objects.exists())


class Rotation(TestCase):
    def test_old_key_still_decrypts_after_rotation(self):
        user = User.objects.create_user("u", password="p")
        with override_settings(FIELD_ENCRYPTION_KEY=KEY1):
            ak.save_key(user, USER_KEY)
        with override_settings(FIELD_ENCRYPTION_KEY=f"{KEY2},{KEY1}"):
            self.assertEqual(ak.key_for_user(user), USER_KEY)
        with override_settings(FIELD_ENCRYPTION_KEY=KEY2):
            with self.assertRaises(ak.KeyUnreadable):
                ak.key_for_user(user)


class VerifyWithAnthropic(TestCase):
    def _client(self, exc=None):
        fake = mock.MagicMock()
        if exc:
            fake.models.list.side_effect = exc
        return mock.patch("anthropic.Anthropic", return_value=fake), fake

    def test_ok_uses_the_pasted_key(self):
        patcher, fake = self._client()
        with patcher as ctor:
            ak.verify_with_anthropic(USER_KEY)
        self.assertEqual(ctor.call_args.kwargs["api_key"], USER_KEY)
        fake.models.list.assert_called_once()

    def test_auth_error_is_rejected(self):
        import anthropic
        resp = mock.MagicMock(status_code=401, headers={})
        patcher, _ = self._client(anthropic.AuthenticationError("bad", response=resp, body=None))
        with patcher, self.assertRaises(ak.KeyRejected):
            ak.verify_with_anthropic(USER_KEY)

    def test_connection_error_is_check_failed(self):
        import anthropic
        patcher, _ = self._client(anthropic.APIConnectionError(request=mock.MagicMock()))
        with patcher, self.assertRaises(ak.KeyCheckFailed):
            ak.verify_with_anthropic(USER_KEY)


@override_settings(API_REQUIRE_HTTPS=False, FIELD_ENCRYPTION_KEY=KEY1, ANTHROPIC_API_KEY="env-key")
class EndpointUsesUserKey(TestCase):
    """BR-41 precedence in the BR-40 endpoint: stored user key → env key → 503."""

    def setUp(self):
        cache.clear()
        self.alice = User.objects.create_user("alice", password="p")
        self.bob = User.objects.create_user("bob", password="p")
        self.alice_tok = qc.generate_token(self.alice)
        self.bob_tok = qc.generate_token(self.bob)
        patcher = mock.patch("tasks.quick_capture.parse_task_text",
                             return_value=qc.Parsed("buy milk", None))
        self.llm = patcher.start()
        self.addCleanup(patcher.stop)

    def post(self, token):
        return self.client.post("/api/task/quick/", data=json.dumps({"text": "buy milk"}),
                                content_type="application/json",
                                HTTP_AUTHORIZATION=f"Bearer {token}")

    def used_key(self):
        return self.llm.call_args.args[3]

    def test_user_key_preferred_over_env(self):
        ak.save_key(self.alice, USER_KEY)
        self.assertEqual(self.post(self.alice_tok).status_code, 201)
        self.assertEqual(self.used_key(), USER_KEY)

    def test_env_key_when_user_has_none(self):
        self.assertEqual(self.post(self.alice_tok).status_code, 201)
        self.assertEqual(self.used_key(), "env-key")

    def test_keys_not_mixed_between_users(self):
        ak.save_key(self.alice, USER_KEY)
        bob_key = "sk-ant-api03-" + "c" * 40 + "BOBK"
        ak.save_key(self.bob, bob_key)
        self.post(self.bob_tok)
        self.assertEqual(self.used_key(), bob_key)
        self.post(self.alice_tok)
        self.assertEqual(self.used_key(), USER_KEY)

    @override_settings(ANTHROPIC_API_KEY="")
    def test_no_key_anywhere_is_503(self):
        self.assertEqual(self.post(self.alice_tok).status_code, 503)
        self.llm.assert_not_called()
        self.assertFalse(Task.objects.exists())

    def test_unreadable_key_is_503_without_env_fallback(self):
        ak.save_key(self.alice, USER_KEY)
        with override_settings(FIELD_ENCRYPTION_KEY=KEY2):
            self.assertEqual(self.post(self.alice_tok).status_code, 503)
            self.llm.assert_not_called()
            self.client.login(username="alice", password="p")
            self.assertContains(self.client.get(reverse("profile")), "не расшифровывается")
