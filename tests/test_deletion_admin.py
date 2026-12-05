"""Actual Django admin methods and SQLite; synthetic data, no live services."""
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).parents[1]))
from django.conf import settings
settings.configure(SECRET_KEY='synthetic-admin-tests', USE_TZ=True,
    INSTALLED_APPS=['django.contrib.auth','django.contrib.contenttypes','account','django.contrib.admin'],
    AUTH_USER_MODEL='account.User', DATABASES={'default':{'ENGINE':'django.db.backends.sqlite3','NAME':':memory:'}},
    PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
import django
django.setup()
from django.apps import apps
from django.db import connection
for model in apps.get_models():
    with connection.schema_editor() as editor:
        editor.create_model(model)
from django.contrib import admin
from account.models import User, SupportMessage
from account.admin import UserAdmin, SupportMessageAdmin
from django.core.exceptions import PermissionDenied


class DeletionAdminTests(unittest.TestCase):
    def setUp(self):
        SupportMessage.objects.all().delete(); User.objects.all().delete()
        self.staff = User.objects.create_user(email='staff@example.test', username='staff',
            is_staff=True,is_superuser=True,status='activated')
        self.user = User.objects.create_user(email='reader@example.test',username='reader',status='activated')
        self.request = types.SimpleNamespace(user=self.staff,GET={})
        self.support_admin = SupportMessageAdmin(SupportMessage,admin.site)
        self.user_admin = UserAdmin(User,admin.site)

    def task(self, **values):
        return SupportMessage.objects.create(request_kind='account_deletion', account_reference='synthetic-account',
            email='reader@example.test',message='Controlled synthetic task',**values)

    def test_task_identity_kind_and_completion_are_read_only_and_queue_is_filterable(self):
        for field in ['user','request_kind','account_reference','email','message','retention_started_at','completed_at','isResolved']:
            self.assertIn(field,self.support_admin.get_readonly_fields(self.request))
        self.assertIn('request_kind',self.support_admin.list_filter)
        self.assertFalse(self.support_admin.has_add_permission(self.request))
        self.assertNotIn('delete_selected',self.support_admin.get_actions(self.request))

    def test_manual_completion_sets_timestamp_only_for_deletion_tasks(self):
        task=self.task()
        report=SupportMessage.objects.create(email='reader@example.test',message='Synthetic report')
        with patch.object(self.support_admin,'message_user'):
            self.support_admin.mark_external_cleanup_complete(self.request,SupportMessage.objects.all())
        task.refresh_from_db();report.refresh_from_db()
        self.assertTrue(task.isResolved);self.assertIsNotNone(task.completed_at)
        self.assertFalse(report.isResolved);self.assertIsNone(report.completed_at)

    def test_support_resolution_action_cannot_complete_pending_deletion_tasks(self):
        task=self.task()
        with patch.object(self.support_admin,'message_user'):
            self.support_admin.mark_support_resolved(self.request,SupportMessage.objects.all())
        task.refresh_from_db();self.assertFalse(task.isResolved);self.assertIsNone(task.completed_at)

    def test_completion_action_is_unavailable_without_change_permission(self):
        viewer=User.objects.create_user(email='viewer@example.test',username='viewer',is_staff=True,status='activated')
        request=types.SimpleNamespace(user=viewer,GET={})
        self.assertNotIn('mark_external_cleanup_complete',self.support_admin.get_actions(request))
        with self.assertRaises(PermissionDenied):
            self.support_admin.mark_external_cleanup_complete(request,SupportMessage.objects.all())

    def test_pending_tasks_cannot_be_deleted_through_single_or_bulk_admin_delete(self):
        task=self.task()
        inconsistent=self.task(isResolved=True)
        self.assertFalse(self.support_admin.has_delete_permission(self.request,task))
        self.support_admin.delete_queryset(self.request,SupportMessage.objects.all())
        self.assertEqual(SupportMessage.objects.filter(pk__in=[task.pk,inconsistent.pk]).count(),2)

    def test_staff_single_account_deletion_queues_canonical_follow_up(self):
        user_id=str(self.user.pk)
        SupportMessage.objects.create(user=self.user,email='alternate@example.test',message='Synthetic report')
        self.user_admin.delete_model(self.request,self.user)
        self.assertFalse(User.objects.filter(pk=user_id).exists())
        task=SupportMessage.objects.get(request_kind='account_deletion')
        self.assertEqual(task.account_reference,user_id);self.assertEqual(task.email,'reader@example.test')
        self.assertIsNone(task.user_id)

    def test_staff_bulk_account_deletion_queues_only_selected_accounts(self):
        other=User.objects.create_user(email='other@example.test',username='other',status='activated')
        selected={str(self.user.pk),str(other.pk)}
        self.user_admin.delete_queryset(self.request,User.objects.filter(pk__in=selected))
        self.assertEqual(set(SupportMessage.objects.values_list('account_reference',flat=True)),selected)
        self.assertTrue(User.objects.filter(pk=self.staff.pk).exists())


if __name__=='__main__':
    unittest.main(verbosity=2)
