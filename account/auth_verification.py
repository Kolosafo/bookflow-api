"""Verify provider-issued identity JWTs before looking up a BookFlow account.

No client-supplied email, user ID, or decoded unsigned claim is an identity proof.
Provider audiences must be configured explicitly in the server environment.
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import partial
import os

import jwt
from google.auth.transport.requests import Request
from google.oauth2 import id_token


class IdentityVerificationError(ValueError):
    pass


class IdentityConfigurationError(IdentityVerificationError):
    pass


def is_identity_jwt_format(token):
    """Classify old provider payloads for an actionable update response only.

    This does not authenticate a token; the provider verifier must still run.
    """
    if not isinstance(token, str):
        return False
    try:
        header = jwt.get_unverified_header(token)
        return header.get('alg') == 'RS256' and bool(header.get('kid'))
    except Exception:
        return False


@dataclass(frozen=True)
class VerifiedIdentity:
    provider: str
    subject: str
    email: str | None
    audience: str | None = None


def configured_audiences(variable):
    values = [value.strip() for value in os.environ.get(variable, "").split(",") if value.strip()]
    if not values:
        raise IdentityConfigurationError(f"{variable} is not configured")
    return values


def _identity(provider, claims):
    subject = claims.get("sub")
    if not isinstance(subject, str) or not subject or len(subject) > 255:
        raise IdentityVerificationError("A valid provider subject is required")
    email = claims.get("email")
    verified = claims.get("email_verified") in (True, "true")
    if email and (not isinstance(email, str) or not verified):
        raise IdentityVerificationError("A verified provider email is required")
    audience = claims.get("aud")
    return VerifiedIdentity(provider, subject, email.strip().lower() if email else None, audience if isinstance(audience, str) else None)


def verify_google_identity(token):
    audiences = configured_audiences("GOOGLE_OAUTH_CLIENT_IDS")
    if not isinstance(token, str) or not token:
        raise IdentityVerificationError("A Google identity token is required")
    try:
        claims = id_token.verify_oauth2_token(
            token, partial(Request(), timeout=10), audience=audiences,
        )
        # google-auth verifies the signature, expiry, issued-at, issuer and audience.
        if not claims.get("exp") or not claims.get("iat"):
            raise IdentityVerificationError("Token dates are required")
        identity = _identity("google", claims)
        if not identity.email:
            raise IdentityVerificationError("A verified Google email is required")
        return identity
    except IdentityVerificationError:
        raise
    except Exception as error:
        raise IdentityVerificationError("Unable to verify Google sign-in") from error


_apple_keys = jwt.PyJWKClient(
    "https://appleid.apple.com/auth/keys", cache_keys=True, lifespan=3600, timeout=10,
)


def verify_apple_identity(token):
    audiences = configured_audiences("APPLE_SIGN_IN_AUDIENCES")
    if not isinstance(token, str) or not token:
        raise IdentityVerificationError("An Apple identity token is required")
    try:
        header = jwt.get_unverified_header(token)
        if header.get("alg") != "RS256" or not header.get("kid"):
            raise IdentityVerificationError("Unsupported Apple signing key")
        key = _apple_keys.get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token, key.key, algorithms=["RS256"], audience=audiences,
            issuer="https://appleid.apple.com",
            options={"require": ["exp", "iat", "iss", "aud", "sub"]},
        )
        return _identity("apple", claims)
    except IdentityVerificationError:
        raise
    except Exception as error:
        raise IdentityVerificationError("Unable to verify Apple sign-in") from error
