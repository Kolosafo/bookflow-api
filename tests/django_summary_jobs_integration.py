"""Real ORM/migration tests against an isolated database; providers are always mocked."""
import os
os.environ['BOOKFLOW_SUMMARY_PROVIDER_CHILD'] = '1'
import json
import sys
import uuid
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch, Mock
sys.path.insert(0, str(Path(__file__).parents[1]))
from django.conf import settings
settings.configure(
    SECRET_KEY='synthetic-test-key', INSTALLED_APPS=['django.contrib.auth', 'django.contrib.contenttypes', 'account', 'books', 'notifications'],
    AUTH_USER_MODEL='account.User', USE_TZ=True, DEFAULT_AUTO_FIELD='django.db.models.AutoField',
    DATABASES={'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}},
    CLOUDINARY_STORAGE={'CLOUD_NAME': 'isolated', 'API_KEY': 'isolated', 'API_SECRET': 'isolated'},
    SUMMARY_JOBS_ENABLED=True, SUMMARY_PUSH_ENABLED=True,
    REST_FRAMEWORK={'DEFAULT_AUTHENTICATION_CLASSES': [], 'UNAUTHENTICATED_USER': None},
)
import django
django.setup()
from django.core.management import call_command
from django.db import transaction
from django.utils import timezone
from django.test import override_settings
from rest_framework.test import APIRequestFactory, force_authenticate
from account.models import User, UserSubscriptionUsage
from books.models import SummaryJob, SummaryGeneration, SummaryNotificationDelivery, SummaryRequestKey, SummaryWorkerHeartbeat, UserExtractedBooks, BookAnalysisResponse, MainArgument
from books.summary_jobs import enqueue_summary, job_dto, get_job, patch_job, remove_summary_job, SummaryJobError
from books.summary_worker import heartbeat, claim_generation, complete_generation, fail_generation, reconcile_jobs, run_generation_once, validate_summary, bounded_provider, SummaryProviderTimeout
from books.summary_job_views import summary_jobs, summary_job_detail
from notifications.push_devices import register_device, revoke_device, devices
from notifications.models import PushDevice
from notifications.summary_delivery import send_once, claim_delivery, finish_delivery
call_command('migrate', verbosity=0)

def summary():
    return {
        'main_argument': {'problem_identified': 'Problem', 'solution_proposed': 'Solution', 'why_it_matters': 'Useful'},
        'framework': {'name': 'Steps', 'overview': 'A framework', 'components': []},
        'key_insights': [{'title': f'Idea {i}', 'description': 'Useful idea', 'theme': 'mindset', 'practical_application': 'Apply it'} for i in range(10)],
        'implementation_guide': {'overview': 'Try this', 'steps': [], 'common_pitfalls': [], 'quick_wins': []},
        'one_page_summary': {'headline': 'A useful book', 'core_message': 'A meaningful core message', 'key_principles': ['A', 'B', 'C'],
            'actionable_takeaways': ['Do A', 'Do B', 'Do C'], 'memorable_quote': '', 'who_should_read': 'Readers', 'bottom_line': 'Read it'},
    }

class SummaryQueueTests(unittest.TestCase):
    def setUp(self):
        User.objects.all().delete()
        SummaryGeneration.objects.all().delete()
        BookAnalysisResponse.objects.all().delete()
        SummaryWorkerHeartbeat.objects.all().delete()
        self.user = User.objects.create_user('reader@example.test', 'synthetic-password', username='reader')
        self.other = User.objects.create_user('other@example.test', 'synthetic-password', username='other')
        for user in [self.user, self.other]:
            user.status = 'activated'; user.save(update_fields=['status'])
            UserSubscriptionUsage.objects.create(user=user, summaries=1)
        heartbeat()
        self.data = {'book_id': 'catalogue-a', 'title': 'A Book', 'author': 'An Author', 'img': '', 'request_key': str(uuid.uuid4())}

    def enqueue(self, user=None, **changes):
        return enqueue_summary(user or self.user, dict(self.data, **changes))

    def allowance(self, user=None):
        return UserSubscriptionUsage.objects.get(user=user or self.user).summaries

    def finish(self, job):
        generation = claim_generation()
        self.assertIsNotNone(generation)
        self.assertTrue(complete_generation(generation.pk, generation.lease_token, summary()))
        reconcile_jobs(); job.refresh_from_db()
        return job

    def device(self, user=None, installation=None, token='ExpoPushToken[synthetic]'):
        return register_device(user or self.user, {'installation_id': str(installation or uuid.uuid4()), 'expo_push_token': token, 'platform': 'ios'})

    def notified_ready(self):
        device = self.device()
        job = self.enqueue(notify_when_ready=True, device_id=str(device.pk))
        self.finish(job)
        return job, device, SummaryNotificationDelivery.objects.get(job=job)

    def test_start_duplicate_new_and_legacy_share_job_and_success_charges_once(self):
        job = self.enqueue()
        duplicate = self.enqueue(request_key=str(uuid.uuid4()))
        legacy = enqueue_summary(self.user, self.data, legacy=True)
        self.assertEqual(job.pk, duplicate.pk); self.assertEqual(job.pk, legacy.pk)
        self.assertEqual(self.allowance(), 1); self.assertEqual(SummaryGeneration.objects.count(), 1)
        self.finish(job)
        self.assertEqual(job.status, 'ready'); self.assertEqual(self.allowance(), 0)
        self.assertEqual(self.enqueue().pk, job.pk); reconcile_jobs()
        self.assertEqual(self.allowance(), 0); self.assertEqual(UserExtractedBooks.objects.count(), 1)

    def test_second_book_cannot_consume_reserved_last_credit(self):
        self.enqueue()
        with self.assertRaises(SummaryJobError) as error:
            self.enqueue(book_id='catalogue-b', request_key=str(uuid.uuid4()))
        self.assertEqual(error.exception.code, 'UsageLimitReached'); self.assertEqual(self.allowance(), 1)

    def test_two_owners_share_generation_but_each_receive_own_access(self):
        one = self.enqueue(); two = self.enqueue(self.other)
        self.assertNotEqual(one.pk, two.pk); self.assertEqual(one.generation_id, two.generation_id)
        self.finish(one); two.refresh_from_db()
        self.assertEqual(two.status, 'ready'); self.assertEqual(self.allowance(self.other), 0)
        self.assertEqual(UserExtractedBooks.objects.count(), 2)

    def test_request_key_cannot_be_reused_for_another_book(self):
        self.enqueue()
        with self.assertRaises(SummaryJobError) as error: self.enqueue(book_id='different')
        self.assertEqual(error.exception.status, 409); self.assertEqual(SummaryJob.objects.count(), 1)

    def test_disabled_queue_and_stale_worker_reject_before_any_job_or_charge(self):
        with override_settings(SUMMARY_JOBS_ENABLED=False), self.assertRaises(SummaryJobError) as error: self.enqueue()
        self.assertEqual(error.exception.code, 'SummaryJobsUnavailable')
        SummaryWorkerHeartbeat.objects.update(last_seen_at=timezone.now()-timedelta(seconds=301))
        with self.assertRaises(SummaryJobError) as error: self.enqueue()
        self.assertEqual(error.exception.code, 'SummaryWorkerUnavailable')
        self.assertEqual(SummaryJob.objects.count(), 0); self.assertEqual(self.allowance(), 1)

    def test_worker_crash_lease_recovery_fences_late_old_completion(self):
        job = self.enqueue(); first = claim_generation()
        self.assertIsNone(claim_generation())
        SummaryGeneration.objects.filter(pk=first.pk).update(lease_expires_at=timezone.now()-timedelta(seconds=1))
        second = claim_generation()
        self.assertNotEqual(first.lease_token, second.lease_token)
        self.assertFalse(complete_generation(first.pk, first.lease_token, summary()))
        self.assertTrue(complete_generation(second.pk, second.lease_token, summary()))
        reconcile_jobs(); self.assertEqual(self.allowance(), 0)

    def test_terminal_failure_and_explicit_retry_have_no_early_charge(self):
        job = self.enqueue(); generation = claim_generation()
        fail_generation(generation.pk, generation.lease_token, 'InvalidSummary'); reconcile_jobs(); job.refresh_from_db()
        self.assertEqual(job.status, 'failed'); self.assertEqual(self.allowance(), 1)
        self.assertEqual(self.enqueue().status, 'failed')
        retried = self.enqueue(retry=True)
        self.assertEqual(retried.pk, job.pk); self.assertEqual(retried.status, 'queued')
        self.finish(retried); self.assertEqual(self.allowance(), 0)

    def test_provider_timeout_and_invalid_schema_never_grant(self):
        for output in ['not json', json.dumps({'one_page_summary': {}})]:
            job = self.enqueue(retry=True)
            run_generation_once(generate=lambda *_: output); reconcile_jobs(); job.refresh_from_db()
            self.assertEqual(job.status, 'failed'); self.assertEqual(self.allowance(), 1)
        self.enqueue(retry=True)
        run_generation_once(generate=Mock(side_effect=SummaryProviderTimeout()))
        self.assertEqual(SummaryGeneration.objects.get().error_code, 'GenerationTimeout')
        self.assertEqual(UserExtractedBooks.objects.count(), 0)

    def test_provider_subprocess_has_total_timeout_and_no_stderr_leak(self):
        import subprocess
        with patch('books.summary_worker.subprocess.run', side_effect=subprocess.TimeoutExpired('synthetic', 210)) as run:
            with self.assertRaises(SummaryProviderTimeout): bounded_provider('A', 'Author')
        self.assertEqual(run.call_args.kwargs['timeout'], 210)
        self.assertEqual(run.call_args.kwargs['stderr'], subprocess.DEVNULL)
        with patch('books.summary_worker.subprocess.run', return_value=Mock(returncode=1, stdout='private-provider-error')):
            with self.assertRaisesRegex(RuntimeError, '^Summary provider failed$'): bounded_provider('A', 'Author')

    def test_persistence_failure_rolls_back_all_rows_and_no_charge(self):
        job = self.enqueue(); generation = claim_generation(); before = MainArgument.objects.count()
        def broken(*args, **kwargs):
            MainArgument.objects.create(problem_identified='partial')
            raise RuntimeError('synthetic failure')
        with patch('books.summary_worker.save_book_analysis', side_effect=broken), self.assertRaises(RuntimeError):
            complete_generation(generation.pk, generation.lease_token, summary())
        self.assertEqual(MainArgument.objects.count(), before)
        self.assertEqual(BookAnalysisResponse.objects.count(), 0); self.assertEqual(self.allowance(), 1)

    def test_grant_and_notification_outbox_roll_back_together(self):
        device = self.device(); job = self.enqueue(notify_when_ready=True, device_id=str(device.pk))
        generation = claim_generation(); complete_generation(generation.pk, generation.lease_token, summary())
        with patch('books.summary_jobs.queue_completion', side_effect=RuntimeError('outbox unavailable')), self.assertRaises(RuntimeError): reconcile_jobs()
        self.assertEqual(self.allowance(), 1); self.assertEqual(UserExtractedBooks.objects.count(), 0)
        reconcile_jobs(); self.assertEqual(self.allowance(), 0); self.assertEqual(SummaryNotificationDelivery.objects.count(), 1)

    def test_deleted_user_cascades_jobs_devices_and_outbox_without_credit_grant(self):
        job = self.enqueue(); generation = claim_generation(); self.device(); self.user.delete()
        complete_generation(generation.pk, generation.lease_token, summary()); reconcile_jobs()
        self.assertEqual(SummaryJob.objects.count(), 0); self.assertEqual(PushDevice.objects.count(), 0)
        self.assertEqual(SummaryRequestKey.objects.count(), 0); self.assertEqual(UserExtractedBooks.objects.count(), 0)

    def test_remove_library_entry_prevents_inflight_work_readding_it(self):
        job = self.enqueue(); generation = claim_generation()
        with transaction.atomic(): remove_summary_job(self.user, self.data['book_id'])
        complete_generation(generation.pk, generation.lease_token, summary()); reconcile_jobs()
        self.assertEqual(UserExtractedBooks.objects.count(), 0); self.assertEqual(self.allowance(), 1)
        job.refresh_from_db(); self.assertEqual(job.error_code, 'SummaryRemoved')

    def test_owner_only_endpoints_and_opaque_device_response(self):
        job = self.enqueue(); factory = APIRequestFactory()
        request = factory.get('/'); force_authenticate(request, user=self.other)
        result = summary_job_detail(request, job_id=job.pk)
        self.assertEqual(result.status_code, 404)
        request = factory.get('/'); result = summary_jobs(request); self.assertEqual(result.status_code, 403)
        request = factory.post('/', {'installation_id': str(uuid.uuid4()), 'expo_push_token': 'ExpoPushToken[synthetic]', 'platform': 'ios'}, format='json')
        force_authenticate(request, user=self.user); result = devices(request)
        self.assertEqual(set(result.data['data']), {'id', 'installation_id', 'platform'})
        self.assertNotIn('synthetic', json.dumps(result.data))

    def test_notify_decline_and_disabled_push_never_block_summary(self):
        job = self.enqueue()
        with override_settings(SUMMARY_PUSH_ENABLED=False), self.assertRaises(SummaryJobError) as error:
            patch_job(self.user, job.pk, {'notify_when_ready': True, 'device_id': str(uuid.uuid4())})
        self.assertEqual(error.exception.code, 'PushNotConfigured')
        self.finish(job); self.assertEqual(job.status, 'ready'); self.assertEqual(SummaryNotificationDelivery.objects.count(), 0)

    def test_list_is_lightweight_and_owned_detail_still_contains_full_summary(self):
        job = self.enqueue(); self.finish(job)
        factory = APIRequestFactory(); request = factory.get('/'); force_authenticate(request, user=self.user)
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as queries: result = summary_jobs(request)
        self.assertEqual(result.status_code, 200); self.assertLessEqual(len(queries), 3)
        self.assertEqual(result.data['data'][0]['status'], 'ready'); self.assertIsNone(result.data['data'][0]['summary'])
        request = factory.get('/'); force_authenticate(request, user=self.user)
        detail = summary_job_detail(request, job_id=job.pk)
        self.assertEqual(detail.data['data']['summary']['book_title'], self.data['title'])

    def test_deleting_ready_owner_also_cascades_delivery_and_device(self):
        self.notified_ready(); self.user.delete()
        self.assertEqual(SummaryNotificationDelivery.objects.count(), 0)
        self.assertEqual(PushDevice.objects.count(), 0); self.assertEqual(SummaryJob.objects.count(), 0)

    def test_rebind_and_old_owner_revoke_cannot_notify_or_disable_new_owner(self):
        job, device, delivery = self.notified_ready()
        rebound = self.device(self.other, installation=device.installation_id)
        revoke_device(self.user, installation_id=str(device.installation_id)); rebound.refresh_from_db()
        self.assertTrue(rebound.active); self.assertEqual(str(rebound.user_id), str(self.other.pk))
        self.assertIsNone(claim_delivery()); delivery.refresh_from_db(); self.assertEqual(delivery.status, 'cancelled')

    def test_token_restore_retires_old_device_without_cascading_foreign_jobs(self):
        job, device, delivery = self.notified_ready(); old_revision = device.revision
        restored = self.device(self.other, token=device.expo_push_token)
        device.refresh_from_db(); job.refresh_from_db(); delivery.refresh_from_db()
        self.assertNotEqual(device.pk, restored.pk)
        self.assertFalse(device.active); self.assertTrue(restored.active)
        self.assertEqual(str(device.user_id), str(self.user.pk)); self.assertEqual(str(restored.user_id), str(self.other.pk))
        self.assertTrue(device.expo_push_token.startswith('retired:'))
        self.assertEqual(device.revision, old_revision + 1)
        self.assertEqual(job.device_id, device.pk); self.assertEqual(delivery.device_id, device.pk)
        self.assertIsNone(claim_delivery())
        delivery.refresh_from_db(); self.assertEqual(delivery.status, 'cancelled')
        # Cascading deletion still affects only the retired owner's own data.
        self.user.delete(); restored.refresh_from_db(); self.assertTrue(restored.active)

    def test_owner_rebind_uses_new_device_and_preserves_both_owners_deletion_graphs(self):
        for delete_new_owner in (True, False):
            with self.subTest(delete_new_owner=delete_new_owner):
                self.setUp()
                old_job, old_device, old_delivery = self.notified_ready()
                original_installation = old_device.installation_id
                new_device = self.device(self.other, installation=original_installation)
                old_device.refresh_from_db(); old_job.refresh_from_db(); old_delivery.refresh_from_db()
                self.assertNotEqual(old_device.pk, new_device.pk)
                self.assertFalse(old_device.active); self.assertTrue(new_device.active)
                self.assertNotEqual(old_device.installation_id, original_installation)
                self.assertEqual(new_device.installation_id, original_installation)
                self.assertEqual(str(old_device.user_id), str(self.user.pk))
                self.assertEqual(old_job.device_id, old_device.pk); self.assertEqual(old_delivery.device_id, old_device.pk)
                # The second owner's cached summary has its own access/outbox.
                new_job = self.enqueue(self.other, notify_when_ready=True, device_id=str(new_device.pk))
                new_delivery = SummaryNotificationDelivery.objects.get(job=new_job)
                if delete_new_owner:
                    self.other.delete()
                    self.assertTrue(SummaryJob.objects.filter(pk=old_job.pk).exists())
                    self.assertTrue(SummaryNotificationDelivery.objects.filter(pk=old_delivery.pk).exists())
                    self.assertTrue(PushDevice.objects.filter(pk=old_device.pk).exists())
                    self.assertFalse(SummaryJob.objects.filter(pk=new_job.pk).exists())
                    self.assertFalse(SummaryNotificationDelivery.objects.filter(pk=new_delivery.pk).exists())
                else:
                    self.user.delete()
                    self.assertTrue(SummaryJob.objects.filter(pk=new_job.pk).exists())
                    self.assertTrue(SummaryNotificationDelivery.objects.filter(pk=new_delivery.pk).exists())
                    new_device.refresh_from_db(); self.assertTrue(new_device.active)
                    self.assertFalse(SummaryNotificationDelivery.objects.filter(pk=old_delivery.pk).exists())

    def test_registration_locks_matching_devices_in_one_ordered_query(self):
        first = self.device(token='ExpoPushToken[first]')
        second = self.device(self.other, token='ExpoPushToken[second]')
        manager = PushDevice.objects; original = manager.select_for_update; captured = []
        def capture_lock(*args, **kwargs):
            query = original(*args, **kwargs)
            # Capture SQL evaluation only after filters and ordering are applied.
            captured.append(query)
            return query
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with patch.object(manager, 'select_for_update', side_effect=capture_lock), CaptureQueriesContext(connection) as statements:
            self.device(installation=first.installation_id, token=second.expo_push_token)
        selects = [row['sql'] for row in statements if row['sql'].startswith('SELECT') and 'notifications_pushdevice' in row['sql']]
        self.assertEqual(len(captured), 1); self.assertEqual(len(selects), 1)
        self.assertIn(' OR ', selects[0]); self.assertIn('ORDER BY "notifications_pushdevice"."id" ASC', selects[0])
        second.refresh_from_db(); self.assertFalse(second.active)

    def test_explicit_notify_rearms_cancelled_unsent_but_never_ticketed_delivery(self):
        job, device, delivery = self.notified_ready()
        patch_job(self.user, job.pk, {'notify_when_ready': False})
        delivery.refresh_from_db(); self.assertEqual(delivery.status, 'cancelled')
        patch_job(self.user, job.pk, {'notify_when_ready': True, 'device_id': str(device.pk)})
        delivery.refresh_from_db(); self.assertEqual(delivery.status, 'pending')
        self.assertEqual(delivery.attempts, 0); self.assertEqual(SummaryNotificationDelivery.objects.count(), 1)
        post = Mock(return_value=Mock(status_code=200, json=lambda: {'data': {'status': 'ok', 'id': 'ticket-opt-in'}}))
        self.assertTrue(send_once(post)); delivery.refresh_from_db()
        patch_job(self.user, job.pk, {'notify_when_ready': False})
        patch_job(self.user, job.pk, {'notify_when_ready': True, 'device_id': str(device.pk)})
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, 'receipt'); self.assertEqual(delivery.ticket_id, 'ticket-opt-in')
        self.assertFalse(send_once(post)); self.assertEqual(post.call_count, 1)
        self.assertEqual(self.allowance(), 0)

    def test_explicit_notify_rearms_unsent_rotated_device_but_not_other_owner(self):
        job, device, delivery = self.notified_ready()
        rotated = self.device(installation=device.installation_id, token='ExpoPushToken[rotation-opt-in]')
        self.assertIsNone(claim_delivery())
        delivery.refresh_from_db(); self.assertEqual(delivery.status, 'cancelled')
        patch_job(self.user, job.pk, {'notify_when_ready': True, 'device_id': str(rotated.pk)})
        delivery.refresh_from_db(); self.assertEqual(delivery.status, 'pending')
        self.assertEqual(delivery.device_revision, rotated.revision)
        self.device(self.other, installation=device.installation_id, token='ExpoPushToken[rotation-opt-in]')
        self.assertIsNone(claim_delivery())
        with self.assertRaises(SummaryJobError):
            patch_job(self.user, job.pk, {'notify_when_ready': True, 'device_id': str(rotated.pk)})
        delivery.refresh_from_db(); self.assertEqual(delivery.status, 'cancelled')
        self.assertEqual(self.allowance(), 0)

    def test_explicit_notify_does_not_replay_inflight_or_attempted_unsuccessful_send(self):
        job, device, delivery = self.notified_ready()
        claimed = claim_delivery(); self.assertIsNotNone(claimed)
        patch_job(self.user, job.pk, {'notify_when_ready': True, 'device_id': str(device.pk)})
        delivery.refresh_from_db(); self.assertEqual(delivery.status, 'sending')
        self.assertEqual(delivery.lease_token, claimed.lease_token)
        # Turning off during an ambiguous send cannot make a subsequent opt-in
        # repeat that transport attempt. Its OS notification may already exist.
        patch_job(self.user, job.pk, {'notify_when_ready': False})
        patch_job(self.user, job.pk, {'notify_when_ready': True, 'device_id': str(device.pk)})
        delivery.refresh_from_db(); self.assertEqual(delivery.status, 'cancelled')
        self.assertEqual(delivery.attempts, 1); self.assertIsNone(claim_delivery())
        self.assertEqual(self.allowance(), 0)

    def test_success_ticket_and_receipt_use_generic_text_and_do_not_recharge(self):
        job, device, delivery = self.notified_ready()
        post = Mock(return_value=Mock(status_code=200, json=lambda: {'data': {'status': 'ok', 'id': 'ticket-a'}}))
        self.assertTrue(send_once(post)); delivery.refresh_from_db(); self.assertEqual(delivery.status, 'receipt')
        payload = post.call_args.kwargs['json']
        self.assertEqual(payload['data'], {'type': 'summary_ready', 'job_id': str(job.pk), 'book_id': self.data['book_id']})
        self.assertNotIn(job.title, payload['body']); self.assertNotIn(self.user.email, json.dumps(payload))
        delivery.available_at = timezone.now(); delivery.save()
        post.return_value = Mock(status_code=200, json=lambda: {'data': {'ticket-a': {'status': 'ok'}}})
        self.assertTrue(send_once(post)); delivery.refresh_from_db(); self.assertEqual(delivery.status, 'delivered')
        self.assertFalse(send_once(post)); self.assertEqual(self.allowance(), 0)

    def test_push_transient_retry_and_dead_token_do_not_change_summary_or_credit(self):
        job, device, delivery = self.notified_ready()
        send_once(Mock(return_value=Mock(status_code=503))); delivery.refresh_from_db()
        self.assertEqual(delivery.status, 'pending'); self.assertEqual(self.allowance(), 0)
        delivery.available_at = timezone.now(); delivery.save()
        send_once(Mock(return_value=Mock(status_code=200, json=lambda: {'data': {'status': 'error', 'details': {'error': 'DeviceNotRegistered'}}})))
        device.refresh_from_db(); job.refresh_from_db()
        self.assertFalse(device.active); self.assertEqual(job.status, 'ready'); self.assertEqual(self.allowance(), 0)

    def test_delivery_postgresql_query_locks_only_outbox_without_database_connection(self):
        from django.db.backends.postgresql.base import DatabaseWrapper
        job, device, delivery = self.notified_ready(); claimed = claim_delivery()
        manager = SummaryNotificationDelivery.objects
        original = manager.select_for_update
        queries = []
        def capture_lock(*args, **kwargs):
            query = original(*args, **kwargs); queries.append(query)
            return query
        with patch.object(manager, 'select_for_update', side_effect=capture_lock):
            self.assertTrue(finish_delivery(claimed.pk, claimed.lease_token, 'failed', 'PushRejected'))
        self.assertEqual(len(queries), 1)
        self.assertEqual(queries[0].query.select_for_update_of, ('self',))
        # Compile the real locking queryset with PostgreSQL SQL rules. The
        # synthetic connection may never connect to any server in this test.
        pg = DatabaseWrapper({'ENGINE': 'django.db.backends.postgresql', 'NAME': 'never-connect', 'OPTIONS': {}}, alias='offline-pg-audit')
        query = queries[0].select_related('job__user', 'job__generation', 'device').filter(pk=delivery.pk)
        with patch.object(pg, 'get_autocommit', return_value=False), patch.object(pg, 'ensure_connection', side_effect=AssertionError('No database connection allowed')):
            sql, params = query.query.get_compiler(connection=pg).as_sql()
        self.assertTrue(sql.endswith('FOR UPDATE OF "books_summarynotificationdelivery"'), sql)

    def test_invalid_device_deactivation_waits_for_commit_and_fences_later_rotation(self):
        for rotate_before_commit in (False, True):
            with self.subTest(rotate_before_commit=rotate_before_commit):
                self.setUp()
                job, device, delivery = self.notified_ready(); claimed = claim_delivery()
                with transaction.atomic():
                    self.assertTrue(finish_delivery(claimed.pk, claimed.lease_token, 'failed', 'DeviceNotRegistered'))
                    device.refresh_from_db(); self.assertTrue(device.active)
                    if rotate_before_commit:
                        self.device(installation=device.installation_id, token='ExpoPushToken[rotated-after-finish]')
                device.refresh_from_db()
                self.assertEqual(device.active, rotate_before_commit)
                delivery.refresh_from_db(); self.assertEqual(delivery.status, 'failed')
                self.assertEqual(self.allowance(), 0)

    def test_stale_delivery_lease_cannot_disable_rotated_device(self):
        job, device, delivery = self.notified_ready(); claimed = claim_delivery()
        rotated = self.device(installation=device.installation_id, token='ExpoPushToken[rotated]')
        finish_delivery(claimed.pk, claimed.lease_token, 'failed', 'DeviceNotRegistered')
        rotated.refresh_from_db(); self.assertTrue(rotated.active)

if __name__ == '__main__': unittest.main()
