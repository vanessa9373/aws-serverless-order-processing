"""Verified API Gateway JWT authorizer subject extraction.

HTTP API JWT authorizers validate the token signature, issuer, audience, and
scopes before invoking the Lambda and pass the verified claims in
``requestContext.authorizer.jwt.claims``. Handlers derive the caller's
identity solely from that verified ``sub`` claim -- never from request bodies,
arbitrary headers, or unverified JWT payloads.
"""
from __future__ import annotations

MAX_SUBJECT_BYTES = 256


class AuthenticationError(Exception):
    """Raised when an event lacks a valid verified JWT subject claim.

    Exception messages intentionally contain no claim values or caller data so
    they are safe to handle without leaking identity.
    """


def normalize_verified_subject(value: object) -> str:
    """Validate and return a verified JWT subject claim.

    Rejects non-strings, empty or whitespace-padded values, values longer than
    :data:`MAX_SUBJECT_BYTES` UTF-8 bytes, and control characters. Callers must
    never log the returned subject.
    """
    if not isinstance(value, str) or not value:
        raise AuthenticationError("missing verified subject")
    if value != value.strip():
        raise AuthenticationError("invalid verified subject")
    if len(value.encode("utf-8")) > MAX_SUBJECT_BYTES:
        raise AuthenticationError("invalid verified subject")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise AuthenticationError("invalid verified subject")
    return value


def extract_verified_subject(event: object) -> str:
    """Return the verified JWT ``sub`` claim from an API Gateway event.

    Only ``requestContext.authorizer.jwt.claims.sub`` is accepted. Missing or
    malformed authorizer data raises :class:`AuthenticationError` without
    including any raw claim or header content in the error.
    """
    if not isinstance(event, dict):
        raise AuthenticationError("missing verified subject")
    request_context = event.get("requestContext")
    if not isinstance(request_context, dict):
        raise AuthenticationError("missing verified subject")
    authorizer = request_context.get("authorizer")
    if not isinstance(authorizer, dict):
        raise AuthenticationError("missing verified subject")
    jwt = authorizer.get("jwt")
    if not isinstance(jwt, dict):
        raise AuthenticationError("missing verified subject")
    claims = jwt.get("claims")
    if not isinstance(claims, dict):
        raise AuthenticationError("missing verified subject")
    try:
        return normalize_verified_subject(claims.get("sub"))
    except AuthenticationError:
        raise AuthenticationError("invalid verified subject") from None
