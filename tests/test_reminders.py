"""Service unit tests with an in-memory ORM; no credentials or live DB are used."""
import ast
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
import re
import types
import unittest


class Query:
    def __init__(self, rows): self.rows = list(rows)
    def filter(self, **filters):
        def matches(row):
            for key, value in filters.items():
                if key.endswith("__in"):
                    if getattr(row, key[:-4]) not in value: return False
                elif getattr(row, key) != value: return False
            return True
        return Query([row for row in self.rows if matches(row)])
    def exclude(self, **filters):
        excluded = self.filter(**filters).rows
        return Query([row for row in self.rows if row not in excluded])
    def select_for_update(self): return self
    def order_by(self, *args): return self
    def first(self): return self.rows[0] if self.rows else None
    def count(self): return len(self.rows)
    def get(self, **filters):
        rows = self.filter(**filters).rows
        if len(rows) != 1: raise Missing()
        return rows[0]
    def delete(self):
        for row in self.rows: row.__class__.rows.remove(row)


class Manager:
    def __init__(self, model): self.model = model
    def __getattr__(self, name): return getattr(Query(self.model.rows), name)


class Missing(Exception): pass
class Record:
    def __init_subclass__(cls): cls.rows = []; cls.objects = Manager(cls); cls.DoesNotExist = Missing
    def __init__(self, **values):
        self.id = values.pop("id", f"row-{id(self)}"); self.pk = self.id
        self.__dict__.update(values)
        self.saved_fields = []
    def save(self, update_fields=None):
        if self not in self.__class__.rows: self.__class__.rows.append(self)
        self.saved_fields.append(update_fields)


class User(Record): pass
class Usage(Record): pass
class Note(Record): pass
class VideoNote(Record): pass
class Reminder(Record): pass


def load_service():
    path = Path(__file__).resolve().parents[1] / "notifications" / "reminder_service.py"
    tree = ast.parse(path.read_text())
    namespace = {
        "re": re, "datetime": datetime, "expire_verified_subscription": lambda user: None,
        "transaction": types.SimpleNamespace(atomic=nullcontext),
        "User": User, "UserSubscriptionUsage": Usage, "Notes": Note,
        "VideoNotes": VideoNote, "NoteNotification": Reminder,
    }
    definitions = ast.Module(body=[node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.ClassDef))], type_ignores=[])
    exec(compile(definitions, str(path), "exec"), namespace)
    return namespace


class ReminderTests(unittest.TestCase):
    def setUp(self):
        for model in [User, Usage, Note, VideoNote, Reminder]: model.rows.clear()
        self.service = load_service()
        self.user = User(id="user-a", notification_token=None); self.user.save()
        self.other = User(id="user-b", notification_token=None); self.other.save()
        self.usage = Usage(user=self.user, reminders=2, video_reminders=2); self.usage.save()
        self.note = Note(id="note-a", user=self.user, has_notification=False); self.note.save()
        self.payload = {"noteId": "note-a", "title": "A useful idea", "content": "Use it today", "frequency": "daily", "reminderTime": "2027-01-01T08:00:00+01:00"}

    def call(self, name, *args, **kwargs): return self.service[name](*args, **kwargs)

    def test_first_save_consumes_exactly_one_reminder(self):
        reminder, created = self.call("save_reminder", self.user, self.payload)
        self.assertTrue(created); self.assertEqual(len(Reminder.rows), 1)
        self.assertEqual(self.usage.reminders, 1); self.assertTrue(self.note.has_notification)
        self.assertEqual(reminder.noteId, "note-a")

    def test_retries_and_edits_are_idempotent_even_with_no_quota_left(self):
        first, _ = self.call("save_reminder", self.user, self.payload)
        self.usage.reminders = 0
        changed = dict(self.payload, frequency="weekly", reminderTime="2027-01-02T09:00:00Z")
        second, created = self.call("save_reminder", self.user, changed)
        self.assertFalse(created); self.assertIs(first, second)
        self.assertEqual(len(Reminder.rows), 1); self.assertEqual(self.usage.reminders, 0)
        self.assertEqual(second.frequency, "weekly")

    def test_duplicate_old_records_are_repaired_without_another_charge(self):
        first, _ = self.call("save_reminder", self.user, self.payload)
        duplicate = Reminder(user=self.user, noteId="note-a"); duplicate.save()
        saved, created = self.call("save_reminder", self.user, self.payload)
        self.assertFalse(created); self.assertIs(saved, first)
        self.assertEqual(len(Reminder.rows), 1); self.assertEqual(self.usage.reminders, 1)

    def test_other_users_note_cannot_be_scheduled_or_deleted(self):
        for operation, arguments in [("save_reminder", [self.other, self.payload]), ("delete_reminder", [self.other, "note-a"]), ("get_reminder", [self.other, "note-a"])]:
            with self.assertRaises(self.service["ReminderError"]) as error: self.call(operation, *arguments)
            self.assertEqual(error.exception.status, 404)
        self.assertEqual(Reminder.rows, []); self.assertFalse(self.note.has_notification)

    def test_exhausted_quota_does_not_create_or_mark_a_note(self):
        self.usage.reminders = 0
        with self.assertRaises(self.service["ReminderError"]) as error: self.call("save_reminder", self.user, self.payload)
        self.assertEqual(error.exception.code, "UsageLimitReached")
        self.assertEqual(Reminder.rows, []); self.assertFalse(self.note.has_notification)

    def test_video_primary_key_is_canonical_and_old_video_id_is_supported(self):
        video = VideoNote(id="video-note-a", video_id="video-a", user=self.user, has_notification=False); video.save()
        saved, _ = self.call("save_reminder", self.user, dict(self.payload, noteId="video-a"), "video")
        self.assertEqual(saved.noteId, "video-note-a"); self.assertTrue(video.has_notification)
        self.assertEqual(self.usage.video_reminders, 1); self.assertEqual(self.usage.reminders, 2)
        self.assertIs(self.call("get_reminder", self.user, "video-note-a", "video"), saved)
        self.call("delete_reminder", self.user, "video-note-a", "video")
        self.assertFalse(video.has_notification); self.assertEqual(Reminder.rows, [])

    def test_delete_is_idempotent_and_deletes_all_old_duplicates(self):
        self.call("save_reminder", self.user, self.payload)
        Reminder(user=self.user, noteId="note-a").save()
        self.call("delete_reminder", self.user, "note-a")
        self.call("delete_reminder", self.user, "note-a")
        self.assertEqual(Reminder.rows, []); self.assertFalse(self.note.has_notification)

    def test_push_token_is_optional_but_error_strings_are_rejected(self):
        values = self.call("validate_payload", self.payload)
        self.assertIsNone(values["notification_token"])
        valid = dict(self.payload, notificationToken="ExponentPushToken[device-token]")
        self.call("save_reminder", self.user, valid)
        self.assertEqual(self.user.notification_token, valid["notificationToken"])
        with self.assertRaises(self.service["ReminderError"]): self.call("validate_payload", dict(self.payload, notificationToken="Error: Network request failed"))

    def test_time_must_include_timezone_and_fields_are_validated(self):
        for update in [{"reminderTime": "2027-01-01T08:00:00"}, {"reminderTime": "invalid"}, {"noteId": ""}, {"frequency": "hourly"}, {"content": ""}]:
            with self.assertRaises(self.service["ReminderError"]): self.call("validate_payload", dict(self.payload, **update))
        self.assertEqual(self.call("validate_payload", self.payload)["reminder_time"], "2027-01-01T08:00:00+01:00")


if __name__ == "__main__": unittest.main()
