"""Actual Django/SQLite ORM checks; isolated in-memory database, no production settings."""
from pathlib import Path
from datetime import timedelta
import importlib.util
import types
import sys
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).parents[1]))
from django.conf import settings
settings.configure(
    SECRET_KEY="isolated-test-only-key",
    INSTALLED_APPS=["django.contrib.auth", "django.contrib.contenttypes", "account", "books", "notifications"],
    AUTH_USER_MODEL="account.User", USE_TZ=True,
    DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
    DEFAULT_AUTO_FIELD="django.db.models.AutoField",
    MIGRATION_MODULES={"account": None, "books": None, "notifications": None},
)
import django
django.setup()
from django.core.management import call_command
from django.db import IntegrityError, transaction
from account.models import User, UserSubscriptionUsage, SubscribeInApp, SupportMessage, DeleteAccount
from django.utils import timezone
from django.apps import apps
from books.models import BookmarkBook, UserExtractedBooks, Notes, VideoNotes, ChatHistory
from books.serializers import NotesSerializer
from books.library_service import save_bookmark, save_library_note, LibraryError
from books.summary_access import grant_summary_access
from notifications.models import NoteNotification
from notifications.reminder_service import save_reminder, delete_reminder, get_reminder, ReminderError
call_command("migrate", run_syncdb=True, verbosity=0)


