"""Real SQLite retention checks with synthetic records; no production access."""
from datetime import timedelta
import io
import json
from pathlib import Path
import sys
import subprocess
import os
import textwrap
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
from test_auth_integration import User
from account.models import SupportMessage, DeleteAccount
from django.core.management import call_command
from django.db.models.signals import post_delete
from django.utils import timezone


class SupportRetentionTests(unittest.TestCase):
    def setUp(self):
        SupportMessage.objects.all().delete()
        DeleteAccount.objects.all().delete()
        User.objects.all().delete()
        self.now = timezone.now()
        self.old = self.now - timedelta(days=91)
        self.recent = self.now - timedelta(days=1)
        self.user = User.objects.create_user(email="reader@example.test", username="reader", status="activated")

    def report(self, **fields):
        return SupportMessage.objects.create(email="private-synthetic@example.test", message="Synthetic private report", **fields)

    def task(self, **fields):
        return self.report(request_kind="account_deletion", account_reference="synthetic-account", **fields)

    def run_command(self, apply=False):
        output = io.StringIO()
        with patch('account.management.commands.purge_support_retention.timezone.now', return_value=self.now):
            call_command('purge_support_retention', *(['--apply'] if apply else []), stdout=output)
        return json.loads(output.getvalue()), output.getvalue()

    def test_default_is_read_only_and_reports_sanitized_counts(self):
        report = self.report(retention_started_at=self.old)
        pending = self.task(retention_started_at=self.old)
        result, output = self.run_command()
        self.assertTrue(result['dry_run']); self.assertFalse(result['applied'])
        self.assertEqual(result['support_reports_eligible'], 1)
        self.assertEqual(result['overdue_pending_tasks'], 1)
        self.assertEqual(SupportMessage.objects.count(), 2)
        for private in [str(report.pk), str(pending.pk), report.email, report.message, pending.account_reference]:
            self.assertNotIn(private, output)

    def test_apply_removes_only_support_at_or_past_the_ninety_day_cutoff(self):
        old = self.report(user=self.user, retention_started_at=self.old)
        boundary = self.report(retention_started_at=self.now-timedelta(days=90))
        recent = self.report(retention_started_at=self.recent)
        result, _ = self.run_command(apply=True)
        self.assertEqual(result['deleted']['support_reports'], 2)
        self.assertFalse(SupportMessage.objects.filter(pk__in=[old.pk, boundary.pk]).exists())
        self.assertTrue(SupportMessage.objects.filter(pk=recent.pk).exists())
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())

    def test_pending_and_inconsistent_tasks_are_preserved_and_overdue_reported(self):
        pending = self.task(retention_started_at=self.old)
        inconsistent = self.task(retention_started_at=self.old, isResolved=True, completed_at=None)
        not_complete = self.task(retention_started_at=self.old, isResolved=False, completed_at=self.old)
        result, _ = self.run_command(apply=True)
        self.assertEqual(result['pending_tasks_preserved'], 3)
        self.assertEqual(result['overdue_pending_tasks'], 3)
        self.assertEqual(result['deleted']['completed_tasks'], 0)
        self.assertEqual(SupportMessage.objects.filter(pk__in=[pending.pk,inconsistent.pk,not_complete.pk]).count(), 3)

    def test_completed_task_retention_uses_completion_not_original_request_time(self):
        expired = self.task(retention_started_at=self.recent, isResolved=True, completed_at=self.old)
        recent = self.task(retention_started_at=self.old, isResolved=True, completed_at=self.recent)
        result, _ = self.run_command(apply=True)
        self.assertEqual(result['deleted']['completed_tasks'], 1)
        self.assertFalse(SupportMessage.objects.filter(pk=expired.pk).exists())
        self.assertTrue(SupportMessage.objects.filter(pk=recent.pk).exists())

    def test_historical_feedback_uses_existing_recorded_date(self):
        old = DeleteAccount.objects.create(reason="Synthetic historical feedback")
        recent = DeleteAccount.objects.create(reason="Synthetic recent feedback")
        DeleteAccount.objects.filter(pk=old.pk).update(created_at=self.old)
        result, _ = self.run_command(apply=True)
        self.assertEqual(result['deleted']['historical_feedback'], 1)
        self.assertFalse(DeleteAccount.objects.filter(pk=old.pk).exists())
        self.assertTrue(DeleteAccount.objects.filter(pk=recent.pk).exists())

    def test_unknown_kinds_are_preserved_for_operator_review(self):
        unknown = self.report(request_kind="future_unknown_kind", retention_started_at=self.old)
        result, _ = self.run_command(apply=True)
        self.assertEqual(result['unknown_kind_records_preserved'], 1)
        self.assertTrue(SupportMessage.objects.filter(pk=unknown.pk).exists())

    def test_fresh_retention_start_protects_undated_migrated_reports(self):
        report = self.report(retention_started_at=self.now)
        result, _ = self.run_command(apply=True)
        self.assertEqual(result['deleted']['support_reports'], 0)
        self.assertTrue(SupportMessage.objects.filter(pk=report.pk).exists())

    def test_apply_rolls_back_all_deletions_on_storage_failure(self):
        report = self.report(retention_started_at=self.old)
        feedback = DeleteAccount.objects.create(reason="Synthetic historical feedback")
        DeleteAccount.objects.filter(pk=feedback.pk).update(created_at=self.old)
        observed = []
        def fail_after_delete(sender, instance, **kwargs):
            observed.append(SupportMessage.objects.filter(pk=instance.pk).exists())
            raise RuntimeError("Synthetic retention storage failure")
        post_delete.connect(fail_after_delete, sender=SupportMessage, weak=False)
        try:
            with self.assertRaises(RuntimeError):
                self.run_command(apply=True)
        finally:
            post_delete.disconnect(fail_after_delete, sender=SupportMessage)
        self.assertEqual(observed, [False])
        self.assertTrue(SupportMessage.objects.filter(pk=report.pk).exists())
        self.assertTrue(DeleteAccount.objects.filter(pk=feedback.pk).exists())


