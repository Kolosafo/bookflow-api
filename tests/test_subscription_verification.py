import copy
from datetime import datetime, timezone
import importlib.util
from pathlib import Path
import sys
import unittest

MODULE = Path(__file__).parents[1] / "account" / "subscription_verification.py"
spec = importlib.util.spec_from_file_location("subscription_verification", MODULE)
verification = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = verification
spec.loader.exec_module(verification)
NOW = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
ENV = {"REVENUECAT_API_KEY": "configured-provider-read-key"}


def rc_payload(plan="premium", product="bookflow.premium.monthly"):
    return {"subscriber": {"entitlements": {plan: {
        "product_identifier": product, "expires_date": "2027-01-04T12:00:00Z",
        "purchase_date": "2026-12-04T10:00:00Z",
    }}, "subscriptions": {product: {
        "expires_date": "2027-01-04T12:00:00Z", "purchase_date": "2026-12-04T10:00:00Z",
        "store": "app_store", "store_transaction_id": "apple-transaction-123", "is_sandbox": True,
    }}}}


def verify(payload=None, user_id="reader-1", env=None):
    return verification.verify_revenuecat(user_id, env=ENV if env is None else env,
        fetch=lambda *_: copy.deepcopy(payload if payload is not None else rc_payload()), now=NOW)


class RevenueCatTests(unittest.TestCase):
    def test_looks_up_authenticated_user_with_configured_provider_key(self):
        calls = []
        result = verification.verify_revenuecat("reader/1", env=ENV,
            fetch=lambda *args: calls.append(args) or rc_payload(), now=NOW)
        self.assertEqual(calls, [("https://api.revenuecat.com/v1/subscribers/reader%2F1", "configured-provider-read-key")])
        self.assertEqual(result.plan, "premium")
        self.assertEqual(result.product_id, "bookflow.premium.monthly")
        self.assertEqual(result.expires_at.isoformat(), "2027-01-04T12:00:00+00:00")
        self.assertTrue(result.is_sandbox)  # Apple review uses sandbox transactions.

    def test_no_receipt_never_grants_client_requested_plan(self):
        with self.assertRaises(verification.VerificationError):
            verify({"subscriber": {"entitlements": {}, "subscriptions": {}}})

    def test_missing_or_wrong_store_key_fails_closed(self):
        for env in [{}, {"REVENUECAT_API_KEY": "goog_wrong_store"}, {"REVENUECAT_API_KEY": "test_wrong_store"}]:
            with self.assertRaises(verification.VerificationError) as error:
                verify(env=env)
            self.assertEqual(error.exception.status, 503)

    def test_existing_ios_sdk_key_is_sufficient_for_authoritative_customer_get(self):
        calls = []
        verified = verification.verify_revenuecat("reader-1", env={"REVENUECAT_API_KEY": "appl_existing_public_sdk_key"},
            fetch=lambda *args: calls.append(args) or rc_payload(), now=NOW)
        self.assertEqual(calls[0][1], "appl_existing_public_sdk_key")
        self.assertEqual(verified.product_id, "bookflow.premium.monthly")
        self.assertEqual(verified.transaction_id, "apple-transaction-123")
        self.assertEqual(verified.expires_at.isoformat(), "2027-01-04T12:00:00+00:00")

    def test_legacy_server_key_variable_still_works(self):
        self.assertEqual(verify(env={"REVENUECAT_SECRET_API_KEY": "configured-legacy-key"}).plan, "premium")

    def test_refunded_and_expired_receipts_rejected(self):
        for changes in [{"refunded_at": "2026-12-04T11:00:00Z"}, {"expires_date": "2026-12-01T00:00:00Z"}]:
            payload = rc_payload()
            payload["subscriber"]["subscriptions"]["bookflow.premium.monthly"].update(changes)
            with self.assertRaises(verification.VerificationError):
                verify(payload)

    def test_other_store_unknown_tier_and_lifetime_rejected(self):
        for value in ["play_store", "promotional"]:
            payload = rc_payload()
            payload["subscriber"]["subscriptions"]["bookflow.premium.monthly"]["store"] = value
            with self.assertRaises(verification.VerificationError):
                verify(payload)
        with self.assertRaises(verification.VerificationError):
            verify(rc_payload("administrator"))
        payload = rc_payload()
        payload["subscriber"]["subscriptions"]["bookflow.premium.monthly"]["expires_date"] = None
        with self.assertRaises(verification.VerificationError):
            verify(payload)

    def test_grace_period_is_provider_verified_and_does_not_change_period_reference(self):
        normal = verify()
        payload = rc_payload()
        for record in [payload["subscriber"]["entitlements"]["premium"], payload["subscriber"]["subscriptions"]["bookflow.premium.monthly"]]:
            record["grace_period_expires_date"] = "2027-01-07T12:00:00Z"
        extended = verify(payload)
        self.assertEqual(normal.reference, extended.reference)
        self.assertEqual(extended.expires_at.day, 7)

    def test_highest_verified_tier_wins(self):
        payload = rc_payload("basic", "basic-product")
        premium = rc_payload()
        payload["subscriber"]["entitlements"].update(premium["subscriber"]["entitlements"])
        payload["subscriber"]["subscriptions"].update(premium["subscriber"]["subscriptions"])
        self.assertEqual(verify(payload).plan, "premium")

    def test_reference_is_user_scoped_and_stable_across_restore_retries(self):
        self.assertEqual(verify().reference, verify().reference)
        self.assertNotEqual(verify().reference, verify(user_id="reader-2").reference)
        self.assertNotIn("server-only-test-secret", str(verify().audit_data()))

    def test_explicit_custom_entitlement_mapping(self):
        env = {**ENV, "REVENUECAT_ENTITLEMENT_PLANS": '{"BookFlow Pro":"premium"}'}
        self.assertEqual(verify(rc_payload("BookFlow Pro"), env=env).plan, "premium")
        with self.assertRaises(verification.VerificationError):
            verify(env={**ENV, "REVENUECAT_ENTITLEMENT_PLANS": '{"pro":"superadmin"}'})


