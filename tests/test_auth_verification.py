"""Real RSA signature checks against locally generated provider certificates."""
import importlib.util
import json
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from datetime import datetime, timedelta, timezone

import jwt
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

MODULE_PATH = Path(__file__).resolve().parents[1] / 'account' / 'auth_verification.py'
spec = importlib.util.spec_from_file_location('auth_verification_under_test', MODULE_PATH)
auth = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = auth
spec.loader.exec_module(auth)


class IdentityVerificationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.other_private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'Local provider test')])
        certificate = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(cls.private.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(datetime.now(timezone.utc) - timedelta(minutes=1))
            .not_valid_after(datetime.now(timezone.utc) + timedelta(days=1))
            .sign(cls.private, hashes.SHA256()))
        cls.certificates = json.dumps({'test-key': certificate.public_bytes(serialization.Encoding.PEM).decode()}).encode()

    def setUp(self):
        self.environment = patch.dict(os.environ, {
            'GOOGLE_OAUTH_CLIENT_IDS': 'ios-client.apps.googleusercontent.com',
            'APPLE_SIGN_IN_AUDIENCES': 'com.kolosafo.bookflowapp',
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.google_request = patch.object(auth, 'Request', return_value=lambda *args, **kwargs: SimpleNamespace(status=200, data=self.certificates))
        self.google_request.start()
        self.addCleanup(self.google_request.stop)
        self.apple_keys = patch.object(auth, '_apple_keys', SimpleNamespace(get_signing_key_from_jwt=lambda token: SimpleNamespace(key=self.private.public_key())))
        self.apple_keys.start()
        self.addCleanup(self.apple_keys.stop)

    def token(self, provider='google', private=None, **changes):
        claims = {
            'sub': 'immutable-subject-123', 'email': 'Reader@Example.com', 'email_verified': True,
            'iat': int(time.time()) - 1, 'exp': int(time.time()) + 300,
            'iss': 'https://accounts.google.com' if provider == 'google' else 'https://appleid.apple.com',
            'aud': 'ios-client.apps.googleusercontent.com' if provider == 'google' else 'com.kolosafo.bookflowapp',
        }
        claims.update(changes)
        return jwt.encode(claims, private or self.private, algorithm='RS256', headers={'kid': 'test-key'})

    def test_google_verifies_signature_and_uses_immutable_subject(self):
        identity = auth.verify_google_identity(self.token())
        self.assertEqual(identity.subject, 'immutable-subject-123')
        self.assertEqual(identity.email, 'reader@example.com')

    def test_google_rejects_forged_signature_wrong_audience_issuer_expiry_and_unverified_email(self):
        for token in [self.token(private=self.other_private), self.token(aud='another-app'), self.token(iss='https://evil.example'), self.token(exp=1), self.token(email_verified=False), 'reader@example.com']:
            with self.subTest(token=token[:20]), self.assertRaises(auth.IdentityVerificationError):
                auth.verify_google_identity(token)

    def test_google_missing_audience_configuration_fails_closed(self):
        with patch.dict(os.environ, {'GOOGLE_OAUTH_CLIENT_IDS': ''}), self.assertRaises(auth.IdentityConfigurationError):
            auth.verify_google_identity(self.token())

    def test_apple_verifies_signature_audience_and_subject(self):
        identity = auth.verify_apple_identity(self.token('apple', email_verified='true'))
        self.assertEqual(identity.subject, 'immutable-subject-123')
        self.assertEqual(identity.provider, 'apple')

    def test_apple_rejects_forgery_wrong_audience_issuer_expiry_and_unverified_email(self):
        for token in [self.token('apple', private=self.other_private), self.token('apple', aud='another-app'), self.token('apple', iss='https://evil.example'), self.token('apple', exp=1), self.token('apple', email_verified=False), 'raw-apple-user-id']:
            with self.subTest(token=token[:20]), self.assertRaises(auth.IdentityVerificationError):
                auth.verify_apple_identity(token)

    def test_apple_does_not_require_email_on_returning_signed_identity(self):
        identity = auth.verify_apple_identity(self.token('apple', email=None))
        self.assertIsNone(identity.email)
        self.assertEqual(identity.subject, 'immutable-subject-123')

    def test_apple_missing_audience_configuration_fails_closed(self):
        with patch.dict(os.environ, {'APPLE_SIGN_IN_AUDIENCES': ''}), self.assertRaises(auth.IdentityConfigurationError):
            auth.verify_apple_identity(self.token('apple'))

    def test_missing_subject_is_rejected_for_both_providers(self):
        for provider, verifier in [('apple', auth.verify_apple_identity), ('google', auth.verify_google_identity)]:
            with self.subTest(provider=provider), self.assertRaises(auth.IdentityVerificationError):
                verifier(self.token(provider, sub=''))


if __name__ == '__main__':
    unittest.main()
