"""Real JWT deletion with the deployed ReadingGoals models installed.

The existing goals harness uses isolated SQLite/local settings. Only scheduler
and email imports are stubbed before importing account views; no live calls.
"""
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).parent))
from test_reading_goals import User, ReadingGoal, ReadingGoalProfile, BookCompletion, NOW
tasks = types.ModuleType('books.tasks')
tasks.SCHEDULE_FREE_TIER = lambda: None
tasks.single_free_trial = lambda user: None
sys.modules['books.tasks'] = tasks
email = types.ModuleType('account.emailFunc')
email.send_verification_email = lambda *args: None
email.send_free_trial_email = lambda *args: None
sys.modules['account.emailFunc'] = email
from account import views
from account.models import SupportMessage, UserSubscriptionUsage
from rest_framework.test import APIRequestFactory
from rest_framework_simplejwt.tokens import RefreshToken


class DeletionGoalsIntegrationTests(unittest.TestCase):
    def setUp(self):
        SupportMessage.objects.all().delete()
        User.objects.all().delete()
        self.user = User.objects.create_user(email='reader@example.test',username='reader',status='activated')
        self.other = User.objects.create_user(email='other@example.test',username='other',status='activated')
        for user in [self.user,self.other]:
            ReadingGoal.objects.create(user=user,year=2027,target_count=12)
            ReadingGoalProfile.objects.create(user=user,first_finished_at=NOW)
            BookCompletion.objects.create(user=user,book_id='public-book',book_title='Public book',goal_year=2027,completed_at=NOW)
            UserSubscriptionUsage.objects.create(user=user,summaries=5,notes=2,reminders=1)
        self.factory = APIRequestFactory()
        self.access = str(RefreshToken.for_user(self.user).access_token)

    def delete(self):
        request = self.factory.post('/account/delete_account/',{
            'user_id':str(self.other.pk),'email':self.other.email,
            'reason':'Synthetic private feedback is not retained'},format='json',
            HTTP_AUTHORIZATION='Bearer '+self.access)
        return views.delete_account(request)

    def test_authenticated_delete_cascades_own_goals_and_preserves_other_account(self):
        owned=SupportMessage.objects.create(user=self.user,email='alternate@example.test',message='Synthetic report')
        legacy=SupportMessage.objects.create(email=self.user.email,message='Unlinked historical report')
        response=self.delete()
        self.assertEqual(response.status_code,200,response.data)
        for model in [ReadingGoal,ReadingGoalProfile,BookCompletion,UserSubscriptionUsage]:
            self.assertFalse(model.objects.filter(user_id=self.user.pk).exists(),model.__name__)
            self.assertTrue(model.objects.filter(user_id=self.other.pk).exists(),model.__name__)
        self.assertFalse(SupportMessage.objects.filter(pk=owned.pk).exists())
        self.assertTrue(SupportMessage.objects.filter(pk=legacy.pk).exists())
        task=SupportMessage.objects.get(request_kind='account_deletion')
        self.assertIsNone(task.user_id)
        self.assertEqual(task.account_reference,str(self.user.pk))
        self.assertEqual(task.email,'reader@example.test')

    def test_follow_up_save_failure_restores_goal_data_after_real_cascade(self):
        observed=[]
        def fail_task(**kwargs):
            observed.append(all(not model.objects.filter(user_id=self.user.pk).exists()
                for model in [ReadingGoal,ReadingGoalProfile,BookCompletion]))
            raise RuntimeError('Synthetic task storage failure')
        with patch.object(SupportMessage.objects,'create',side_effect=fail_task),self.assertLogs(views.logger,level='WARNING'):
            response=self.delete()
        self.assertEqual(response.status_code,503)
        self.assertEqual(observed,[True])
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())
        for model in [ReadingGoal,ReadingGoalProfile,BookCompletion,UserSubscriptionUsage]:
            self.assertTrue(model.objects.filter(user_id=self.user.pk).exists(),model.__name__)
            self.assertTrue(model.objects.filter(user_id=self.other.pk).exists(),model.__name__)
        self.assertFalse(SupportMessage.objects.filter(request_kind='account_deletion').exists())


if __name__=='__main__':
    unittest.main(verbosity=2)
