"""Auth adapters — pluggable credential strategies for connectors.

An AuthAdapter declares which credential fields it needs and how to
apply them to outbound requests. Adapters are stateless; `bind()`
returns a per-call httpx auth object.
"""
from __future__ import annotations

from dataclasses import dataclass

import httpx

from .errors import CredentialError


@dataclass(frozen=True, slots=True)
class AuthAdapter:
    """Base adapter. Subclasses define `required_fields` and `bind`."""

    required_fields: tuple[str, ...] = ()
    #: Fields a connection may hold beyond the required ones, written by the
    #: connector's own Connect flow and never typed: Shopify's refresh token
    #: and when its access token runs out, which a pasted token has not.
    #: Read with the required ones wherever credentials are loaded
    #: (`stored_fields`); never needed for a connection to count as made.
    optional_fields: tuple[str, ...] = ()

    @property
    def stored_fields(self) -> tuple[str, ...]:
        """Every field a connection may hold: what a credential load reads."""
        return self.required_fields + tuple(f for f in self.optional_fields if f not in self.required_fields)

    def validate(self, credentials: dict[str, str]) -> None:
        missing = [f for f in self.required_fields if not credentials.get(f)]
        if missing:
            raise CredentialError(f"missing credential fields: {', '.join(missing)}")

    def bind(self, credentials: dict[str, str]) -> httpx.Auth:  # pragma: no cover
        raise NotImplementedError


class _BearerAuth(httpx.Auth):
    def __init__(self, token: str) -> None:
        self._token = token

    def auth_flow(self, request: httpx.Request):
        request.headers["Authorization"] = f"Bearer {self._token}"
        yield request


@dataclass(frozen=True, slots=True)
class BearerTokenAuth(AuthAdapter):
    """Static bearer token (WhatsApp Cloud API, Stripe, Notion...)."""

    required_fields: tuple[str, ...] = ("access_token",)

    def bind(self, credentials: dict[str, str]) -> httpx.Auth:
        self.validate(credentials)
        return _BearerAuth(credentials[self.required_fields[0]])


class _HeaderKeyAuth(httpx.Auth):
    def __init__(self, header: str, value: str) -> None:
        self._header, self._value = header, value

    def auth_flow(self, request: httpx.Request):
        request.headers[self._header] = self._value
        yield request


@dataclass(frozen=True, slots=True)
class ApiKeyAuth(AuthAdapter):
    """API key in a configurable header (Airtable legacy, Paystack...)."""

    header: str = "X-API-Key"
    required_fields: tuple[str, ...] = ("api_key",)

    def bind(self, credentials: dict[str, str]) -> httpx.Auth:
        self.validate(credentials)
        return _HeaderKeyAuth(self.header, credentials[self.required_fields[0]])


@dataclass(frozen=True, slots=True)
class ConnectionStringAuth(AuthAdapter):
    """Connection-string credential for non-HTTP transports (Postgres,
    MySQL, MongoDB...). `bind` is never called; connectors using this
    adapter supply a `context_factory` that consumes the string directly.
    """

    required_fields: tuple[str, ...] = ("connection_string",)

    def bind(self, credentials: dict[str, str]) -> httpx.Auth:
        raise NotImplementedError(
            "ConnectionStringAuth is transport-level; use a context_factory"
        )


class NoCredentials(AuthAdapter):
    """A connector that needs nothing from the vault: it reads Okwan's own
    store for the calling tenant (`files`). Nothing to save, nothing to
    send anywhere."""

    required_fields: tuple[str, ...] = ()

    def bind(self, credentials: dict[str, str]) -> httpx.Auth:
        raise TypeError("NoCredentials is not an HTTP auth; use a context_factory")

