"""Isolated SQLite integration check for the real account models and storage layer.

Run with the temporary test venv, never with production settings or a real database.
"""
from datetime import timedelta
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).parents[1]))
from django.conf import settings
settings.configure(
    SECRET_KEY="isolated-test-only-key",
    INSTALLED_APPS=["django.contrib.auth", "django.contrib.contenttypes", "account"],
    AUTH_USER_MODEL="account.User", USE_TZ=True,
    DATABASES={"default": {"ENGINE":"django.db.backends.sqlite3", "NAME":":memory:"}},
    DEFAULT_AUTO_FIELD="django.db.models.AutoField", MIGRATION_MODULES={"account": None},
)
import django
django.setup()
from django.core.management import call_command
from django.utils import timezone
from account.models import User, SubscribeInApp, UserSubscriptionUsage
from account.subscription_storage import apply_verified_subscription, expire_verified_subscription
from account.subscription_verification import VerifiedSubscription, VerificationError
call_command("migrate", run_syncdb=True, verbosity=0)


class SubscriptionIntegrationTests(unittest.TestCase):
    def setUp(self):
        User.objects.all().delete()
        self.user = User.objects.create_user("reader@example.com", "test-password", username="reader")
        self.other = User.objects.create_user("other@example.com", "test-password", username="other")
        self.now = timezone.now()
        self.verified = VerifiedSubscription("revenuecat", str(self.user.id), "premium", "premium.monthly", "apple-123",
            self.now - timedelta(hours=1), self.now + timedelta(days=30))

    def test_actual_orm_duplicate_restore_does_not_refill(self):
        apply_verified_subscription(self.user.id, self.verified)
        usage = UserSubscriptionUsage.objects.get(user=self.user)
        usage.summaries = 2
        usage.save()
        apply_verified_subscription(self.user.id, self.verified)
        self.assertEqual(SubscribeInApp.objects.count(), 1)
        self.assertEqual(UserSubscriptionUsage.objects.get(user=self.user).summaries, 2)
        self.user.refresh_from_db()
        self.assertEqual(self.user.date_subscription_ends, self.verified.expires_at.date())

    def test_actual_orm_cross_user_records_are_isolated(self):
        apply_verified_subscription(self.user.id, self.verified)
        other = VerifiedSubscription("revenuecat", str(self.other.id), "premium", "premium.monthly", "apple-123",
            self.verified.purchased_at, self.verified.expires_at)
        apply_verified_subscription(self.other.id, other)
        self.assertEqual(SubscribeInApp.objects.count(), 2)
        self.assertNotEqual(SubscribeInApp.objects.get(user=self.user).pk, SubscribeInApp.objects.get(user=self.other).pk)
        with self.assertRaises(VerificationError):
            apply_verified_subscription(self.other.id, self.verified)
        self.assertEqual(SubscribeInApp.objects.count(), 2)

    def test_transaction_rolls_back_if_quota_refill_fails(self):
        with patch("account.subscription_utils.update_all_usage_for_plan", side_effect=RuntimeError("database unavailable")):
            with self.assertRaises(RuntimeError):
                apply_verified_subscription(self.user.id, self.verified)
        self.user.refresh_from_db()
        self.assertEqual(self.user.subscription, "free")
        self.assertEqual(SubscribeInApp.objects.count(), 0)

    def test_exact_expiry_resets_to_free_once_in_actual_database(self):
        apply_verified_subscription(self.user.id, self.verified)
        with patch("account.subscription_storage.timezone.now", return_value=self.now + timedelta(days=31)):
            expire_verified_subscription(self.user)
            usage = UserSubscriptionUsage.objects.get(user=self.user)
            usage.summaries = 0
            usage.save()
            expire_verified_subscription(self.user)
        self.user.refresh_from_db()
        self.assertEqual(self.user.subscription, "free")
        self.assertEqual(UserSubscriptionUsage.objects.get(user=self.user).summaries, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
