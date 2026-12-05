"""Reading Goals unit + real DRF/SQLite API tests. No deployment settings/DB.

Run this script directly so its isolated Django settings own the process.
"""
from datetime import date, datetime, timezone
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from django.conf import settings
settings.configure(
    SECRET_KEY="reading-goals-isolated-tests-only", USE_TZ=True,
    AUTH_USER_MODEL="account.User", DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    INSTALLED_APPS=["django.contrib.auth", "django.contrib.contenttypes", "account",
                    "bookflow_api.reading_goals_dev_settings.LocalBooksConfig", "notifications"],
    DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
    REST_FRAMEWORK={"DEFAULT_AUTHENTICATION_CLASSES": ["account.authentication.BookFlowJWTAuthentication"]},
    ROOT_URLCONF=__name__, PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
    CLOUDINARY_STORAGE={"CLOUD_NAME": "local", "API_KEY": "local", "API_SECRET": "local"},
)
import django
django.setup()
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.urls import path
from account.models import User
from books.models import BookCompletion, ReadingGoal, ReadingGoalProfile, UserExtractedBooks
from books.reading_goals import progress, local_year
from books import reading_goal_views as views
from rest_framework.test import APIClient
from django.test import override_settings

urlpatterns = [
    path("books/goals/", views.current_goal),
    path("books/goals/completions/", views.completions),
    path("books/goals/completions/<path:book_id>/", views.undo_completion),
    path("books/goals/history/", views.history),
]
call_command("migrate", verbosity=0)
NOW = datetime(2027, 7, 2, 12, tzinfo=timezone.utc)
GOALS = "/books/goals/"
COMPLETIONS = GOALS + "completions/"
ZONE = "Africa/Lagos"


class ProgressTests(unittest.TestCase):
    def test_percent_is_clamped_and_real_completed_count_is_independent(self):
        self.assertEqual(progress(12, 3, date(2027, 3, 1))["percent"], 25)
        self.assertEqual(progress(6, 1, date(2027, 3, 1))["percent"], 16)
        self.assertEqual(progress(12, 14, date(2027, 3, 1))["percent"], 100)
        self.assertEqual(progress(12, 14, date(2027, 3, 1))["pace_status"], "reached")

    def test_leap_year_day_of_year_and_pace(self):
        leap = progress(366, 59, date(2028, 2, 29))
        self.assertEqual(leap["expected_by_today"], 60)
        self.assertEqual(leap["books_behind"], 1)
        self.assertEqual(progress(12, 0, date(2027, 1, 1))["books_behind"], 1)
        self.assertEqual(progress(12, 6, date(2027, 7, 1))["pace_status"], "on_track")
        self.assertEqual(progress(12, 11, date(2027, 12, 31))["books_behind"], 1)
        self.assertEqual(progress(None, 3, date(2027, 1, 1))["pace_status"], "none")

    def test_dec31_jan1_boundary_is_user_local(self):
        instant = datetime(2027, 1, 1, 0, 30, tzinfo=timezone.utc)
        self.assertEqual(local_year(ZoneInfo("America/Los_Angeles"), instant), 2026)
        self.assertEqual(local_year(ZoneInfo("Pacific/Kiritimati"), instant), 2027)