class LibraryIntegrationTests(unittest.TestCase):
    def setUp(self):
        User.objects.all().delete()
        self.user = User.objects.create_user("reader@example.com", "test-password", username="reader")
        self.other = User.objects.create_user("other@example.com", "test-password", username="other")
        self.usage = UserSubscriptionUsage.objects.create(user=self.user, notes=3, reminders=2, summaries=1)
        UserSubscriptionUsage.objects.create(user=self.other, notes=3, reminders=2, summaries=1)
        self.note_payload = {"book_id": "book-a", "book_title": "A", "book_author": "Author", "title": "Insight", "content": "Apply this idea", "note_type": "key insight"}
        self.bookmark_payload = {key: self.note_payload[key] for key in ("book_id", "book_title", "book_author")}
        self.reminder_payload = {"title": "Remember", "content": "Apply this idea", "frequency": "daily", "reminderTime": "2027-01-01T09:00:00+01:00"}

    def test_bookmarks_allow_same_book_for_two_users_and_retry_updates_metadata(self):
        first, created = save_bookmark(self.user, self.bookmark_payload)
        self.assertTrue(created)
        second, created = save_bookmark(self.user, dict(self.bookmark_payload, book_title="A revised title"))
        self.assertFalse(created); self.assertEqual(str(first.pk), str(second.pk))
        save_bookmark(self.other, self.bookmark_payload)
        self.assertEqual(BookmarkBook.objects.count(), 2)
        with self.assertRaises(IntegrityError), transaction.atomic():
            BookmarkBook.objects.create(user=self.user, book_id="book-a", book_title="A")

    def test_notes_allow_many_takeaways_per_book_and_exact_retry_at_zero_quota(self):
        first, created = save_library_note(self.user, self.note_payload)
        self.assertTrue(created)
        self.usage.refresh_from_db(); self.assertEqual(self.usage.notes, 2)
        self.assertEqual(NotesSerializer(first).data["content"], "Apply this idea")
        save_library_note(self.user, dict(self.note_payload, content="A second idea"))
        save_library_note(self.other, self.note_payload)
        self.assertEqual(Notes.objects.count(), 3)
        self.usage.refresh_from_db(); self.usage.notes = 0; self.usage.save()
        retried, created = save_library_note(self.user, self.note_payload)
        self.assertFalse(created); self.assertEqual(str(retried.pk), str(first.pk))
        with self.assertRaises(LibraryError): save_library_note(self.user, dict(self.note_payload, content="One more"))
        self.usage.refresh_from_db(); self.assertEqual(self.usage.notes, 0)

    def test_video_allows_many_insights_and_multiple_users_for_same_video(self):
        payload = {"video_id": "video-a", "video_title": "A useful video", "title": "Insight", "content": "First idea", "note_type": "insight"}
        first, _ = save_library_note(self.user, payload, "video")
        second, _ = save_library_note(self.user, dict(payload, content="Second idea"), "video")
        save_library_note(self.other, payload, "video")
        self.assertNotEqual(first.pk, second.pk); self.assertEqual(VideoNotes.objects.count(), 3)
        saved, _ = save_reminder(self.user, dict(self.reminder_payload, noteId=str(second.pk)), "video")
        self.assertEqual(saved.noteId, str(second.pk))
        self.assertEqual(str(get_reminder(self.user, str(second.pk), "video").pk), str(saved.pk))

    def test_summary_allowance_is_charged_once_and_shared_titles_have_separate_owners(self):
        self.assertTrue(grant_summary_access(self.user, "book-a", "A", "Author", ""))
        self.assertTrue(grant_summary_access(self.user, "book-a", "A", "Author", ""))
        self.assertTrue(grant_summary_access(self.other, "book-a", "A", "Author", ""))
        self.usage.refresh_from_db(); self.assertEqual(self.usage.summaries, 0)
        self.assertEqual(UserExtractedBooks.objects.count(), 2)
        self.assertFalse(grant_summary_access(self.user, "book-b", "B", "Author", ""))
        with self.assertRaises(IntegrityError), transaction.atomic():
            UserExtractedBooks.objects.create(user=self.user, book_id="book-a", book_title="A")

    def test_reminder_retry_updates_once_and_unauthorized_access_is_rejected(self):
        note, _ = save_library_note(self.user, self.note_payload)
        payload = dict(self.reminder_payload, noteId=str(note.pk))
        first, created = save_reminder(self.user, payload)
        self.assertTrue(created)
        self.usage.refresh_from_db(); self.usage.reminders = 0; self.usage.save()
        second, created = save_reminder(self.user, dict(payload, frequency="weekly"))
        self.assertFalse(created); self.assertEqual(str(first.pk), str(second.pk))
        self.assertEqual(NoteNotification.objects.count(), 1)
        for operation in (lambda: save_reminder(self.other, payload), lambda: delete_reminder(self.other, str(note.pk)), lambda: get_reminder(self.other, str(note.pk))):
            with self.assertRaises(ReminderError) as failure: operation()
            self.assertEqual(failure.exception.status, 404)
        delete_reminder(self.user, str(note.pk)); delete_reminder(self.user, str(note.pk))
        note.refresh_from_db(); self.assertFalse(note.has_notification)
        self.assertEqual(NoteNotification.objects.count(), 0)

    def test_expired_paid_allowance_is_reconciled_on_each_direct_write(self):
        for index, operation in enumerate(("note", "reminder", "summary")):
            user = User.objects.create_user(f"expired-{index}@example.com", "test-password", username=f"expired-{index}")
            now = timezone.now()
            purchased = now - timedelta(days=31)
            user.subscription = "premium"; user.date_subscribed = purchased.date(); user.save()
            usage = UserSubscriptionUsage.objects.create(user=user, notes=50, reminders=50, summaries=50)
            SubscribeInApp.objects.create(user=user, transactionRef=f"expired-{index}", status="server_verified", data={"plan": "premium", "purchased_at": purchased.isoformat(), "expires_at": (now - timedelta(hours=1)).isoformat()})
            if operation == "note":
                save_library_note(user, self.note_payload)
                usage.refresh_from_db(); self.assertEqual(usage.notes, 2)
            elif operation == "reminder":
                note = Notes.objects.create(user=user, **self.note_payload)
                save_reminder(user, dict(self.reminder_payload, noteId=str(note.pk)))
                usage.refresh_from_db(); self.assertEqual(usage.reminders, 1)
            else:
                grant_summary_access(user, "book-a", "A", "Author", "")
                usage.refresh_from_db(); self.assertEqual(usage.summaries, 0)
            user.refresh_from_db(); self.assertEqual(user.subscription, "free")

    def test_legacy_video_migration_canonicalizes_before_notes_share_source_ids(self):
        video = VideoNotes.objects.create(user=self.user, video_id="legacy-video", video_title="Video", content="Idea", title="Insight")
        legacy = NoteNotification.objects.create(user=self.user, noteId="legacy-video", content="Idea")
        path = Path(__file__).resolve().parents[1] / "books" / "migrations" / "0016_user_extracted_book_ownership.py"
        spec = importlib.util.spec_from_file_location("video_reminder_migration_test", path)
        migration = importlib.util.module_from_spec(spec); spec.loader.exec_module(migration)
        migration.canonicalize_video_reminders(apps, types.SimpleNamespace(connection=types.SimpleNamespace(alias="default")))
        legacy.refresh_from_db(); self.assertEqual(legacy.noteId, str(video.pk))
        sibling = VideoNotes.objects.create(user=self.user, video_id="legacy-video", video_title="Video", content="Another idea", title="Insight")
        delete_reminder(self.user, str(sibling.pk), "video")
        self.assertTrue(NoteNotification.objects.filter(pk=legacy.pk).exists())
        with self.assertRaises(ReminderError) as failure: get_reminder(self.user, "legacy-video", "video")
        self.assertEqual(failure.exception.code, "AmbiguousVideoNote")

    def test_failure_rolls_back_reminder_flag_and_usage(self):
        note, _ = save_library_note(self.user, self.note_payload)
        with patch.object(NoteNotification, "save", side_effect=RuntimeError("database unavailable")):
            with self.assertRaises(RuntimeError): save_reminder(self.user, dict(self.reminder_payload, noteId=str(note.pk)))
        note.refresh_from_db(); self.usage.refresh_from_db()
        self.assertFalse(note.has_notification); self.assertEqual(self.usage.reminders, 2)
        self.assertEqual(NoteNotification.objects.count(), 0)

    def test_account_deletion_cascades_owned_data_but_keeps_separate_support_feedback(self):
        user_id = str(self.user.pk)
        note = Notes.objects.create(user=self.user, **self.note_payload)
        BookmarkBook.objects.create(user=self.user, **self.bookmark_payload)
        UserExtractedBooks.objects.create(user=self.user, **self.bookmark_payload)
        VideoNotes.objects.create(user=self.user, video_id="public-video", video_title="Video", title="Insight", content="Synthetic idea")
        ChatHistory.objects.create(user=self.user, book_id="book-a", book_title="A", book_author="Author", user_message="Synthetic question", ai_response="Synthetic answer")
        NoteNotification.objects.create(user=self.user, noteId=str(note.pk), content="Synthetic reminder")
        support = SupportMessage.objects.create(email=self.user.email, message="Synthetic support report")
        feedback = DeleteAccount.objects.create(reason="Not using it", additionalFeedback="Synthetic optional feedback")
        self.user.delete()
        self.assertFalse(User.objects.filter(pk=user_id).exists())
        self.assertTrue(User.objects.filter(pk=self.other.pk).exists())
        for model in [Notes, VideoNotes, BookmarkBook, UserExtractedBooks, ChatHistory, NoteNotification, UserSubscriptionUsage]:
            self.assertFalse(model.objects.filter(user_id=user_id).exists(), model.__name__)
        self.assertTrue(SupportMessage.objects.filter(pk=support.pk).exists())
        self.assertTrue(DeleteAccount.objects.filter(pk=feedback.pk).exists())


if __name__ == "__main__": unittest.main(verbosity=2)
