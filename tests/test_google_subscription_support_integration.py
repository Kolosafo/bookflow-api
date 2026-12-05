"""Real SQLite/API checks, synthetic records, provider/email calls mocked.

Uses the existing isolated auth harness to import unchanged application views.
No production settings, server, provider credential, SMTP or live DB is used.
"""
from datetime import timedelta
from pathlib import Path
import sys
import unittest
from unittest.mock import call, patch

sys.path.insert(0, str(Path(__file__).parent))
from test_auth_integration import views, User, APIRequestFactory, force_authenticate
from account.models import SupportMessage, SubscribeInApp, UserSubscriptionUsage
from account.legal_pages import support_page
from account.subscription_verification import verify_revenuecat
from django.utils import timezone


class GoogleSubscriptionApiIntegrationTests(unittest.TestCase):
    def setUp(self):
        User.objects.all().delete()
        self.factory = APIRequestFactory()
        self.user = User.objects.create_user(email="reader@example.test", username="reader",
            password="local-test-password", status="activated")
        self.now = timezone.now()
        record = {"expires_date": (self.now + timedelta(days=30)).isoformat(),
                  "purchase_date": (self.now - timedelta(hours=1)).isoformat(),
                  "product_plan_identifier": "monthly"}
        self.payload = {"subscriber": {"entitlements": {"premium": {
            **record, "product_identifier": "bookflow_premium"}}, "subscriptions": {
            "bookflow_premium": {**record, "store": "play_store", "store_transaction_id": "GPA.local..0"}}}}

    def post(self, data):
        request = self.factory.post("/account/subscribe/", data, format="json", HTTP_X_BOOKFLOW_AUTH_VERSION="2")
        force_authenticate(request, user=self.user)
        return views.subscribe(request)

    def verified(self, user_id, **kwargs):
        self.assertEqual(user_id, str(self.user.pk))
        return verify_revenuecat(user_id, **kwargs,
            env={"REVENUECAT_GOOGLE_API_KEY": "goog_local_fixture"},
            fetch=lambda *_: self.payload, now=self.now)

    def test_google_route_ignores_client_customer_plan_and_receipt_claims(self):
        with patch.object(views, "verify_revenuecat", side_effect=self.verified) as provider:
            response = self.post({"provider": "google", "type": "scholar", "customerId": "other-reader",
                "productId": "fake-product", "status": "success", "data": {"subscription": "scholar"}})
        self.assertEqual(response.status_code, 200, response.data)
        provider.assert_called_once_with(str(self.user.pk), expected_store="play_store")
        self.user.refresh_from_db()
        self.assertEqual(self.user.subscription, "premium")
        record = SubscribeInApp.objects.get(user=self.user)
        self.assertEqual(record.productId, "bookflow_premium:monthly")
        self.assertEqual(record.data["provider"], "revenuecat_google")

    def test_google_restore_retry_does_not_refill_or_duplicate_period(self):
        with patch.object(views, "verify_revenuecat", side_effect=self.verified):
            self.assertEqual(self.post({"provider": "google"}).status_code, 200)
            usage = UserSubscriptionUsage.objects.get(user=self.user)
            usage.summaries = 2; usage.save(update_fields=["summaries"])
            self.assertEqual(self.post({"provider": "google"}).status_code, 200)
        self.assertEqual(SubscribeInApp.objects.filter(user=self.user).count(), 1)
        self.assertEqual(UserSubscriptionUsage.objects.get(user=self.user).summaries, 2)

    def test_wrong_store_and_expired_records_do_not_update_user_or_usage(self):
        for field, value in [("store", "app_store"), ("refunded_at", self.now.isoformat()),
                             ("expires_date", (self.now - timedelta(hours=2)).isoformat())]:
            with self.subTest(field=field):
                previous = self.payload["subscriber"]["subscriptions"]["bookflow_premium"].copy()
                self.payload["subscriber"]["subscriptions"]["bookflow_premium"][field] = value
                with patch.object(views, "verify_revenuecat", side_effect=self.verified):
                    self.assertEqual(self.post({"provider": "google"}).status_code, 402)
                self.payload["subscriber"]["subscriptions"]["bookflow_premium"] = previous
        self.user.refresh_from_db()
        self.assertEqual(self.user.subscription, "free")
        self.assertEqual(SubscribeInApp.objects.filter(user=self.user).count(), 0)
        self.assertFalse(UserSubscriptionUsage.objects.filter(user=self.user).exists())

    def test_default_apple_provider_keeps_original_verifier_call(self):
        with patch.object(views, "verify_revenuecat") as provider, patch.object(views, "apply_verified_subscription", return_value=self.user):
            self.assertEqual(self.post({}).status_code, 200)
        provider.assert_called_once_with(str(self.user.pk))

    def test_unsupported_provider_rejected_before_verification(self):
        with patch.object(views, "verify_revenuecat") as provider:
            self.assertEqual(self.post({"provider": "other"}).status_code, 400)
        provider.assert_not_called()


