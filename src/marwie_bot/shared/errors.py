from __future__ import annotations

import re
import secrets

import discord
from discord import app_commands

_ERROR_TEXT_LIMIT = 160
_WHITESPACE_RE = re.compile(r"\s+")


def is_ambiguous_discord_http_error(error: discord.HTTPException) -> bool:
    """Return True for proxy/gateway HTTP statuses where Discord may already have accepted the request."""
    return getattr(error, "status", None) in {502, 504}


class UserFacingCommandError(Exception):
    """An operational error whose message is safe to show to the command invoker."""

    def __init__(self, user_message: str) -> None:
        super().__init__(user_message)
        self.user_message = user_message


class DomainValidationError(UserFacingCommandError):
    """Raised when command or service inputs violate domain invariants."""


class PermissionDeniedError(UserFacingCommandError):
    """Raised when a caller or the bot lacks required live permissions."""


class ResourceNotConfiguredError(UserFacingCommandError):
    """Raised when a required Discord resource mapping is missing or stale."""


class ExternalDeliveryError(UserFacingCommandError):
    """Raised when an external Discord or HTTP delivery step fails."""

    def __init__(
        self,
        message: str,
        *,
        stage: str,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.stage = stage
        self.retryable = retryable


def new_error_reference() -> str:
    """Return an 8-character uppercase hexadecimal reference for log correlation."""
    return secrets.token_hex(4).upper()


def build_failure_message(error: Exception, error_reference: str) -> str:
    if isinstance(error, UserFacingCommandError):
        lead = error.user_message
    else:
        lead = "The command failed unexpectedly."
    return f"{lead}\nError reference: `{error_reference}`."


def describe_check_failure(
    error: app_commands.CheckFailure | PermissionDeniedError,
) -> str:
    """Return a safe user-facing message for an application command check failure."""
    if isinstance(error, PermissionDeniedError):
        return error.user_message
    if isinstance(error, app_commands.BotMissingPermissions):
        missing = ", ".join(error.missing_permissions)
        return f"I am missing permissions: `{missing}`."
    if isinstance(error, app_commands.NoPrivateMessage):
        return "This command can only be used inside a server."
    return "You do not have permission to use this command."


def describe_discord_failure(context: str, error: discord.HTTPException) -> str:
    if isinstance(error, discord.Forbidden):
        return (
            f"{context}: Discord denied the action. Check the bot's permissions and role hierarchy."
        )
    if isinstance(error, discord.NotFound):
        return f"{context}: the Discord resource no longer exists."

    raw_text = str(getattr(error, "text", "")).strip()
    clean_text = _WHITESPACE_RE.sub(" ", raw_text)
    if len(clean_text) > _ERROR_TEXT_LIMIT:
        clean_text = f"{clean_text[: _ERROR_TEXT_LIMIT - 1]}…"

    code = getattr(error, "code", 0)
    if clean_text:
        return f"{context}: Discord API error {code} ({clean_text})."
    return f"{context}: Discord rejected the request with API error {code}."
