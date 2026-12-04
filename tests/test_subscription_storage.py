"""Execute storage policy against lightweight ORM fakes; no live DB/provider calls."""
from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

BASE = Path(__file__).parents[1] / "account"
NOW = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.user = SimpleNamespace(id="reader-1", subscription="free", date_subscribed=None,
                                    date_subscription_ends=None, free_trail=True)
        self.user.save = lambda **_: None
        self.refills = []
        self.records = []
        users = SimpleNamespace(select_for_update=lambda: users, get=lambda **_: self.user)
        suite = self

        class Query:
            def __init__(self, rows):
                self.rows = rows
            def order_by(self, *_):
                return self
            def first(self):
                return self.rows[-1] if self.rows else None

        class Records:
            def filter(self, **criteria):
                return Query([row for row in suite.records if all(getattr(row, key) == value for key, value in criteria.items())])
            def get_or_create(self, *, user, transactionRef, defaults):
                for row in suite.records:
                    if row.user == user and row.transactionRef == transactionRef:
                        return row, False
                row = SimpleNamespace(user=user, transactionRef=transactionRef, **defaults)
                row.save = lambda **_: None
                suite.records.append(row)
                return row, True

        self.patcher = patch.dict(sys.modules, {
            "django": ModuleType("django"),
            "django.db": SimpleNamespace(transaction=SimpleNamespace(atomic=lambda function: function)),
            "django.utils": SimpleNamespace(timezone=SimpleNamespace(now=lambda: NOW)),
            "account": SimpleNamespace(__path__=[str(BASE)]),
            "account.models": SimpleNamespace(User=SimpleNamespace(objects=users), SubscribeInApp=SimpleNamespace(objects=Records())),
            "account.utils": SimpleNamespace(generate_id=lambda: "record-id"),
            "account.subscription_utils": SimpleNamespace(update_all_usage_for_plan=lambda user, plan: self.refills.append((user.id, plan))),
        })
        self.patcher.start()
        spec = importlib.util.spec_from_file_location("account.subscription_verification", BASE / "subscription_verification.py")
        self.verification = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = self.verification
        spec.loader.exec_module(self.verification)
        spec = importlib.util.spec_from_file_location("account.subscription_storage", BASE / "subscription_storage.py")
        self.storage = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = self.storage
        spec.loader.exec_module(self.storage)

    def tearDown(self):
        self.patcher.stop()

    def verified(self, customer="reader-1", transaction="apple-123", purchased=None, expires=None):
        return self.verification.VerifiedSubscription("revenuecat", customer, "premium", "premium.monthly", transaction,
            purchased or NOW - timedelta(hours=1), expires or NOW + timedelta(days=30))

    def test_duplicate_restore_or_sync_never_refills_counters(self):
        period = self.verified()
        self.storage.apply_verified_subscription(self.user.id, period)
        self.storage.apply_verified_subscription(self.user.id, period)
        self.assertEqual(self.refills, [("reader-1", "premium")])
        self.assertEqual(len(self.records), 1)
        self.assertEqual(self.user.date_subscription_ends, period.expires_at.date())
        self.assertFalse(self.user.free_trail)

    def test_next_billing_period_refills_once(self):
        self.storage.apply_verified_subscription(self.user.id, self.verified())
        renewed = self.verified(transaction="apple-124", purchased=NOW, expires=NOW + timedelta(days=31))
        self.storage.apply_verified_subscription(self.user.id, renewed)
        self.storage.apply_verified_subscription(self.user.id, renewed)
        self.assertEqual(len(self.refills), 2)
        self.assertEqual(len(self.records), 2)

    def test_different_customer_cannot_modify_account_or_payment_records(self):
        with self.assertRaises(self.verification.VerificationError):
            self.storage.apply_verified_subscription(self.user.id, self.verified(customer="other-reader"))
        self.assertEqual(self.records, [])
        self.assertEqual(self.refills, [])

    def test_expired_access_falls_back_to_free_only_once(self):
        self.storage.apply_verified_subscription(self.user.id, self.verified())
        with patch.object(self.storage.timezone, "now", return_value=NOW + timedelta(days=31)):
            self.storage.expire_verified_subscription(self.user)
            self.storage.expire_verified_subscription(self.user)
        self.assertEqual(self.user.subscription, "free")
        self.assertEqual(self.refills, [("reader-1", "premium"), ("reader-1", "free")])

    def test_replaying_an_older_verified_payment_cannot_replace_newer_membership(self):
        self.storage.apply_verified_subscription(self.user.id, self.verified())
        older = self.verified(transaction="older", purchased=NOW - timedelta(days=2))
        with self.assertRaises(self.verification.VerificationError) as error:
            self.storage.apply_verified_subscription(self.user.id, older)
        self.assertEqual(error.exception.status, 409)
        self.assertEqual(len(self.records), 1)
        self.assertEqual(len(self.refills), 1)


if __name__ == "__main__":
    unittest.main()