def google_payload(plan="premium", product="bookflow_premium", base_plan="monthly"):
    payload = rc_payload(plan, product)
    entitlement = payload["subscriber"]["entitlements"][plan]
    subscription = payload["subscriber"]["subscriptions"][product]
    subscription.update(store="play_store", store_transaction_id="GPA.test..0")
    if base_plan is not None:
        entitlement["product_plan_identifier"] = base_plan
        subscription["product_plan_identifier"] = base_plan
    return payload


class GoogleRevenueCatTests(unittest.TestCase):
    env = {**ENV, "REVENUECAT_GOOGLE_API_KEY": "goog_configured_public_sdk_key"}

    def check(self, payload=None, **kwargs):
        return verification.verify_revenuecat("reader-1", expected_store="play_store",
            env=kwargs.get("env", self.env), now=NOW,
            fetch=lambda *_: copy.deepcopy(payload if payload is not None else google_payload()))

    def test_store_specific_key_and_authenticated_user_lookup(self):
        calls = []
        result = verification.verify_revenuecat("reader/1", expected_store="play_store", env=self.env,
            fetch=lambda *args: calls.append(args) or google_payload(), now=NOW)
        self.assertEqual(calls, [("https://api.revenuecat.com/v1/subscribers/reader%2F1", self.env["REVENUECAT_GOOGLE_API_KEY"])])
        self.assertEqual(result.provider, "revenuecat_google")
        self.assertEqual(result.customer_id, "reader/1")
        self.assertEqual(result.product_id, "bookflow_premium:monthly")
        self.assertEqual(result.transaction_id, "GPA.test..0")

    def test_missing_google_key_never_falls_back_to_ios_or_legacy_key(self):
        for env in [ENV, {"REVENUECAT_SECRET_API_KEY": "legacy"},
                    {"REVENUECAT_GOOGLE_API_KEY": "appl_wrong_store"},
                    {"REVENUECAT_GOOGLE_API_KEY": "test_not_a_store"}]:
            with self.subTest(env_names=list(env)), self.assertRaises(verification.VerificationError) as error:
                self.check(env=env)
            self.assertEqual(error.exception.status, 503)

    def test_default_ios_call_still_rejects_google_receipts(self):
        with self.assertRaises(verification.VerificationError):
            verify(google_payload())
        self.assertEqual(verify().provider, "revenuecat")

    def test_wrong_store_expired_refunded_unknown_and_lifetime_rejected(self):
        variants = []
        for changes in [{"store": "app_store"}, {"store": "promotional"},
                        {"expires_date": "2026-12-01T00:00:00Z"},
                        {"refunded_at": "2026-12-04T11:00:00Z"}, {"expires_date": None}]:
            payload = google_payload()
            payload["subscriber"]["subscriptions"]["bookflow_premium"].update(changes)
            variants.append(payload)
        variants.append(google_payload("unknown_access"))
        for payload in variants:
            with self.assertRaises(verification.VerificationError):
                self.check(payload)

    def test_compound_exact_provider_identifier_is_not_double_suffixed(self):
        payload = google_payload(product="bookflow_premium:monthly")
        self.assertEqual(self.check(payload).product_id, "bookflow_premium:monthly")

    def test_legacy_product_without_base_plan_remains_supported(self):
        self.assertEqual(self.check(google_payload(base_plan=None)).product_id, "bookflow_premium")

    def test_mismatching_or_malformed_provider_plan_fails_closed(self):
        for value in ["yearly", "", "monthly:yearly", " monthly", ["monthly"], 1]:
            payload = google_payload()
            payload["subscriber"]["subscriptions"]["bookflow_premium"]["product_plan_identifier"] = value
            with self.assertRaises(verification.VerificationError):
                self.check(payload)
        with self.assertRaises(verification.VerificationError):
            self.check(google_payload(product="bookflow_premium:yearly", base_plan="monthly"))

    def test_no_product_prefix_or_other_base_plan_join(self):
        payload = google_payload()
        subscription = payload["subscriber"]["subscriptions"].pop("bookflow_premium")
        payload["subscriber"]["subscriptions"]["bookflow_premium:yearly"] = subscription
        with self.assertRaises(verification.VerificationError):
            self.check(payload)

    def test_exact_compound_product_mapping_and_conflicts(self):
        env = {**self.env, "REVENUECAT_PRODUCT_PLANS": '{"bookflow_premium:monthly":"premium"}'}
        self.assertEqual(self.check(google_payload("custom_access"), env=env).plan, "premium")
        with self.assertRaises(verification.VerificationError):
            self.check(google_payload("custom_access", base_plan="yearly"), env=env)
        with self.assertRaises(verification.VerificationError):
            self.check(google_payload("basic"), env=env)

    def test_highest_tier_selected_only_within_expected_store(self):
        payload = google_payload("basic", "bookflow_basic")
        apple = rc_payload("scholar", "apple_scholar")
        for key in ["entitlements", "subscriptions"]:
            payload["subscriber"][key].update(apple["subscriber"][key])
        self.assertEqual(self.check(payload).plan, "basic")

    def test_grace_extension_preserves_google_period_reference(self):
        payload = google_payload()
        first = self.check(payload)
        for record in [payload["subscriber"]["entitlements"]["premium"], payload["subscriber"]["subscriptions"]["bookflow_premium"]]:
            record["grace_period_expires_date"] = "2027-01-07T12:00:00Z"
        restored = self.check(payload)
        self.assertEqual(first.reference, restored.reference)
        self.assertEqual(restored.expires_at.day, 7)
        self.assertNotEqual(first.reference, verify().reference)

    def test_invalid_store_and_provider_payloads_raise_controlled_errors(self):
        with self.assertRaises(verification.VerificationError) as error:
            verification.verify_revenuecat("reader", expected_store="unknown", env=self.env)
        self.assertEqual(error.exception.status, 400)
        for payload in [[], {"subscriber": {"entitlements": ["premium"]}},
                        {"subscriber": {"subscriptions": ["product"]}}]:
            with self.assertRaises(verification.VerificationError) as error:
                self.check(payload)
            self.assertEqual(error.exception.status, 503)


