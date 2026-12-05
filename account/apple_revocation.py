"""Exchange a fresh native Apple authorization code and revoke its user token.

Provider secrets stay on the server. No token response is stored in account data.
"""
import os
import time
import jwt
import requests
from .auth_verification import IdentityVerificationError, verify_apple_identity


class AppleRevocationUnavailable(RuntimeError):
    pass


def _client_secret(client_id):
    team = os.environ.get('APPLE_SIGN_IN_TEAM_ID')
    key_id = os.environ.get('APPLE_SIGN_IN_KEY_ID')
    private_key = os.environ.get('APPLE_SIGN_IN_PRIVATE_KEY', '').replace('\\n', '\n')
    if not team or not key_id or not private_key:
        raise AppleRevocationUnavailable('Apple revocation is not configured')
    now = int(time.time())
    try:
        return jwt.encode({
            'iss': team, 'iat': now, 'exp': now + 300,
            'aud': 'https://appleid.apple.com', 'sub': client_id,
        }, private_key, algorithm='ES256', headers={'kid': key_id})
    except Exception as error:
        raise AppleRevocationUnavailable('Apple revocation key is unavailable') from error


def revoke_apple_authorization(code, identity_token, expected_subject):
    if not code or not identity_token or not expected_subject:
        return False
    identity = verify_apple_identity(identity_token)
    if identity.subject != expected_subject or not identity.audience:
        raise IdentityVerificationError('Use the Apple Account linked to BookFlow')
    client_id = identity.audience
    client_secret = _client_secret(client_id)
    try:
        exchange = requests.post('https://appleid.apple.com/auth/token', data={
            'client_id': client_id, 'client_secret': client_secret,
            'code': code, 'grant_type': 'authorization_code',
        }, timeout=10)
        if exchange.status_code != 200:
            raise AppleRevocationUnavailable('Apple authorization could not be exchanged')
        tokens = exchange.json()
        returned = verify_apple_identity(tokens.get('id_token'))
        if returned.subject != expected_subject or returned.audience != client_id:
            raise IdentityVerificationError('Apple authorization does not match this account')
        refresh = tokens.get('refresh_token')
        token = refresh or tokens.get('access_token')
        if not isinstance(token, str) or not token:
            raise AppleRevocationUnavailable('Apple returned no token to revoke')
        revoked = requests.post('https://appleid.apple.com/auth/revoke', data={
            'client_id': client_id, 'client_secret': client_secret,
            'token': token, 'token_type_hint': 'refresh_token' if refresh else 'access_token',
        }, timeout=10)
        if revoked.status_code != 200:
            raise AppleRevocationUnavailable('Apple revocation is temporarily unavailable')
        return True
    except (IdentityVerificationError, AppleRevocationUnavailable):
        raise
    except Exception as error:
        raise AppleRevocationUnavailable('Apple revocation is temporarily unavailable') from error