class RetentionCommandStartupTests(unittest.TestCase):
    def startup(self, argv, running=False):
        # Exercise actual django.setup/AppConfig.ready, not only command.handle.
        # A fake scheduler prevents job-store/SMTP/provider effects while making
        # any attempted BackgroundScheduler.start call observable.
        script = textwrap.dedent('''
            import json,sys,types
            from pathlib import Path
            from unittest.mock import Mock
            sys.path.insert(0,ROOT)
            sys.argv=ARGV
            scheduler=types.SimpleNamespace(running=RUNNING,start=Mock())
            module=types.ModuleType('books.scheduler');module.scheduler=scheduler
            sys.modules['books.scheduler']=module
            from django.conf import settings
            settings.configure(SECRET_KEY='synthetic-startup-only',USE_TZ=True,
                INSTALLED_APPS=['django.contrib.auth','django.contrib.contenttypes','account','books','notifications'],
                AUTH_USER_MODEL='account.User',
                DATABASES={'default':{'ENGINE':'django.db.backends.sqlite3','NAME':':memory:'}},
                CLOUDINARY_STORAGE={'CLOUD_NAME':'local','API_KEY':'local','API_SECRET':'local'})
            import django
            django.setup()
            from django.apps import apps
            assert type(apps.get_app_config('books')).__name__=='BooksConfig'
            print(json.dumps({'scheduler_start_calls':scheduler.start.call_count}))
        ''').replace('ROOT',repr(str(Path(__file__).resolve().parents[1]))).replace('ARGV',repr(argv)).replace('RUNNING',repr(running))
        result = subprocess.run([sys.executable,'-c',script],capture_output=True,text=True,
            env={**os.environ,'PYTHONDONTWRITEBYTECODE':'1'},timeout=15)
        self.assertEqual(result.returncode,0,result.stderr)
        return json.loads(result.stdout)['scheduler_start_calls']

    def test_real_retention_dry_run_startup_does_not_start_background_scheduler(self):
        self.assertEqual(self.startup(['manage.py','purge_support_retention']),0)

    def test_real_retention_apply_startup_does_not_start_background_scheduler(self):
        self.assertEqual(self.startup(['manage.py','purge_support_retention','--apply']),0)

    def test_existing_management_startup_exclusions_remain_unchanged(self):
        for command in ['migrate','collectstatic','scheduler','run_summary_worker']:
            with self.subTest(command=command):
                self.assertEqual(self.startup(['manage.py',command]),0)

    def test_web_and_worker_startup_still_start_nonrunning_scheduler(self):
        for argv in [['daphne','bookflow_api.asgi:application'],['manage.py','runworker']]:
            with self.subTest(argv=argv):self.assertEqual(self.startup(argv),1)

    def test_already_running_scheduler_is_not_started_twice(self):
        self.assertEqual(self.startup(['daphne','bookflow_api.asgi:application'],running=True),0)


if __name__ == '__main__':
    unittest.main(verbosity=2)
