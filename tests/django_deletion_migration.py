"""Migrate the actual v30 account schema to nullable report ownership in SQLite.

No production settings, network, email or live database is used.
"""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from django.conf import settings
settings.configure(
    SECRET_KEY="isolated-deletion-migration-only", USE_TZ=True,
    INSTALLED_APPS=["django.contrib.auth", "django.contrib.contenttypes", "account"],
    AUTH_USER_MODEL="account.User", DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
)
import django
django.setup()
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone


class DeletionMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        old = [("account", "0014_user_auth_version")]
        cls.retention_start_before = timezone.now()
        executor = MigrationExecutor(connection)
        executor.migrate(old)
        old_apps = executor.loader.project_state(old).apps
        user = old_apps.get_model("account", "User").objects.create(
            id="synthetic-existing-reader", username="synthetic-reader", email="reader@example.test", status="activated")
        old_apps.get_model("account", "SupportMessage").objects.create(
            id="synthetic-existing-report", email="reader@example.test", message="Synthetic pre-migration report")
        old_apps.get_model("account", "DeleteAccount").objects.create(
            id="synthetic-existing-feedback", reason="Synthetic historical feedback", additionalFeedback="Old synthetic row")
        target = [("account", "0015_supportmessage_user")]
        executor = MigrationExecutor(connection)
        cls.plan = executor.migration_plan(target)
        executor.migrate(target)
        cls.retention_start_after = timezone.now()
        cls.state = executor.loader.project_state(target).apps

    def test_upgrade_is_one_additive_migration_after_actual_v30(self):
        self.assertEqual([(migration.app_label, migration.name, backwards)
            for migration, backwards in self.plan], [("account", "0015_supportmessage_user", False)])
        executor = MigrationExecutor(connection)
        self.assertEqual(executor.loader.detect_conflicts(), {})
        self.assertEqual(executor.migration_plan(executor.loader.graph.leaf_nodes()), [])

    def test_existing_reports_and_feedback_are_preserved_without_unverified_backfill(self):
        report = self.state.get_model("account", "SupportMessage").objects.get(pk="synthetic-existing-report")
        self.assertIsNone(report.user_id)
        self.assertEqual(report.email, "reader@example.test")
        self.assertEqual(report.message, "Synthetic pre-migration report")
        self.assertEqual(report.request_kind, "support")
        self.assertIsNone(report.account_reference)
        self.assertIsNone(report.completed_at)
        self.assertGreaterEqual(report.retention_started_at, self.retention_start_before)
        self.assertLessEqual(report.retention_started_at, self.retention_start_after)
        self.assertEqual(self.state.get_model("account", "DeleteAccount").objects.get(
            pk="synthetic-existing-feedback").additionalFeedback, "Old synthetic row")

    def test_new_nullable_owner_cascades_only_linked_rows(self):
        User = self.state.get_model("account", "User")
        Report = self.state.get_model("account", "SupportMessage")
        user = User.objects.create(id="synthetic-new-reader", username="new-reader", email="new@example.test")
        owned = Report.objects.create(id="synthetic-owned-report", user=user, email="reply@example.test", message="Owned")
        unowned = Report.objects.create(id="synthetic-unowned-report", email="new@example.test", message="Unowned")
        user.delete()
        self.assertFalse(Report.objects.filter(pk=owned.pk).exists())
        self.assertTrue(Report.objects.filter(pk=unowned.pk).exists())
        self.assertTrue(Report.objects.filter(pk="synthetic-existing-report").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
