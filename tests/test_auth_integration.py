"""Import the staged Django views unchanged and exercise them with SQLite.

Only outbound email, scheduler and provider verification calls are replaced.
Cryptographic provider verification is covered by test_auth_verification.py.
"""
from datetime import timedelta
from pathlib import Path
import sys
import types
import base64
import importlib.util
import unittest
from unittest.mock import patch

STAGED = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(STAGED))
from django.conf import settings
settings.configure(
    SECRET_KEY='local-integration-tests-only', USE_TZ=True,
    INSTALLED_APPS=['django.contrib.auth', 'django.contrib.contenttypes', 'account'],
    DATABASES={'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}},
    AUTH_USER_MODEL='account.User', RATELIMIT_ENABLE=False,
    REST_FRAMEWORK={'DEFAULT_AUTHENTICATION_CLASSES': ['account.authentication.BookFlowJWTAuthentication']},
    SIMPLE_JWT={'ACCESS_TOKEN_LIFETIME': timedelta(minutes=5), 'ROTATE_REFRESH_TOKENS': True},
    PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'],
    EMAIL_HOST_USER='local@example.test',
)
import django
django.setup()
from django.db import connection
from django.db import models
from django.db.migrations.state import ModelState, ProjectState
from django.utils import timezone
from account.models import User, OTPService, UserSubscriptionUsage
from account.actions import save_otp, validate_otp
from account.auth_verification import VerifiedIdentity, IdentityVerificationError
from account.apple_revocation import AppleRevocationUnavailable
from django.apps import apps

for model in apps.get_models():
    with connection.schema_editor() as editor:
        editor.create_model(model)

email_codes = []
def send_verification(email, otp):
    email_codes.append((email, otp))
def free_trial(user):
    user.subscription = 'basic'
    user.save(update_fields=['subscription'])

books = types.ModuleType('books')
books.__path__ = []
tasks = types.ModuleType('books.tasks')
tasks.SCHEDULE_FREE_TIER = lambda: None
tasks.single_free_trial = free_trial
sys.modules['books'] = books
sys.modules['books.tasks'] = tasks
email_module = types.ModuleType('account.emailFunc')
email_module.send_verification_email = send_verification
email_module.send_free_trial_email = lambda *args: None
sys.modules['account.emailFunc'] = email_module

from account import views
from account.authentication import BookFlowJWTAuthentication
from rest_framework.test import APIRequestFactory, force_authenticate
from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.tokens import RefreshToken


class AuthenticationIntegrationTests(unittest.TestCase):
    counter = 0

    def setUp(self):
        type(self).counter += 1
        self.number = type(self).counter
        self.email = f'reader{self.number}@example.test'
        self.factory = APIRequestFactory()

    def post(self, view, path, data):
        request = self.factory.post(path, data, format='json', REMOTE_ADDR='127.0.0.1', HTTP_X_BOOKFLOW_AUTH_VERSION='2')
        return view(request)

    def create_user(self, **fields):
        return User.objects.create_user(email=self.email, username=f'reader{self.number}', password='StrongPassword1', **fields)

    def provider_token_shape(self):
        # The real signature/claim checks have their own RSA certificate suite.
        return base64.urlsafe_b64encode(b'{"alg":"RS256","kid":"test-key"}').decode().rstrip('=') + '.e30.c2ln'

    def test_registration_requires_username_and_issues_no_tokens_before_otp(self):
        response = self.post(views.register, '/account/register/', {
            'email': self.email, 'username': f'reader{self.number}', 'password': 'StrongPassword1',
            'password_confirm': 'StrongPassword1', 'deviceId': f'device-{self.number}', 'timezone': 1,
        })
        self.assertLess(response.status_code, 300, response.data)
        self.assertNotIn('access', response.data)
        self.assertNotIn('refresh', response.data)
        self.assertEqual(response.data['data']['status'], 'not activated')
        self.assertTrue(OTPService.objects.filter(email=self.email, type='email_verification').exists())

    def test_otp_confirmation_returns_canonical_activated_profile_and_first_session(self):
        user = self.create_user()
        save_otp(self.email, '1234', 'email_verification')
        response = self.post(views.confirm_email, '/account/confirm_email/', {'email': self.email, 'otp': '1234'})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['access'])
        self.assertTrue(response.data['refresh'])
        self.assertEqual(response.data['data']['status'], 'activated')
        self.assertEqual(response.data['data']['subscription'], 'basic')
        user.refresh_from_db()
        self.assertEqual(user.auth_version, 1)
        self.assertFalse(validate_otp(self.email, '1234', 'email_verification'), 'A used code must not work twice')
        self.assertEqual(str(RefreshToken(response.data['refresh'])['user_id']), str(user.id))

    def test_password_login_cannot_skip_email_verification(self):
        self.create_user()
        response = self.post(views.MyTokenObtainPairView.as_view(), '/account/login/', {'email': self.email, 'password': 'StrongPassword1'})
        self.assertEqual(response.status_code, 403, response.data)
        self.assertEqual(response.data['errors'], 'EmailVerificationRequired')
        self.assertNotIn('access', response.data)

    def test_password_login_returns_full_activated_profile(self):
        self.create_user(status='activated', subscription='premium')
        response = self.post(views.MyTokenObtainPairView.as_view(), '/account/login/', {'email': self.email, 'password': 'StrongPassword1'})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['data']['subscription'], 'premium')
        self.assertTrue(response.data['access'])

    def test_email_only_biometric_login_no_longer_mints_tokens(self):
        self.create_user(status='activated')
        response = self.post(views.biometric_login, '/account/bio_login/', {'email': self.email})
        self.assertEqual(response.status_code, 410)
        self.assertNotIn('access', response.data)

    def test_google_uses_verified_subject_email_and_rejects_unverified_token(self):
        with patch.object(views, 'verify_google_identity', side_effect=IdentityVerificationError('forged')):
            rejected = self.post(views.google_auth, '/account/google_auth/', {'email': self.email, 'token': self.provider_token_shape()})
        self.assertEqual(rejected.status_code, 401)
        self.assertFalse(User.objects.filter(email=self.email).exists())
        verified = VerifiedIdentity('google', f'google-{self.number}', self.email)
        with patch.object(views, 'verify_google_identity', return_value=verified):
            accepted = self.post(views.google_auth, '/account/google_auth/', {'email': 'attacker@example.test', 'token': self.provider_token_shape()})
            repeated = self.post(views.google_auth, '/account/google_auth/', {'email': 'different@example.test', 'token': self.provider_token_shape()})
        self.assertEqual(accepted.status_code, 200, accepted.data)
        self.assertEqual(accepted.data['data']['email'], self.email)
        self.assertTrue(accepted.data['newUser'])
        self.assertFalse(repeated.data['newUser'])
        self.assertEqual(accepted.data['data']['id'], repeated.data['data']['id'])

    def test_apple_returning_subject_works_when_credential_email_is_missing(self):
        user = self.create_user(status='activated', apple_user_id=f'apple-{self.number}', is_apple_signin=True)
        with patch.object(views, 'verify_apple_identity', return_value=VerifiedIdentity('apple', user.apple_user_id, None)):
            response = self.post(views.apple_auth, '/account/apple_auth/', {'token': self.provider_token_shape(), 'email': None})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['data']['id'], str(user.id))
        self.assertFalse(response.data['newUser'])

    def test_suspended_account_cannot_refresh_or_use_existing_access_token(self):
        user = self.create_user(status='suspended')
        refresh = RefreshToken.for_user(user)
        response = self.post(views.BookFlowTokenRefreshView.as_view(), '/account/token/refresh/', {'refresh': str(refresh)})
        self.assertIn(response.status_code, (401, 403), response.data)
        with self.assertRaises(AuthenticationFailed):
            BookFlowJWTAuthentication().get_user(refresh.access_token)

    def test_refresh_endpoint_rotates_valid_session_and_me_returns_profile(self):
        user = self.create_user(status='activated')
        refresh = RefreshToken.for_user(user)
        response = self.post(views.BookFlowTokenRefreshView.as_view(), '/account/token/refresh/', {'refresh': str(refresh)})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['access'])
        self.assertTrue(response.data['refresh'])
        request = self.factory.get('/account/me/')
        force_authenticate(request, user=user)
        profile = views.current_account(request)
        self.assertEqual(profile.data['data']['email'], self.email)

    def test_codes_expire_and_lock_after_five_wrong_attempts(self):
        save_otp(self.email, '1234', 'password_reset')
        for _ in range(5):
            self.assertFalse(validate_otp(self.email, '0000', 'password_reset'))
        self.assertFalse(validate_otp(self.email, '1234', 'password_reset'))
        save_otp(self.email, '2345', 'password_reset')
        OTPService.objects.filter(email=self.email).update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertFalse(validate_otp(self.email, '2345', 'password_reset'))

    def test_resending_replaces_previous_same_purpose_code_only(self):
        save_otp(self.email, '1234', 'email_verification')
        save_otp(self.email, '4321', 'password_reset')
        save_otp(self.email, '2345', 'email_verification')
        self.assertFalse(validate_otp(self.email, '1234', 'email_verification'))
        self.assertTrue(validate_otp(self.email, '2345', 'email_verification'))
        self.assertTrue(validate_otp(self.email, '4321', 'password_reset'))

    def test_apple_account_deletion_revokes_then_deletes_data(self):
        user = self.create_user(status='activated', apple_user_id='linked-apple-user', is_apple_signin=True)
        request = self.factory.post('/account/delete_account/', {'reason': '', 'additionalFeedback': '', 'appleAuthorizationCode': 'fresh-code', 'appleIdentityToken': 'signed-proof'}, format='json')
        force_authenticate(request, user=user)
        with patch.object(views, 'revoke_apple_authorization', return_value=True) as revoke:
            response = views.delete_account(request)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(User.objects.filter(id=user.id).exists())
        self.assertFalse(response.data['data']['apple_revocation_required'])
        revoke.assert_called_once_with('fresh-code', 'signed-proof', 'linked-apple-user')

    def test_apple_provider_outage_does_not_block_account_deletion(self):
        user = self.create_user(status='activated', apple_user_id='linked-apple-user', is_apple_signin=True)
        request = self.factory.post('/account/delete_account/', {'reason': '', 'additionalFeedback': ''}, format='json')
        force_authenticate(request, user=user)
        with patch.object(views, 'revoke_apple_authorization', side_effect=AppleRevocationUnavailable('offline')):
            response = views.delete_account(request)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(User.objects.filter(id=user.id).exists())
        self.assertTrue(response.data['data']['apple_revocation_required'])

    def test_legacy_signup_gets_update_required_before_account_creation(self):
        request = self.factory.post('/account/register/', {'email': self.email, 'username': f'reader{self.number}', 'password': 'StrongPassword1', 'password_confirm': 'StrongPassword1'}, format='json')
        response = views.register(request)
        self.assertEqual(response.status_code, 426)
        self.assertEqual(response.data['errors'], 'AppUpdateRequired')
        self.assertIn('Update BookFlow', response.data['message'])
        self.assertFalse(User.objects.filter(email=self.email).exists())

    def test_legacy_otp_client_gets_update_required_before_activation(self):
        user = self.create_user()
        save_otp(self.email, '1234', 'email_verification')
        request = self.factory.post('/account/confirm_email/', {'email': self.email, 'otp': '1234'}, format='json')
        response = views.confirm_email(request)
        self.assertEqual(response.status_code, 426)
        self.assertEqual(response.data['errors'], 'AppUpdateRequired')
        user.refresh_from_db()
        self.assertEqual(user.status, 'not activated')

    def test_legacy_unsigned_provider_payloads_get_explicit_update_response(self):
        for view, raw in [(views.google_auth, 'ya29.legacy-access-token'), (views.apple_auth, '001373.legacy-apple-user-id.2111')]:
            response = self.post(view, '/account/provider_auth/', {'email': self.email, 'token': raw})
            self.assertEqual(response.status_code, 426, response.data)
            self.assertEqual(response.data['errors'], 'AppUpdateRequired')
            self.assertIn('apps.apple.com', response.data['update_url'])
        self.assertFalse(User.objects.filter(email=self.email).exists())

    def test_legacy_activated_access_and_refresh_tokens_remain_valid(self):
        user = self.create_user(status='activated')
        legacy_refresh = RefreshToken.for_user(user)
        self.assertNotIn('auth_version', legacy_refresh)
        authenticated = BookFlowJWTAuthentication().get_user(legacy_refresh.access_token)
        self.assertEqual(authenticated.id, str(user.id))
        response = self.post(views.BookFlowTokenRefreshView.as_view(), '/account/token/refresh/', {'refresh': str(legacy_refresh)})
        self.assertEqual(response.status_code, 200, response.data)

    def test_legacy_pending_tokens_never_become_usable_after_otp_activation(self):
        user = self.create_user()
        pending_refresh = RefreshToken.for_user(user)
        pending_access = pending_refresh.access_token
        save_otp(self.email, '1234', 'email_verification')
        confirmed = self.post(views.confirm_email, '/account/confirm_email/', {'email': self.email, 'otp': '1234'})
        self.assertEqual(confirmed.status_code, 200, confirmed.data)
        with self.assertRaises(AuthenticationFailed):
            BookFlowJWTAuthentication().get_user(pending_access)
        rejected = self.post(views.BookFlowTokenRefreshView.as_view(), '/account/token/refresh/', {'refresh': str(pending_refresh)})
        self.assertIn(rejected.status_code, (401, 403))
        replacement = RefreshToken(confirmed.data['refresh'])
        self.assertEqual(replacement['auth_version'], 1)
        self.assertEqual(str(BookFlowJWTAuthentication().get_user(replacement.access_token).id), str(user.id))

    def test_auth_version_migration_preserves_existing_rows_with_version_zero(self):
        spec = importlib.util.spec_from_file_location('auth_version_migration', STAGED / 'account' / 'migrations' / '0014_user_auth_version.py')
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        before = ProjectState()
        before.add_model(ModelState('account', 'User', fields=[
            ('id', models.CharField(primary_key=True, max_length=100)),
            ('email', models.EmailField()),
        ], options={'db_table': 'auth_compat_migration_probe'}))
        legacy = before.apps.get_model('account', 'User')
        with connection.schema_editor() as editor:
            editor.create_model(legacy)
        legacy.objects.create(id='existing-public-user', email='existing@example.test')
        after = before.clone()
        operation = migration.Migration.operations[0]
        operation.state_forwards('account', after)
        with connection.schema_editor() as editor:
            operation.database_forwards('account', editor, before, after)
        upgraded = after.apps.get_model('account', 'User')
        preserved = upgraded.objects.get(id='existing-public-user')
        self.assertEqual(preserved.email, 'existing@example.test')
        self.assertEqual(preserved.auth_version, 0)
        with connection.schema_editor() as editor:
            editor.delete_model(upgraded)


if __name__ == '__main__':
    unittest.main()