class ReadingGoalsAPITests(unittest.TestCase):
    def setUp(self):
        User.objects.all().delete()
        self.user = User.objects.create_user("reader@example.test", "pw", username="reader", status="activated")
        self.other = User.objects.create_user("other@example.test", "pw", username="other", status="activated")
        for number in range(1, 16):
            UserExtractedBooks.objects.create(user=self.user, book_id=f"book-{number}", book_title=f"Book {number}", book_author="An Author")
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.clock = patch("books.reading_goals.timezone.now", return_value=NOW)
        self.clock.start()
        self.addCleanup(self.clock.stop)

    def goal(self, target=12, year=2027, **extra):
        return self.client.put(GOALS, {"target_count": target, "year": year, "timezone": ZONE, **extra}, format="json")

    def finish(self, book="book-1", when=None, zone=ZONE, **extra):
        return self.client.post(COMPLETIONS, {"book_id": book, "book_title": "Spoofed title",
            "book_author": "Spoofed author", "completed_at": when or NOW.isoformat(), "timezone": zone, **extra}, format="json")

    def undo(self, book="book-1", year=2027):
        return self.client.delete(COMPLETIONS + book + "/?" + urlencode({"goal_year": year, "timezone": ZONE}))

    def get_goal(self, zone=ZONE):
        return self.client.get(GOALS, {"timezone": zone})

    def test_empty_current_goal_and_set_update_are_free_without_usage_record(self):
        empty = self.get_goal()
        self.assertEqual(empty.status_code, 200)
        self.assertIsNone(empty.data["target_count"])
        self.assertEqual(empty.data["suggested_target"], 12)
        first = self.goal()
        self.assertEqual(first.status_code, 200, first.data)
        self.assertTrue(first.data["goal_created"])
        self.assertIsNone(first.data["old_target_count"])
        updated = self.goal(24)
        self.assertFalse(updated.data["goal_created"])
        self.assertEqual(updated.data["old_target_count"], 12)
        self.assertEqual(updated.data["target_count"], 24)
        self.assertEqual(ReadingGoal.objects.filter(user=self.user, year=2027).count(), 1)

    def test_completion_without_goal_then_set_goal_derives_progress(self):
        response = self.finish()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data["first_completion"])
        self.assertTrue(response.data["completion_created"])
        self.assertEqual(response.data["completed"], 1)
        self.assertIsNone(response.data["target_count"])
        self.assertEqual(response.data["completions"][0]["book_title"], "Book 1")
        self.assertEqual(self.goal(4).data["new_milestones"], [25])

    def test_duplicate_completion_is_idempotent_and_keeps_original_time(self):
        self.goal(4)
        first = self.finish(when="2027-02-01T12:00:00Z")
        duplicate = self.finish(when="2027-06-01T12:00:00Z")
        self.assertEqual(first.data["new_milestones"], [25])
        self.assertEqual(duplicate.data["new_milestones"], [])
        self.assertFalse(duplicate.data["completion_created"])
        self.assertFalse(duplicate.data["first_completion"])
        self.assertEqual(duplicate.data["completed"], 1)
        self.assertEqual(duplicate.data["completions"], first.data["completions"])
        self.assertEqual(BookCompletion.objects.count(), 1)

    def test_undo_is_idempotent_and_re_finish_does_not_repeat_review_or_milestone(self):
        self.goal(4)
        self.finish()
        undone = self.undo()
        self.assertEqual(undone.status_code, 200, undone.data)
        self.assertTrue(undone.data["completion_deleted"])
        self.assertEqual(undone.data["completed"], 0)
        self.assertFalse(self.undo().data["completion_deleted"])
        again = self.finish()
        self.assertEqual(again.data["new_milestones"], [])
        self.assertFalse(again.data["first_completion"])
        self.assertEqual(again.data["milestones_reached"], [25])

    def test_all_milestones_fire_once_and_read_does_not_consume_them(self):
        self.goal(4)
        self.assertEqual(self.get_goal().data["new_milestones"], [])
        for index, mark in enumerate([25, 50, 75, 100], start=1):
            response = self.finish(f"book-{index}")
            self.assertEqual(response.data["new_milestones"], [mark])
        self.assertEqual(self.get_goal().data["pace_status"], "reached")
        self.assertEqual(self.goal(4).data["new_milestones"], [])
        self.goal(12)
        self.goal(4)
        self.assertEqual(self.get_goal().data["milestones_reached"], [25, 50, 75, 100])

    def test_lowering_target_below_completed_keeps_real_numbers(self):
        self.goal(24)
        for index in range(1, 15):
            self.finish(f"book-{index}")
        response = self.goal(12)
        self.assertEqual(response.data["completed"], 14)
        self.assertEqual(response.data["percent"], 100)
        self.assertEqual(response.data["pace_status"], "reached")
        self.assertIn(100, response.data["new_milestones"])

    def test_rollover_history_previous_target_and_delayed_mutations(self):
        self.goal(12, 2026)
        self.finish(when="2026-12-31T12:00:00Z")
        current = self.get_goal().data
        self.assertEqual(current["year"], 2027)
        self.assertIsNone(current["target_count"])
        self.assertEqual(current["suggested_target"], 12)
        self.assertEqual(current["history"][0]["completed"], 1)
        self.assertEqual(self.goal(24, 2026).data["event_year"], 2026)
        self.assertIsNone(self.get_goal().data["target_count"])
        self.assertEqual(self.undo(year=2026).data["history"][0]["completed"], 0)

    def test_offline_completion_original_timezone_decides_year_and_can_repeat_next_year(self):
        self.goal(4, 2026)
        old = self.finish(when="2027-01-01T00:30:00Z", zone="America/Los_Angeles")
        self.assertEqual(old.status_code, 200, old.data)
        self.assertEqual(old.data["event_year"], 2026)
        self.assertEqual(old.data["event_target_count"], 4)
        self.assertEqual(old.data["completed"], 0)
        self.finish(when="2027-01-01T00:30:00Z", zone="Pacific/Kiritimati")
        self.assertEqual(BookCompletion.objects.count(), 2)
        self.assertEqual(self.get_goal().data["completed"], 1)

    def test_completions_year_endpoint_newest_first_and_undo_changes_history(self):
        self.finish("book-1", when="2027-02-01T12:00:00Z")
        self.finish("book-2", when="2027-03-01T12:00:00Z")
        self.finish("book-3", when="2026-12-01T12:00:00Z")
        response = self.client.get(COMPLETIONS, {"timezone": ZONE, "year": 2027})
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row["book_id"] for row in response.data], ["book-2", "book-1"])
        old = self.client.get(COMPLETIONS, {"timezone": ZONE, "year": 2026})
        self.assertEqual(len(old.data), 1)

    def test_all_endpoints_are_private_and_user_id_spoof_does_not_change_ownership(self):
        self.goal(12, user_id=str(self.other.pk))
        self.finish(user_id=str(self.other.pk))
        self.goal(6, 2026)
        self.finish("book-2", when="2026-12-01T12:00:00Z")
        self.assertEqual(ReadingGoal.objects.filter(user=self.other).count(), 0)
        self.client.force_authenticate(self.other)
        self.assertIsNone(self.get_goal().data["target_count"])
        self.assertEqual(self.get_goal().data["completed"], 0)
        self.assertEqual(self.client.get(COMPLETIONS, {"timezone": ZONE}).data, [])
        self.assertEqual(self.client.get(GOALS + "history/", {"timezone": ZONE}).data, [])
        self.assertFalse(self.undo().data["completion_deleted"])
        self.assertEqual(self.finish().status_code, 404)
        self.assertEqual(BookCompletion.objects.filter(user=self.user).count(), 2)

    def test_anonymous_requests_cannot_read_or_write_any_endpoint(self):
        self.client = APIClient()
        for method, path, payload in [
            ("get", GOALS, {"timezone": ZONE}),
            ("put", GOALS, {"timezone": ZONE, "year": 2027, "target_count": 12}),
            ("get", COMPLETIONS, {"timezone": ZONE}),
            ("post", COMPLETIONS, {"timezone": ZONE, "book_id": "book-1"}),
            ("delete", COMPLETIONS + "book-1/", {"timezone": ZONE, "goal_year": 2027}),
            ("get", GOALS + "history/", {"timezone": ZONE}),
        ]:
            response = getattr(self.client, method)(path, payload)
            self.assertEqual(response.status_code, 401, (method, path, response.data))

    def test_validation_bad_targets_years_zones_and_finished_times(self):
        for target in [0, 366, True, 1.5, "12", None]:
            self.assertEqual(self.goal(target).status_code, 400, target)
        for year in [2028, 1899, True, "2027.0", 2027.5]:
            self.assertEqual(self.goal(12, year).status_code, 400, year)
        for zone in ["Mars/Bookflow", "", "../UTC"]:
            self.assertEqual(self.get_goal(zone).status_code, 400, zone)
            self.assertEqual(self.finish(zone=zone).status_code, 400, zone)
        for instant in ["not-a-time", "2027-02-30T12:00:00Z", "2027-01-01T12:00:00", "2028-01-01T00:00:00Z", "0001-01-01T00:00:00Z"]:
            self.assertEqual(self.finish(when=instant).status_code, 400, instant)
        self.assertEqual(self.client.get(GOALS).status_code, 400)
        self.assertEqual(self.client.delete(COMPLETIONS + "book-1/", {"timezone": ZONE}).status_code, 400)

    def test_constraints_and_account_deletion_cascade_owned_goal_data(self):
        self.goal(12)
        self.finish()
        with self.assertRaises(IntegrityError), transaction.atomic():
            ReadingGoal.objects.create(user=self.user, year=2027, target_count=6)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ReadingGoal.objects.create(user=self.user, year=2026, target_count=0)
        with self.assertRaises(IntegrityError), transaction.atomic():
            BookCompletion.objects.create(user=self.user, book_id="book-1", goal_year=2027, completed_at=NOW)
        self.user.delete()
        self.assertFalse(ReadingGoal.objects.exists())
        self.assertFalse(BookCompletion.objects.exists())
        self.assertFalse(ReadingGoalProfile.objects.exists())
        self.assertTrue(User.objects.filter(pk=self.other.pk).exists())

    def test_failed_completion_rolls_back_profile_and_milestones(self):
        self.goal(4)
        with patch.object(ReadingGoalProfile, "save", side_effect=RuntimeError("local simulated DB error")):
            with self.assertRaises(RuntimeError):
                self.finish()
        self.assertEqual(BookCompletion.objects.count(), 0)
        self.assertEqual(ReadingGoal.objects.get(user=self.user).milestones_reached, [])

    def test_seed_rejects_production_and_remote_database_before_any_write(self):
        with override_settings(DEBUG=False):
            with self.assertRaises(CommandError):
                call_command("seed_reading_goals", user_email=self.user.email, timezone=ZONE)
        with override_settings(DEBUG=True), patch.dict(settings.DATABASES["default"], {"ENGINE": "django.db.backends.postgresql", "HOST": "remote.example"}):
            with self.assertRaises(CommandError):
                call_command("seed_reading_goals", user_email=self.user.email, timezone=ZONE)
        self.assertFalse(ReadingGoal.objects.exists())
        self.assertFalse(BookCompletion.objects.exists())

    @override_settings(DEBUG=True)
    def test_seed_is_exactly_three_of_twelve_idempotent_and_protects_real_completions(self):
        from io import StringIO
        for _ in range(2):
            call_command("seed_reading_goals", user_email=self.user.email, timezone=ZONE, stdout=StringIO())
            snapshot = self.get_goal().data
            self.assertEqual((snapshot["target_count"], snapshot["completed"], snapshot["percent"]), (12, 3, 25))
        self.finish()
        with self.assertRaises(CommandError):
            call_command("seed_reading_goals", user_email=self.user.email, timezone=ZONE, stdout=StringIO())
        self.assertEqual(BookCompletion.objects.count(), 4)


if __name__ == "__main__":
    unittest.main(verbosity=2)
