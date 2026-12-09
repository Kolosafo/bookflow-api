import json
import logging
import asyncio
from contextlib import suppress
from django.conf import settings
from channels.generic.websocket import AsyncWebsocketConsumer
from channels.db import database_sync_to_async
from asgiref.sync import sync_to_async
from django.contrib.auth.models import AnonymousUser
from .models import BookAnalysisResponse
from .serializers import BookAnalysisResponseSerializer
from .gemini import generate_summary_keypoints
from .save_summary import save_book_analysis
from django.db import transaction
from .summary_access import can_summarize, grant_summary_access
from .summary_jobs import enqueue_summary, get_job, job_dto, SummaryJobError
from account.models import User

logger = logging.getLogger(__name__)


class BookSummaryConsumer(AsyncWebsocketConsumer):
    """
    WebSocket consumer for book summary generation.

    Client connects with JWT token in query string:
        ws://domain/summarize/?token=<jwt_token>

    Client sends:
    {
        "type": "summarize",
        "book_id": "...",
        "title": "...",
        "author": "...",
        "img": "..."
    }

    Server emits:
    - { "type": "summary_status", "status": "pending",  "message": "..." }
    - { "type": "summary_status", "status": "success",  "data": { ... } }
    - { "type": "summary_status", "status": "failed",   "message": "..." }
    """

    async def connect(self):
        # JWTAuthMiddleware already validated the token and set scope["user"]
        user = self.scope.get('user')
        if not user or isinstance(user, AnonymousUser) or not user.is_active or user.status != 'activated':
            await self.close(code=4001)
            return

        self.user = user
        await self.accept()
        await self.send(text_data=json.dumps({
            'type': 'connection_established',
            'status': 'success'
        }))

    async def disconnect(self, close_code):
        task = getattr(self, '_bridge_task', None)
        if task:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def receive(self, text_data):
        if not getattr(settings, 'SUMMARY_JOBS_ENABLED', False):
            return await self._receive_legacy(text_data)
        try:
            data = json.loads(text_data)
            if not isinstance(data, dict):
                raise ValueError()
        except (ValueError, TypeError):
            await self._send_error('Invalid summary request')
            return
        if data.get('type') == 'ping':
            await self.send(text_data=json.dumps({'type': 'pong', 'status': 'success'}))
            return
        if data.get('type') != 'summarize':
            await self._send_error('Invalid summary request')
            return
        try:
            # An explicit start from old clients also retries a prior failure;
            # repeat starts while queued/running never reset the durable job.
            payload = dict(data, retry=True)
            job_id = await self._enqueue(payload)
        except SummaryJobError as error:
            await self._send_error(error.code)
            return
        except Exception:
            await self._send_error('SummaryUnavailable')
            return
        previous = getattr(self, '_bridge_task', None)
        if previous:
            previous.cancel()
            with suppress(asyncio.CancelledError):
                await previous
        self._bridge_task = asyncio.create_task(self._follow_job(job_id))

    @database_sync_to_async
    def _enqueue(self, payload):
        return str(enqueue_summary(self.user, payload, legacy=True).pk)

    @database_sync_to_async
    def _job_state(self, job_id):
        current = User.objects.filter(pk=self.user.pk, is_active=True, status='activated', auth_version=self.user.auth_version).first()
        if current is None:
            raise SummaryJobError('AccountUnavailable', 'Please sign in again.', 403)
        return job_dto(get_job(current, job_id))

    async def _follow_job(self, job_id):
        try:
            while True:
                result = await self._job_state(job_id)
                if result['status'] == 'ready':
                    await self.send(text_data=json.dumps({'type': 'summary_status', 'status': 'success', 'data': result['summary'], 'job_id': job_id, 'book_id': result['book_id']}))
                    return
                if result['status'] == 'failed':
                    if result['error_code'] == 'UsageLimitReached':
                        await self._send_error('UsageLimitReached')
                    else:
                        await self.send(text_data=json.dumps({'type': 'summary_status', 'status': 'failed', 'message': result['message'], 'job_id': job_id}))
                    return
                # Independent of generation: keeps Heroku's socket alive and
                # leaves receive available for ping/disconnect events.
                await self.send(text_data=json.dumps({'type': 'summary_status', 'status': 'pending', 'message': 'Your summary is being prepared.', 'job_id': job_id, 'book_id': result['book_id']}))
                await asyncio.sleep(2)
        except SummaryJobError as error:
            await self._send_error(error.code)
        except asyncio.CancelledError:
            raise
        except Exception:
            # The durable request survives a bridge/network failure.
            with suppress(Exception):
                await self._send_error('SummaryUnavailable')

    async def _receive_legacy(self, text_data):
        try:
            data = json.loads(text_data)
        except json.JSONDecodeError:
            await self._send_error('Invalid JSON format')
            return

        if isinstance(data, dict) and data.get('type') == 'ping':
            await self.send(text_data=json.dumps({'type': 'pong', 'status': 'success'}))
            return

        if not isinstance(data, dict):
            await self._send_error('Invalid summary request')
            return
        book_id = data.get('book_id')
        book_title = data.get('title')
        book_author = data.get('author')
        book_img = data.get('img', '')
        required = [book_id, book_title, book_author]
        if any(not isinstance(value, str) or not value.strip() or len(value) > 255 for value in required):
            await self._send_error('Missing or invalid book_id, title, or author')
            return
        if not isinstance(book_img, str) or len(book_img) > 500:
            await self._send_error('Invalid book image')
            return

        if not await database_sync_to_async(can_summarize)(self.user, book_id):
            await self._send_error('UsageLimitReached')
            return

        saved = await self.get_existing_summary(book_id)
        if not saved:
            await self.send(text_data=json.dumps({
                'type': 'summary_status', 'status': 'pending',
                'message': 'Generating summary...',
            }))
            try:
                # External AI calls never run while holding a database lock.
                raw = await sync_to_async(generate_summary_keypoints)(book_title, book_author)
                parsed = json.loads(raw)
                page = parsed.get('one_page_summary') if isinstance(parsed, dict) else None
                if not isinstance(page, dict) or not isinstance(page.get('key_principles'), list) or not page.get('core_message'):
                    raise ValueError('Generated summary is incomplete')
                await self.persist_summary(parsed, book_title, book_author, book_id)
                saved = await self.get_existing_summary(book_id)
            except Exception:
                logger.exception('Summary generation or persistence failed')
                # Another concurrent request may have saved the same shared book.
                saved = await self.get_existing_summary(book_id)
            if not saved:
                await self.send(text_data=json.dumps({
                    'type': 'summary_status', 'status': 'failed',
                    'message': 'Summary generation failed. Please try again.',
                }))
                return

        try:
            permitted = await database_sync_to_async(grant_summary_access)(
                self.user, book_id, book_title, book_author, book_img,
            )
        except Exception:
            logger.exception('Summary library access could not be saved')
            await self.send(text_data=json.dumps({
                'type': 'summary_status', 'status': 'failed',
                'message': 'Your summary could not be saved. Please try again.',
            }))
            return
        if not permitted:
            await self._send_error('UsageLimitReached')
            return
        await self.send(text_data=json.dumps({
            'type': 'summary_status', 'status': 'success', 'data': saved,
        }))

    async def _send_error(self, message):
        await self.send(text_data=json.dumps({
            'type': 'error',
            'message': message,
            'status': 'error',
        }))

    @database_sync_to_async
    def get_existing_summary(self, book_id):
        try:
            book = BookAnalysisResponse.objects.get(book_id=book_id)
            return BookAnalysisResponseSerializer(book).data
        except BookAnalysisResponse.DoesNotExist:
            return None

    @database_sync_to_async
    def persist_summary(self, parsed, title, author, book_id):
        # The legacy saver swallows its exceptions. Verify the parent row exists
        # inside this transaction so partial child rows are rolled back on failure.
        with transaction.atomic():
            if BookAnalysisResponse.objects.filter(book_id=book_id).exists():
                return
            save_book_analysis(parsed, title, author, book_id)
            if not BookAnalysisResponse.objects.filter(book_id=book_id).exists():
                raise RuntimeError('The summary could not be saved')