class SupportReportsIntegrationTests(unittest.TestCase):
    def setUp(self):
        SupportMessage.objects.all().delete()
        self.factory = APIRequestFactory()
        self.support_connection = object()
        connection_patch = patch.object(views, "get_connection", return_value=self.support_connection)
        self.connections = connection_patch.start()
        self.addCleanup(connection_patch.stop)

    def test_support_id_default_is_already_callable_and_distinct(self):
        self.assertTrue(callable(SupportMessage._meta.get_field("id").default))
        first = SupportMessage.objects.create(email="reader@example.test", message="First synthetic report")
        second = SupportMessage.objects.create(email="reader@example.test", message="Second synthetic report")
        self.assertNotEqual(str(first.pk), str(second.pk))

    def test_two_public_route_posts_save_separate_reports_with_mocked_mail(self):
        with patch.object(views, "send_mail", return_value=1) as mail:
            for number in [1, 2]:
                request = self.factory.post("/account/support/", {
                    "email": "reader@example.test", "message": f"Synthetic AI feedback {number}"}, format="json")
                response = support_page(request)
                self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(SupportMessage.objects.count(), 2)
        self.assertEqual(len(set(SupportMessage.objects.values_list("pk", flat=True))), 2)
        self.assertEqual(mail.call_count, 4)  # All calls intercepted; no SMTP used.

    def submit_with_delivery_failures(self, failures):
        private_error = "SMTP private provider diagnostic with confidential values"
        effects = [RuntimeError(private_error) if channel in failures else 1
                   for channel in ["staff", "confirmation"]]
        request = self.factory.post("/account/support/", {
            "email": "reader@example.test", "message": "Synthetic private report text"}, format="json")
        with patch.object(views, "send_mail", side_effect=effects) as mail, self.assertLogs(views.logger, level="WARNING") as logs:
            response = support_page(request)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.data["errors"])
        self.assertEqual(SupportMessage.objects.count(), 1)
        self.assertEqual(mail.call_count, 2)  # One failed delivery does not skip the other.
        self.assertEqual(self.connections.call_args_list, [call(timeout=5), call(timeout=5)])
        for delivery in mail.call_args_list:
            self.assertIs(delivery.kwargs["connection"], self.support_connection)
        self.assertEqual({record.delivery_channel for record in logs.records}, set(failures))
        for record in logs.records:
            self.assertEqual(record.event, "support_email_failed")
            self.assertEqual(record.exception_type, "RuntimeError")
            self.assertIsNone(record.exc_info)
        for confidential in [private_error, "reader@example.test", "Synthetic private report text"]:
            self.assertNotIn(confidential, str(response.data))
            self.assertNotIn(confidential, str(logs.output))

    def test_staff_delivery_failure_keeps_saved_report_and_success_ack(self):
        self.submit_with_delivery_failures(["staff"])

    def test_confirmation_delivery_failure_keeps_saved_report_and_success_ack(self):
        self.submit_with_delivery_failures(["confirmation"])

    def test_both_delivery_failures_keep_saved_report_and_success_ack(self):
        self.submit_with_delivery_failures(["staff", "confirmation"])

    def test_invalid_report_is_rejected_without_save_or_mail(self):
        for payload in [{"message": "Help"}, {"email": "not-an-email", "message": "Help"},
                        {"email": "reader@example.test", "message": "   "}]:
            request = self.factory.post("/account/support/", payload, format="json")
            with patch.object(views, "send_mail") as mail:
                self.assertEqual(support_page(request).status_code, 400)
            mail.assert_not_called()
        self.assertEqual(SupportMessage.objects.count(), 0)

    def test_storage_failure_is_generic_and_never_acknowledges_success(self):
        private_error = "Private database exception with connection details"
        request = self.factory.post("/account/support/", {
            "email": "reader@example.test", "message": "Help"}, format="json")
        with patch.object(views.SupportSerializer, "save", side_effect=RuntimeError(private_error)), \
             patch.object(views, "send_mail") as mail, self.assertLogs(views.logger, level="WARNING") as logs:
            response = support_page(request)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(SupportMessage.objects.count(), 0)
        mail.assert_not_called()
        self.assertNotIn(private_error, str(response.data))
        self.assertNotIn(private_error, str(logs.output))
        self.assertEqual(logs.records[0].event, "support_save_failed")

    def test_reporter_cannot_mark_new_report_resolved(self):
        request = self.factory.post("/account/support/", {
            "email": "reader@example.test", "message": "Help", "isResolved": True}, format="json")
        with patch.object(views, "send_mail", return_value=1):
            self.assertEqual(support_page(request).status_code, 200)
        self.assertFalse(SupportMessage.objects.get().isResolved)

    def test_each_support_delivery_requests_and_uses_five_second_socket_timeout(self):
        request = self.factory.post("/account/support/", {
            "email": "reader@example.test", "message": "Synthetic report"}, format="json")
        with patch.object(views, "send_mail", return_value=1) as mail:
            response = support_page(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(SupportMessage.objects.count(), 1)
        self.assertEqual(self.connections.call_args_list, [call(timeout=5), call(timeout=5)])
        self.assertEqual(mail.call_count, 2)
        self.assertTrue(all(delivery.kwargs["connection"] is self.support_connection
                            for delivery in mail.call_args_list))

    def test_connection_timeout_preserves_saved_report_ack_and_never_calls_mail(self):
        private_error = "Private SMTP connection host diagnostic"
        self.connections.side_effect = TimeoutError(private_error)
        request = self.factory.post("/account/support/", {
            "email": "reader@example.test", "message": "Synthetic report"}, format="json")
        with patch.object(views, "send_mail") as mail, self.assertLogs(views.logger, level="WARNING") as logs:
            response = support_page(request)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.data["errors"])
        self.assertEqual(SupportMessage.objects.count(), 1)
        self.assertEqual(self.connections.call_args_list, [call(timeout=5), call(timeout=5)])
        mail.assert_not_called()
        self.assertEqual({record.delivery_channel for record in logs.records}, {"staff", "confirmation"})
        self.assertTrue(all(record.exception_type == "TimeoutError" for record in logs.records))
        self.assertNotIn(private_error, str(response.data))
        self.assertNotIn(private_error, str(logs.output))


if __name__ == "__main__":
    unittest.main()
