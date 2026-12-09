"""Legacy socket compatibility with the durable queue; no DB or network calls."""
import ast
import asyncio
import json
from pathlib import Path
from contextlib import suppress
from types import SimpleNamespace
import unittest

class JobError(Exception):
    def __init__(self, code): self.code = code

class BridgeTests(unittest.IsolatedAsyncioTestCase):
    def make(self):
        path = Path(__file__).parents[1]/'books'/'summary_consumer.py'
        definitions = ast.Module(body=[node for node in ast.parse(path.read_text()).body if isinstance(node, ast.ClassDef)], type_ignores=[])
        waiting, release = asyncio.Event(), asyncio.Event()
        self.delays = []; self.enqueued = []; self.messages = []; self.state = 'queued'
        async def sleep(seconds): self.delays.append(seconds); waiting.set(); await release.wait()
        namespace = {'AsyncWebsocketConsumer': object, 'database_sync_to_async': lambda fn: fn,
            'settings': SimpleNamespace(SUMMARY_JOBS_ENABLED=True), 'json': json, 'suppress': suppress,
            'SummaryJobError': JobError, 'asyncio': SimpleNamespace(create_task=asyncio.create_task, CancelledError=asyncio.CancelledError, sleep=sleep)}
        exec(compile(definitions, str(path), 'exec'), namespace)
        consumer = namespace['BookSummaryConsumer']()
        async def enqueue(payload): self.enqueued.append(payload); return 'job-a'
        async def status(job_id): return {'status': self.state, 'summary': {'one_page_summary': {}}, 'book_id': 'book-a', 'message': 'Failed', 'error_code': 'GenerationFailed'}
        async def send(text_data): self.messages.append(json.loads(text_data))
        consumer._enqueue = enqueue; consumer._job_state = status; consumer.send = send
        return consumer, waiting, release

    async def test_generation_wait_does_not_block_heartbeat_ping_or_final_success(self):
        consumer, waiting, release = self.make()
        await consumer.receive(json.dumps({'type': 'summarize', 'book_id': 'book-a'}))
        await asyncio.wait_for(waiting.wait(), .5)
        self.assertEqual(self.messages[0]['status'], 'pending'); self.assertLess(self.delays[0], 55)
        await consumer.receive(json.dumps({'type': 'ping'}))
        self.assertEqual(self.messages[-1]['type'], 'pong'); self.assertEqual(len(self.enqueued), 1)
        self.state = 'ready'; release.set(); await consumer._bridge_task
        self.assertEqual(self.messages[-1]['status'], 'success'); self.assertEqual(self.messages[-1]['book_id'], 'book-a')

    async def test_disconnect_detaches_only_bridge_and_never_cancels_durable_request(self):
        consumer, waiting, _ = self.make()
        await consumer.receive(json.dumps({'type': 'summarize', 'book_id': 'book-a'})); await waiting.wait()
        await consumer.disconnect(1000)
        self.assertTrue(consumer._bridge_task.cancelled()); self.assertEqual(len(self.enqueued), 1)

    async def test_malformed_or_unknown_events_never_enqueue(self):
        consumer, _, _ = self.make()
        for raw in ['invalid json', '[]', json.dumps({'type': 'unknown', 'book_id': 'book-a'})]: await consumer.receive(raw)
        self.assertEqual(self.enqueued, []); self.assertTrue(all(message['type'] == 'error' for message in self.messages))

if __name__ == '__main__': unittest.main()
