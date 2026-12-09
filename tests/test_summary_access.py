"""Quota/consumer regressions without live AI, Channels, credentials or databases."""
import ast
import asyncio
from contextlib import nullcontext
import json
from pathlib import Path
import types
import unittest


class Query:
    def __init__(self, model, rows): self.model = model; self.rows = rows
    def filter(self, **values): return Query(self.model, [row for row in self.rows if all(getattr(row, key) == value for key, value in values.items())])
    def first(self): return self.rows[0] if self.rows else None
    def exists(self): return bool(self.rows)
    def select_for_update(self): return self
    def get(self, **values):
        row = self.filter(**values).first()
        if row is None: raise RuntimeError('Missing row')
        return row
    def create(self, **values):
        row = types.SimpleNamespace(**values)
        self.model.rows.append(row)
        return row


class Manager:
    def __init__(self): self.rows = []
    def __getattr__(self, key): return getattr(Query(self, self.rows), key)


def definitions(path, names=None):
    tree = ast.parse(path.read_text())
    return ast.Module(body=[node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and (names is None or node.name in names)], type_ignores=[])


class SummaryAccessTests(unittest.TestCase):
    def setUp(self):
        self.users = Manager(); self.usage = Manager(); self.books = Manager()
        self.user = types.SimpleNamespace(pk='user-a')
        self.users.rows.append(self.user)
        self.allowance = types.SimpleNamespace(user=self.user, summaries=1, save=lambda **kwargs: None)
        self.usage.rows.append(self.allowance)
        self.namespace = {'expire_verified_subscription': lambda user: None, 'transaction': types.SimpleNamespace(atomic=nullcontext), 'User': types.SimpleNamespace(objects=self.users), 'UserSubscriptionUsage': types.SimpleNamespace(objects=self.usage), 'UserExtractedBooks': types.SimpleNamespace(objects=self.books)}
        path = Path(__file__).resolve().parents[1] / 'books' / 'summary_access.py'
        exec(compile(definitions(path), str(path), 'exec'), self.namespace)

    def test_charge_once_after_summary_exists_and_allow_owned_book_with_zero_quota(self):
        grant = self.namespace['grant_summary_access']
        self.assertTrue(grant(self.user, 'book-a', 'A', 'Author', ''))
        self.assertEqual(self.allowance.summaries, 0)
        self.assertTrue(grant(self.user, 'book-a', 'A', 'Author', ''))
        self.assertEqual(self.allowance.summaries, 0); self.assertEqual(len(self.books.rows), 1)
        self.assertTrue(self.namespace['can_summarize'](self.user, 'book-a'))

    def test_quota_cannot_overdraw_on_another_book(self):
        grant = self.namespace['grant_summary_access']
        self.assertTrue(grant(self.user, 'book-a', 'A', 'Author', ''))
        self.assertFalse(grant(self.user, 'book-b', 'B', 'Author', ''))
        self.assertEqual(self.allowance.summaries, 0); self.assertEqual(len(self.books.rows), 1)

    def test_another_user_can_save_same_title_with_their_own_quota(self):
        other = types.SimpleNamespace(pk='user-b'); self.users.rows.append(other)
        other_usage = types.SimpleNamespace(user=other, summaries=2, save=lambda **kwargs: None); self.usage.rows.append(other_usage)
        grant = self.namespace['grant_summary_access']
        grant(self.user, 'book-a', 'A', 'Author', ''); grant(other, 'book-a', 'A', 'Author', '')
        self.assertEqual(len(self.books.rows), 2); self.assertEqual(other_usage.summaries, 1)


def asyncify(function):
    async def run(*args, **kwargs): return function(*args, **kwargs)
    return run


class ConsumerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.events = []; self.grants = []; self.allowed = True; self.generated = {'one_page_summary': {'core_message': 'A useful idea', 'key_principles': []}}
        self.generation_failure = False; self.grant_allowed = True
        class Base: pass
        def generate(*args):
            self.events.append('generate')
            if self.generation_failure: raise RuntimeError('Provider offline')
            return json.dumps(self.generated)
        def grant(*args): self.events.append('grant'); self.grants.append(args); return self.grant_allowed
        namespace = {'settings': types.SimpleNamespace(SUMMARY_JOBS_ENABLED=False), 'AsyncWebsocketConsumer': Base, 'database_sync_to_async': asyncify, 'sync_to_async': asyncify, 'json': json, 'logger': types.SimpleNamespace(exception=lambda *args: None), 'can_summarize': lambda *args: self.allowed, 'grant_summary_access': grant, 'generate_summary_keypoints': generate}
        path = Path(__file__).resolve().parents[1] / 'books' / 'summary_consumer.py'
        exec(compile(definitions(path), str(path), 'exec'), namespace)
        self.consumer = namespace['BookSummaryConsumer'](); self.consumer.user = 'user-a'; self.messages = []; self.saved = None
        async def send(text_data): self.messages.append(json.loads(text_data))
        async def get_summary(book_id): return self.saved
        async def persist(parsed, *args): self.events.append('persist'); self.saved = parsed
        self.consumer.send = send; self.consumer.get_existing_summary = get_summary; self.consumer.persist_summary = persist
        self.payload = json.dumps({'type': 'summarize', 'book_id': 'book-a', 'title': 'A', 'author': 'Author', 'img': ''})

    async def test_failed_generation_never_grants_or_charges(self):
        self.generation_failure = True
        await self.consumer.receive(self.payload)
        self.assertEqual(self.grants, []); self.assertEqual(self.messages[-1]['status'], 'failed')

    async def test_incomplete_generation_never_grants_or_charges(self):
        self.generated = {'one_page_summary': {}}
        await self.consumer.receive(self.payload)
        self.assertEqual(self.grants, []); self.assertEqual(self.messages[-1]['status'], 'failed')

    async def test_success_persists_before_grant_and_then_emits_success(self):
        await self.consumer.receive(self.payload)
        self.assertEqual(self.events, ['generate', 'persist', 'grant'])
        self.assertEqual(len(self.grants), 1); self.assertEqual(self.messages[-1]['status'], 'success')

    async def test_cached_summary_does_not_call_ai(self):
        self.saved = self.generated
        await self.consumer.receive(self.payload)
        self.assertEqual(self.events, ['grant']); self.assertEqual(self.messages[-1]['status'], 'success')

    async def test_allowance_consumed_elsewhere_cannot_be_overdrawn_at_completion(self):
        self.grant_allowed = False
        await self.consumer.receive(self.payload)
        self.assertEqual(self.messages[-1]['type'], 'error'); self.assertEqual(self.messages[-1]['message'], 'UsageLimitReached')
        self.assertNotIn('success', [message['status'] for message in self.messages])

    async def test_no_allowance_skips_ai_and_empty_requests_are_rejected(self):
        self.allowed = False
        await self.consumer.receive(self.payload)
        self.assertEqual(self.events, []); self.assertEqual(self.messages[-1]['message'], 'UsageLimitReached')
        await self.consumer.receive('[]')
        self.assertEqual(self.messages[-1]['message'], 'Invalid summary request')


if __name__ == '__main__': unittest.main()
