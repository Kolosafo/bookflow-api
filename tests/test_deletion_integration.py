"""Actual SQLite/DRF deletion checks; synthetic records and mocked email only."""
from pathlib import Path
import json
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
from test_auth_integration import views, User, APIRequestFactory, force_authenticate
from account.models import DeleteAccount, OTPService, SupportMessage
from account.legal_pages import support_page
from account.auth_verification import IdentityVerificationError
from account.apple_revocation import AppleRevocationUnavailable
from django.db.models.signals import post_delete
from account.deletion_tasks import DELETION_TASK_MESSAGE, CASE_REFERENCES_PREFIX, delete_account_with_follow_up


class DeletionIntegrationTests(unittest.TestCase):
    def setUp(self):
        SupportMessage.objects.all().delete()
        DeleteAccount.objects.all().delete()
        OTPService.objects.all().delete()
        User.objects.all().delete()
        self.factory = APIRequestFactory()
        self.user = User.objects.create_user(email="reader@example.test", username="reader",
            password="synthetic-local-password", status="activated")
        self.other = User.objects.create_user(email="other@example.test", username="other",
            password="synthetic-local-password", status="activated")

    def report(self, authenticated=True, **payload):
        data = {"email": "alternate@example.test", "message": "Synthetic AI report", **payload}
        request = self.factory.post("/account/support/", data, format="json")
        if authenticated:
            force_authenticate(request, user=self.user)
        with patch.object(views, "send_mail", return_value=1), patch.object(views, "get_connection"):
            return support_page(request)

    def delete(self, **payload):
        request = self.factory.post("/account/delete_account/", payload, format="json")
        force_authenticate(request, user=self.user)
        return views.delete_account(request)

    def test_authenticated_report_uses_server_owner_and_preserves_contact_email(self):
        response = self.report(user=str(self.other.pk), user_id=str(self.other.pk),
            request_kind="account_deletion", account_reference=str(self.other.pk),
            completed_at="2000-01-01T00:00:00Z", retention_started_at="2000-01-01T00:00:00Z")
        self.assertEqual(response.status_code, 200, response.data)
        report = SupportMessage.objects.get()
        self.assertEqual(report.user_id, str(self.user.pk))
        self.assertEqual(report.email, "alternate@example.test")
        self.assertEqual(report.request_kind, "support")
        self.assertIsNone(report.account_reference)
        self.assertIsNone(report.completed_at)
        self.assertGreater(report.retention_started_at.year, 2000)
        self.assertNotIn("user", response.data)

    def test_anonymous_report_cannot_claim_an_account_owner(self):
        response = self.report(authenticated=False, user=str(self.user.pk), user_id=str(self.user.pk),
            request_kind="account_deletion", account_reference=str(self.user.pk))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIsNone(SupportMessage.objects.get().user_id)
        self.assertEqual(SupportMessage.objects.get().request_kind, "support")
        self.assertIsNone(SupportMessage.objects.get().account_reference)

    def test_account_deletion_removes_owned_reports_with_any_contact_email(self):
        self.assertEqual(self.report().status_code, 200)
        self.assertEqual(self.report(email=self.other.email).status_code, 200)
        case_ids = set(SupportMessage.objects.values_list('pk', flat=True))
        self.assertEqual(self.delete().status_code, 200)
        self.assertFalse(SupportMessage.objects.filter(request_kind="support").exists())
        task = SupportMessage.objects.get(request_kind="account_deletion")
        self.assertIsNone(task.user_id)
        self.assertEqual(task.account_reference, str(self.user.pk))
        self.assertEqual(task.email, self.user.email)
        self.assertTrue(task.message.startswith(DELETION_TASK_MESSAGE))
        self.assertEqual(set(json.loads(task.message.split(CASE_REFERENCES_PREFIX)[1])), case_ids)
        self.assertFalse(task.isResolved)
        self.assertIsNone(task.completed_at)

    def test_direct_account_cascade_also_removes_linked_reports(self):
        own = SupportMessage.objects.create(user=self.user, email="alternate@example.test", message="Synthetic")
        other = SupportMessage.objects.create(user=self.other, email=self.user.email, message="Other owner")
        self.user.delete()
        self.assertFalse(SupportMessage.objects.filter(pk=own.pk).exists())
        self.assertTrue(SupportMessage.objects.filter(pk=other.pk).exists())

    def test_deletion_preserves_all_unowned_reports_and_other_accounts(self):
        legacy = [SupportMessage.objects.create(email=email, message="Synthetic legacy")
            for email in [self.user.email, "READER@EXAMPLE.TEST", self.other.email, None, ""]]
        other_owned = SupportMessage.objects.create(user=self.other, email=self.user.email, message="Other owner")
        self.assertEqual(self.delete(email=self.other.email, user=str(self.other.pk),
            user_id=str(self.other.pk), id=str(self.other.pk)).status_code, 200)
        for report in legacy:
            self.assertTrue(SupportMessage.objects.filter(pk=report.pk).exists())
        self.assertTrue(SupportMessage.objects.filter(pk=other_owned.pk).exists())
        self.assertTrue(User.objects.filter(pk=self.other.pk).exists())
        task = SupportMessage.objects.get(request_kind="account_deletion")
        self.assertEqual(task.account_reference, str(self.user.pk))
        self.assertEqual(task.email, self.user.email)

    def test_report_email_failure_still_links_saved_report_for_deletion(self):
        request = self.factory.post("/account/support/", {
            "email": "alternate@example.test", "message": "Synthetic AI report"}, format="json")
        force_authenticate(request, user=self.user)
        with patch.object(views, "send_mail", side_effect=RuntimeError("Synthetic mail failure")), \
             patch.object(views, "get_connection"), self.assertLogs(views.logger, level="WARNING"):
            self.assertEqual(support_page(request).status_code, 200)
        self.assertEqual(SupportMessage.objects.get().user_id, str(self.user.pk))
        self.assertEqual(self.delete().status_code, 200)
        self.assertFalse(SupportMessage.objects.filter(request_kind="support").exists())
        self.assertEqual(SupportMessage.objects.filter(request_kind="account_deletion").count(), 1)

    def test_apple_outage_deletes_linked_reports_but_keeps_unowned_reports(self):
        self.user.apple_user_id = "synthetic-apple-subject"
        self.user.is_apple_signin = True
        self.user.save(update_fields=["apple_user_id", "is_apple_signin"])
        owned = SupportMessage.objects.create(user=self.user, email="alternate@example.test", message="Owned")
        unowned = SupportMessage.objects.create(email=self.user.email, message="Unowned")
        with patch.object(views, "revoke_apple_authorization", side_effect=AppleRevocationUnavailable("Synthetic outage")):
            response = self.delete()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["data"]["apple_revocation_required"])
        self.assertFalse(SupportMessage.objects.filter(pk=owned.pk).exists())
        self.assertTrue(SupportMessage.objects.filter(pk=unowned.pk).exists())

    def test_legacy_feedback_payload_is_accepted_without_storing_or_echoing_free_text(self):
        existing = DeleteAccount.objects.create(reason="Historical synthetic feedback", additionalFeedback="Old row")
        private_text = "Synthetic identifying deletion feedback reader@example.test"
        response = self.delete(reason=private_text, additionalFeedback=private_text)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertNotIn(private_text, str(response.data))
        self.assertEqual(list(DeleteAccount.objects.values_list("pk", flat=True)), [str(existing.pk)])
        task = SupportMessage.objects.get(request_kind="account_deletion")
        self.assertTrue(task.message.startswith(DELETION_TASK_MESSAGE))
        self.assertNotIn(private_text, task.message)

    def test_delete_failure_keeps_account_linked_report_and_otp(self):
        report = SupportMessage.objects.create(user=self.user, email=self.user.email, message="Synthetic owned")
        otp = OTPService.objects.create(email=self.user.email, otp="1234", type="email_verification")
        deleted_reports = []
        def fail_after_report_delete(sender, instance, **kwargs):
            deleted_reports.append(str(instance.pk))
            raise RuntimeError("Synthetic storage failure after report delete")
        post_delete.connect(fail_after_report_delete, sender=SupportMessage, weak=False)
        try:
            with self.assertLogs(views.logger, level="WARNING"):
                response = self.delete(reason="Ignored synthetic feedback")
        finally:
            post_delete.disconnect(fail_after_report_delete, sender=SupportMessage)
        self.assertEqual(deleted_reports, [str(report.pk)])
        self.assertEqual(response.status_code, 503)
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())
        self.assertTrue(SupportMessage.objects.filter(pk=report.pk).exists())
        self.assertTrue(OTPService.objects.filter(pk=otp.pk).exists())
        self.assertFalse(DeleteAccount.objects.exists())
        self.assertFalse(SupportMessage.objects.filter(request_kind="account_deletion").exists())

    def test_wrong_apple_identity_does_not_remove_account_or_reports(self):
        self.user.apple_user_id = "synthetic-apple-subject"
        self.user.is_apple_signin = True
        self.user.save(update_fields=["apple_user_id", "is_apple_signin"])
        report = SupportMessage.objects.create(user=self.user, email=self.user.email, message="Synthetic")
        with patch.object(views, "revoke_apple_authorization", side_effect=IdentityVerificationError("Synthetic mismatch")):
            self.assertEqual(self.delete(appleAuthorizationCode="synthetic", appleIdentityToken="synthetic").status_code, 400)
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())
        self.assertTrue(SupportMessage.objects.filter(pk=report.pk).exists())
        self.assertFalse(SupportMessage.objects.filter(request_kind="account_deletion").exists())

    def test_unauthenticated_deletion_cannot_remove_reports(self):
        report = SupportMessage.objects.create(user=self.user, email=self.user.email, message="Synthetic")
        request = self.factory.post("/account/delete_account/", {}, format="json")
        self.assertIn(views.delete_account(request).status_code, [401, 403])
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())
        self.assertTrue(SupportMessage.objects.filter(pk=report.pk).exists())

    def test_task_storage_failure_rolls_back_deleted_account_reports_and_otp(self):
        report = SupportMessage.objects.create(user=self.user, email=self.user.email, message="Synthetic owned")
        otp = OTPService.objects.create(email=self.user.email, otp="1234", type="email_verification")
        private_error = "Synthetic private task storage diagnostic"
        with patch.object(SupportMessage.objects, "create", side_effect=RuntimeError(private_error)), \
             self.assertLogs(views.logger, level="WARNING") as logs:
            response = self.delete(reason="Not retained", additionalFeedback="Not retained")
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(private_error, str(response.data))
        self.assertNotIn(private_error, str(logs.output))
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())
        self.assertTrue(SupportMessage.objects.filter(pk=report.pk).exists())
        self.assertTrue(OTPService.objects.filter(pk=otp.pk).exists())
        self.assertFalse(SupportMessage.objects.filter(request_kind="account_deletion").exists())

    def test_repeated_deletion_service_queues_one_follow_up(self):
        user_id = str(self.user.pk)
        self.assertTrue(delete_account_with_follow_up(user_id))
        self.assertFalse(delete_account_with_follow_up(user_id))
        self.assertEqual(SupportMessage.objects.filter(request_kind="account_deletion", account_reference=user_id).count(), 1)

    def test_follow_up_is_created_only_after_local_account_delete(self):
        observations = []
        def observe_deleted_user(sender, instance, **kwargs):
            observations.append((User.objects.filter(pk=instance.pk).exists(),
                SupportMessage.objects.filter(request_kind="account_deletion").count()))
        post_delete.connect(observe_deleted_user, sender=User, weak=False)
        try:
            self.assertEqual(self.delete().status_code, 200)
        finally:
            post_delete.disconnect(observe_deleted_user, sender=User)
        self.assertEqual(observations, [(False, 0)])
        self.assertEqual(SupportMessage.objects.filter(request_kind="account_deletion").count(), 1)

    def test_follow_up_reloads_canonical_identity_after_provider_verification(self):
        self.user.apple_user_id = "synthetic-apple-subject"
        self.user.is_apple_signin = True
        self.user.save(update_fields=["apple_user_id", "is_apple_signin"])
        def verified(*args):
            User.objects.filter(pk=self.user.pk).update(email="canonical@example.test")
            return True
        with patch.object(views, "revoke_apple_authorization", side_effect=verified):
            self.assertEqual(self.delete(email="forged@example.test").status_code, 200)
        self.assertEqual(SupportMessage.objects.get(request_kind="account_deletion").email, "canonical@example.test")

    def test_staff_mail_has_server_case_and_account_references_for_alternate_contact(self):
        request = self.factory.post('/account/support/', {
            'email': 'alternate@example.test', 'message': 'Synthetic report',
            'id': 'forged-case', 'user_id': str(self.other.pk)}, format='json')
        force_authenticate(request, user=self.user)
        with patch.object(views,'send_mail',return_value=1) as mail,patch.object(views,'get_connection'):
            self.assertEqual(support_page(request).status_code,200)
        report=SupportMessage.objects.get()
        staff_body=mail.call_args_list[0].args[1]
        self.assertIn(f'BookFlow support case: {report.pk}\n',staff_body)
        self.assertIn(f'BookFlow account reference: {self.user.pk}\n',staff_body)
        self.assertNotIn('forged-case',staff_body)
        self.assertNotIn(str(self.other.pk),staff_body)

    def test_follow_up_case_references_include_only_owned_cases_not_email_matches(self):
        owned=[SupportMessage.objects.create(user=self.user,email=address,message='Private excerpt never copied')
            for address in ['alternate@example.test',self.other.email]]
        unrelated=SupportMessage.objects.create(user=self.other,email=self.user.email,message='Other')
        legacy=SupportMessage.objects.create(email=self.user.email,message='Unlinked')
        self.assertEqual(self.delete().status_code,200)
        task=SupportMessage.objects.get(request_kind='account_deletion')
        references=json.loads(task.message.split(CASE_REFERENCES_PREFIX)[1])
        self.assertEqual(set(references),{str(report.pk)for report in owned})
        self.assertNotIn(str(unrelated.pk),references);self.assertNotIn(str(legacy.pk),references)
        self.assertNotIn('Private excerpt never copied',task.message)
        self.assertTrue(SupportMessage.objects.filter(pk=unrelated.pk).exists())
        self.assertTrue(SupportMessage.objects.filter(pk=legacy.pk).exists())

    def test_case_reference_pages_are_bounded_without_silently_truncating_owned_cases(self):
        identifiers={f'owned-{number:094d}'for number in range(205)}
        SupportMessage.objects.bulk_create([SupportMessage(id=identifier,user=self.user,
            email='alternate@example.test',message='Synthetic')for identifier in identifiers])
        self.assertEqual(self.delete().status_code,200)
        tasks=list(SupportMessage.objects.filter(request_kind='account_deletion'))
        self.assertEqual(len(tasks),3)
        references=[]
        for task in tasks:
            page=json.loads(task.message.split(CASE_REFERENCES_PREFIX)[1])
            self.assertLessEqual(len(page),100)
            references.extend(page)
            self.assertEqual(task.account_reference,str(self.user.pk))
            self.assertIsNone(task.user_id)
        self.assertEqual(set(references),identifiers)
        self.assertEqual(len(references),len(identifiers))

    def test_later_case_page_storage_failure_rolls_back_account_and_earlier_task_pages(self):
        identifiers={f'owned-{number:094d}'for number in range(101)}
        SupportMessage.objects.bulk_create([SupportMessage(id=identifier,user=self.user,
            email='alternate@example.test',message='Synthetic')for identifier in identifiers])
        actual_create=SupportMessage.objects.create;observed=[]
        def create_task(**kwargs):
            observed.append(SupportMessage.objects.filter(request_kind='account_deletion').count())
            if len(observed)==2:raise RuntimeError('Synthetic second-page storage failure')
            return actual_create(**kwargs)
        with patch.object(SupportMessage.objects,'create',side_effect=create_task),self.assertLogs(views.logger,level='WARNING'):
            self.assertEqual(self.delete().status_code,503)
        self.assertEqual(observed,[0,1])
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())
        self.assertEqual(set(SupportMessage.objects.filter(user=self.user).values_list('pk',flat=True)),identifiers)
        self.assertFalse(SupportMessage.objects.filter(request_kind='account_deletion').exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
