from pathlib import Path
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).parents[1]))
from django.conf import settings
if not settings.configured:
    settings.configure(DEFAULT_CHARSET="utf-8", SECRET_KEY="isolated-legal-page-test")
from django.test import RequestFactory
from django.http import HttpResponse
from account import legal_pages


class LegalPageTests(unittest.TestCase):
    def setUp(self):
        self.requests = RequestFactory()

    def test_privacy_and_terms_are_public_readable_documents_without_placeholders(self):
        for view, title in [(legal_pages.privacy_page, "Privacy Policy"), (legal_pages.terms_page, "Terms of Use")]:
            response = view(self.requests.get("/"))
            self.assertEqual(response.status_code, 200)
            content = response.content.decode()
            self.assertIn(title, content)
            self.assertIn("app.bookflow@yahoo.com", content)
            self.assertNotIn("[insert your support email]", content)
            self.assertIn("viewport", content)
            self.assertIn("default-src 'none'", response["Content-Security-Policy"])
            self.assertEqual(response["X-Content-Type-Options"], "nosniff")

    def test_missing_policy_returns_helpful_error_instead_of_blank_or_fake_policy(self):
        with patch.object(legal_pages, "policy_document", side_effect=FileNotFoundError):
            response = legal_pages.privacy_page(self.requests.get("/"))
        self.assertEqual(response.status_code, 503)
        self.assertIn("Document unavailable", response.content.decode())
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_policy_pages_reject_mutations_and_support_page_keeps_post_compatibility(self):
        self.assertEqual(legal_pages.privacy_page(self.requests.post("/")).status_code, 405)
        self.assertEqual(legal_pages.support_page(self.requests.delete("/")).status_code, 405)
        fake = SimpleNamespace(contact_support=lambda request: HttpResponse("existing support handler", status=201))
        with patch.dict(sys.modules, {"account.views": fake}):
            # Remove a previously imported sibling attribute if another suite set it.
            import account
            previous = getattr(account, "views", None)
            if previous is not None:
                delattr(account, "views")
            try:
                response = legal_pages.support_page(self.requests.post("/", {"message":"Help"}))
            finally:
                if previous is not None:
                    account.views = previous
        self.assertEqual(response.status_code, 201)

    def test_support_has_contact_deletion_and_both_store_billing_help(self):
        response = legal_pages.support_page(self.requests.get("/account/support/"))
        self.assertEqual(response.status_code, 200)
        self.assertIn("mailto:app.bookflow@yahoo.com", response.content.decode())
        self.assertIn("does not cancel Apple billing", response.content.decode())
        self.assertIn("https://apps.apple.com/account/subscriptions/", response.content.decode())
        self.assertIn("does not cancel Google Play billing", response.content.decode())
        self.assertIn("https://play.google.com/store/account/subscriptions", response.content.decode())
        self.assertIn("Close account", response.content.decode())

    def test_support_has_external_account_data_deletion_request_and_truthful_exceptions(self):
        content = legal_pages.support_page(self.requests.get("/account/support/")).content.decode()
        self.assertIn("Request account and associated-data deletion", content)
        self.assertIn("mailto:app.bookflow@yahoo.com?subject=BookFlow%20account%20and%20data%20deletion%20request", content)
        self.assertIn("email address registered to your BookFlow account", content)
        for label in ["notes", "saved library", "chat history", "reminders", "support messages and ai reports", "optional deletion feedback", "backups", "payment-provider billing records"]:
            self.assertIn(label, content.lower())
        self.assertIn("linked to your account are removed", content)
        self.assertIn("Older or anonymous reports without an account link", content)
        self.assertIn("verify ownership separately before removing unlinked records", content)
        self.assertIn("We do not save new free-text deletion feedback", content)
        self.assertIn("copies in BookFlow-controlled support mailboxes", content)
        self.assertIn("Provider and mailbox cleanup is not automatic", content)
        self.assertIn("90-day retention policy", content)
        self.assertIn("30-day retention period", content)
        self.assertIn("Pending tasks remain until fulfilled", content)


if __name__ == "__main__":
    unittest.main()
