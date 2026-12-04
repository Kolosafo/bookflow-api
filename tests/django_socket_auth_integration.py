"""Real JWT/account checks for streaming auth, without Channels or external services."""
import ast
import asyncio
from datetime import timedelta
from pathlib import Path
import sys
import types
import unittest
from urllib.parse import parse_qs, quote
sys.path.insert(0, str(Path(__file__).parents[1]))
from django.conf import settings
settings.configure(
    SECRET_KEY="isolated-streaming-test-key-never-used-in-production",
    INSTALLED_APPS=["django.contrib.auth", "django.contrib.contenttypes", "account"],
    AUTH_USER_MODEL="account.User", USE_TZ=True,
    DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": "file:bookflow-streaming-tests?mode=memory&cache=shared", "OPTIONS": {"uri": True}}},
    DEFAULT_AUTO_FIELD="django.db.models.AutoField", MIGRATION_MODULES={"account": None},
)
import django
django.setup()
from django.core.management import call_command
from django.utils import timezone
from django.contrib.auth.models import AnonymousUser
from asgiref.sync import sync_to_async
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken
from rest_framework_simplejwt.exceptions import InvalidToken, TokenError
from account.models import User
call_command("migrate", run_syncdb=True, verbosity=0)


def definitions(relative):
    path = Path(__file__).resolve().parents[1] / relative
    tree = ast.parse(path.read_text())
    return compile(ast.Module(body=[node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))], type_ignores=[]), str(path), 'exec')


class FakeConsumer:
    def __init__(self): self.closed = None; self.accepted = False; self.sent = []
    async def close(self, code): self.closed = code
    async def accept(self): self.accepted = True
    async def send(self, text_data): self.sent.append(text_data)


class StreamingAuthIntegrationTests(unittest.TestCase):
    def setUp(self):
        User.objects.all().delete()
        self.user = User.objects.create_user("active@example.com", "test-password", username="active", status="activated")
        self.pending = User.objects.create_user("pending@example.com", "test-password", username="pending", status="not activated")
        self.suspended = User.objects.create_user("suspended@example.com", "test-password", username="suspended", status="suspended")
        self.inactive = User.objects.create_user("inactive@example.com", "test-password", username="inactive", status="activated", is_active=False)
        common = {'User': User, 'database_sync_to_async': sync_to_async, 'sync_to_async': sync_to_async, 'AnonymousUser': AnonymousUser, 'AccessToken': AccessToken, 'InvalidToken': InvalidToken, 'TokenError': TokenError, 'parse_qs': parse_qs, 'AsyncWebsocketConsumer': FakeConsumer, 'json': __import__('json'), 'logger': types.SimpleNamespace(info=lambda *args: None, warning=lambda *args: None, exception=lambda *args: None)}
        self.middleware_namespace = dict(common); exec(definitions('books/chat_ai/socket_auth.py'), self.middleware_namespace)
        self.chat_namespace = dict(common); exec(definitions('books/chat_ai/consumers.py'), self.chat_namespace)
        self.summary_namespace = dict(common); exec(definitions('books/summary_consumer.py'), self.summary_namespace)

    def token(self, user=None):
        user = user or self.user
        token = AccessToken.for_user(user)
        token["auth_version"] = user.auth_version
        return str(token)
    def scope(self, token): return {'query_string': f'token={quote(token, safe="")}'.encode()}
    async def middleware_user(self, token):
        async def inner(scope, receive, send): return scope['user']
        return await self.middleware_namespace['JWTAuthMiddleware'](inner)(self.scope(token), None, None)

    def test_middleware_accepts_access_token_for_activated_account(self):
        user = asyncio.run(self.middleware_user(self.token()))
        self.assertEqual(str(user.pk), str(self.user.pk))

    def test_middleware_rejects_refresh_expired_invalid_and_unactivated_accounts(self):
        expired = AccessToken.for_user(self.user); expired.set_exp(from_time=timezone.now()-timedelta(hours=2), lifetime=timedelta(minutes=1))
        tokens = [str(RefreshToken.for_user(self.user)), str(expired), 'invalid', self.token(self.pending), self.token(self.suspended), self.token(self.inactive)]
        for token in tokens:
            with self.subTest(kind=token[:8]):
                self.assertFalse(asyncio.run(self.middleware_user(token)).is_authenticated)

    def test_legacy_activated_zero_version_tokens_remain_valid(self):
        legacy = str(AccessToken.for_user(self.user))
        self.assertTrue(asyncio.run(self.middleware_user(legacy)).is_authenticated)
        consumer = self.chat_namespace['BookChatConsumer'](); consumer.scope = self.scope(legacy)
        asyncio.run(consumer.connect()); self.assertTrue(consumer.accepted)

    def test_activating_account_revokes_legacy_preverification_token(self):
        legacy = str(AccessToken.for_user(self.pending))
        self.pending.status = "activated"; self.pending.auth_version = 1
        self.pending.save(update_fields=["status", "auth_version"])
        self.assertFalse(asyncio.run(self.middleware_user(legacy)).is_authenticated)
        consumer = self.chat_namespace['BookChatConsumer'](); consumer.scope = self.scope(legacy)
        asyncio.run(consumer.connect()); self.assertFalse(consumer.accepted)
        renewed = self.token(self.pending)
        self.assertTrue(asyncio.run(self.middleware_user(renewed)).is_authenticated)
        valid = self.chat_namespace['BookChatConsumer'](); valid.scope = self.scope(renewed)
        asyncio.run(valid.connect()); self.assertTrue(valid.accepted)

    def test_chat_consumer_independently_rejects_refresh_token_and_bad_status(self):
        for token in [str(RefreshToken.for_user(self.user)), self.token(self.pending), self.token(self.suspended), self.token(self.inactive)]:
            consumer = self.chat_namespace['BookChatConsumer'](); consumer.scope = self.scope(token)
            asyncio.run(consumer.connect())
            self.assertFalse(consumer.accepted); self.assertIsNotNone(consumer.closed)
        valid = self.chat_namespace['BookChatConsumer'](); valid.scope = self.scope(self.token())
        asyncio.run(valid.connect()); self.assertTrue(valid.accepted)

    def test_summary_consumer_rechecks_activated_account_status(self):
        for user in [AnonymousUser(), self.pending, self.suspended, self.inactive]:
            consumer = self.summary_namespace['BookSummaryConsumer'](); consumer.scope = {'user': user}
            asyncio.run(consumer.connect())
            self.assertFalse(consumer.accepted); self.assertEqual(consumer.closed, 4001)
        valid = self.summary_namespace['BookSummaryConsumer'](); valid.scope = {'user': self.user}
        asyncio.run(valid.connect()); self.assertTrue(valid.accepted)


if __name__ == '__main__': unittest.main(verbosity=2)
