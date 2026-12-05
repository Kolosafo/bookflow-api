from pathlib import Path
import os
import sys
import time
import unittest
from unittest.mock import patch
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from account import apple_revocation as revocation
from account import auth_verification as verification


class AppleRevocationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.apple_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.client_key = ec.generate_private_key(ec.SECP256R1())
        cls.client_pem = cls.client_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()

    def setUp(self):
        self.client_id = 'com.kolosafo.bookflowapp'
        self.environment = patch.dict(os.environ, {
            'APPLE_SIGN_IN_AUDIENCES': self.client_id,
            'APPLE_SIGN_IN_TEAM_ID': 'TESTTEAM01', 'APPLE_SIGN_IN_KEY_ID': 'TESTKEY001',
            'APPLE_SIGN_IN_PRIVATE_KEY': self.client_pem,
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.keys = patch.object(verification, '_apple_keys', SimpleNamespace(get_signing_key_from_jwt=lambda token: SimpleNamespace(key=self.apple_key.public_key())))
        self.keys.start()
        self.addCleanup(self.keys.stop)

    def apple_token(self, subject='linked-apple-user'):
        return jwt.encode({'sub': subject, 'iat': int(time.time()) - 1, 'exp': int(time.time()) + 300,
            'aud': self.client_id, 'iss': 'https://appleid.apple.com', 'email': 'reader@example.test', 'email_verified': True,
        }, self.apple_key, algorithm='RS256', headers={'kid': 'test-key'})

    def response(self, body=None, status=200):
        return SimpleNamespace(status_code=status, json=lambda: body)

    def test_exchanges_fresh_code_and_revokes_refresh_token_with_signed_server_secret(self):
        def post(url, data, timeout):
            secret = jwt.decode(data['client_secret'], self.client_key.public_key(), algorithms=['ES256'], audience='https://appleid.apple.com', issuer='TESTTEAM01')
            self.assertEqual(secret['sub'], self.client_id)
            self.assertEqual(secret['exp'] - secret['iat'], 300)
            self.assertEqual(timeout, 10)
            self.assertEqual(data['client_id'], self.client_id)
            if url.endswith('/auth/token'):
                self.assertEqual(data['code'], 'fresh-one-use-code')
                self.assertEqual(data['grant_type'], 'authorization_code')
                return self.response({'id_token': self.apple_token(), 'refresh_token': 'provider-refresh'})
            self.assertEqual(url, 'https://appleid.apple.com/auth/revoke')
            self.assertEqual(data['token'], 'provider-refresh')
            self.assertEqual(data['token_type_hint'], 'refresh_token')
            return self.response()
        with patch.object(revocation.requests, 'post', side_effect=post) as request:
            self.assertTrue(revocation.revoke_apple_authorization('fresh-one-use-code', self.apple_token(), 'linked-apple-user'))
            self.assertEqual(request.call_count, 2)

    def test_proof_for_another_apple_user_cannot_revoke_any_tokens(self):
        with patch.object(revocation.requests, 'post') as request, self.assertRaises(verification.IdentityVerificationError):
            revocation.revoke_apple_authorization('fresh-code', self.apple_token('another-user'), 'linked-apple-user')
        request.assert_not_called()

    def test_exchanged_token_must_match_requested_user_and_audience(self):
        with patch.object(revocation.requests, 'post', return_value=self.response({'id_token': self.apple_token('another-user'), 'refresh_token': 'other-user-refresh'})) as request, self.assertRaises(verification.IdentityVerificationError):
            revocation.revoke_apple_authorization('fresh-code', self.apple_token(), 'linked-apple-user')
        self.assertEqual(request.call_count, 1, 'No revocation for another subject is allowed')

    def test_missing_server_key_has_an_explicit_unavailable_result(self):
        with patch.dict(os.environ, {'APPLE_SIGN_IN_PRIVATE_KEY': ''}), self.assertRaises(revocation.AppleRevocationUnavailable):
            revocation.revoke_apple_authorization('fresh-code', self.apple_token(), 'linked-apple-user')

    def test_provider_failure_does_not_claim_revocation_succeeded(self):
        with patch.object(revocation.requests, 'post', return_value=self.response({}, 400)), self.assertRaises(revocation.AppleRevocationUnavailable):
            revocation.revoke_apple_authorization('fresh-code', self.apple_token(), 'linked-apple-user')

    def test_absent_fresh_credentials_return_manual_followup_requirement(self):
        self.assertFalse(revocation.revoke_apple_authorization(None, None, 'linked-apple-user'))


if __name__ == '__main__':
    unittest.main()
