"""BR-41 (spec/11): users' own Anthropic API keys, stored encrypted.

Unlike the BR-40 token (only ever compared, so hashed), this key has to be sent to
Anthropic in plain form, so it is Fernet-encrypted with env FIELD_ENCRYPTION_KEY and
decrypted per call. It is never rendered back in full.
"""
import logging
import re

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django.conf import settings

from .models import AnthropicCredential

log = logging.getLogger(__name__)

KEY_RE = re.compile(r"^sk-ant-\S{13,293}$")  # 20–300 chars, no whitespace


class EncryptionNotConfigured(Exception):
    """FIELD_ENCRYPTION_KEY is missing or malformed."""


class KeyRejected(Exception):
    """Anthropic says the key is invalid (or lacks permission)."""


class KeyCheckFailed(Exception):
    """The key couldn't be verified (network / Anthropic error)."""


class KeyUnreadable(Exception):
    """A stored key exists but no configured encryption key decrypts it."""


def _fernet() -> MultiFernet:
    keys = [k.strip() for k in settings.FIELD_ENCRYPTION_KEY.split(",") if k.strip()]
    if not keys:
        raise EncryptionNotConfigured()
    try:
        return MultiFernet([Fernet(k) for k in keys])
    except ValueError as e:
        log.error("FIELD_ENCRYPTION_KEY is not a valid Fernet key")
        raise EncryptionNotConfigured() from e


def encryption_available() -> bool:
    try:
        _fernet()
        return True
    except EncryptionNotConfigured:
        return False


def format_error(key: str) -> str | None:
    """A user-facing message if the key is obviously malformed, else None."""
    if not KEY_RE.match(key):
        return "Ключ должен начинаться с sk-ant- и не содержать пробелов."
    return None


def verify_with_anthropic(key: str) -> None:
    """A free call (list models) with this key. Raises KeyRejected / KeyCheckFailed."""
    import anthropic

    client = anthropic.Anthropic(api_key=key, timeout=10.0, max_retries=1)
    try:
        client.models.list(limit=1)
    except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as e:
        raise KeyRejected() from e
    except anthropic.APIError as e:
        log.warning("Anthropic key check failed: %s", e)
        raise KeyCheckFailed() from e


def save_key(user, key: str) -> AnthropicCredential:
    token = _fernet().encrypt(key.encode()).decode()
    cred, _ = AnthropicCredential.objects.update_or_create(
        user=user, defaults={"encrypted_key": token, "last4": key[-4:]})
    return cred


def delete_key(user) -> None:
    AnthropicCredential.objects.filter(user=user).delete()


def _decrypt(cred: AnthropicCredential) -> str:
    try:
        return _fernet().decrypt(cred.encrypted_key.encode()).decode()
    except (InvalidToken, EncryptionNotConfigured) as e:
        raise KeyUnreadable() from e


def key_for_user(user) -> str | None:
    """BR-41 precedence: the user's stored key, else the env key, else None.

    A stored key that can't be decrypted raises KeyUnreadable rather than silently
    falling back to the env key (which may belong to someone else).
    """
    cred = AnthropicCredential.objects.filter(user=user).first()
    if cred is not None:
        return _decrypt(cred)
    return settings.ANTHROPIC_API_KEY or None


def is_readable(cred: AnthropicCredential) -> bool:
    try:
        _decrypt(cred)
        return True
    except KeyUnreadable:
        return False