class PaystackTests(unittest.TestCase):
    pricing = [{"id": "premium", "currencyType": "USD", "price": 9.99, "packageAppleId": "BookFlowPremium"}]

    def payment(self):
        return {"status": True, "data": {"status": "success", "reference": "ref-123", "id": 123,
            "customer": {"email": "reader@example.com"}, "currency": "USD", "amount": 999,
            "paid_at": "2026-12-04T10:00:00Z"}}

    def check(self, payload):
        return verification.verify_paystack("reader-1", "reader@example.com", "ref-123", self.pricing,
            env={"PAYSTACK_SECRET_KEY": "secret"}, fetch=lambda *_: payload, now=NOW)

    def test_valid_payment_derives_tier_from_server_amount(self):
        result = self.check(self.payment())
        self.assertEqual(result.plan, "premium")
        self.assertEqual(result.amount, 9.99)
        self.assertEqual(result.expires_at.isoformat(), "2027-01-03T10:00:00+00:00")

    def test_wrong_email_reference_currency_amount_or_unpaid_status_rejected(self):
        for field, value in [("reference", "stolen-ref"), ("currency", "NGN"), ("amount", 1), ("status", "pending"), ("customer", {"email":"other@example.com"})]:
            payload = self.payment()
            payload["data"][field] = value
            with self.assertRaises(verification.VerificationError):
                self.check(payload)

    def test_expired_payment_cannot_reactivate_membership(self):
        payload = self.payment()
        payload["data"]["paid_at"] = "2026-01-01T00:00:00Z"
        with self.assertRaises(verification.VerificationError):
            self.check(payload)


if __name__ == "__main__":
    unittest.main()
