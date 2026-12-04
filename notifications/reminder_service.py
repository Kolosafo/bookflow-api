"""Owned, idempotent reminder metadata; delivery is scheduled on the user's device."""
import re
from datetime import datetime

from django.db import transaction
from account.models import User, UserSubscriptionUsage
from account.subscription_storage import expire_verified_subscription
from books.models import Notes, VideoNotes
from .models import NoteNotification


class ReminderError(Exception):
    def __init__(self, message, status=400, code="InvalidReminder"):
        super().__init__(message)
        self.status = status
        self.code = code


def validate_payload(data):
    values = {}
    for key, maximum in (("noteId", 300), ("title", 1000), ("content", 10000)):
        value = data.get(key)
        if not isinstance(value, str) or not value.strip() or len(value) > maximum:
            raise ReminderError("A saved note, title and reminder content are required.")
        values[key] = value.strip()
    frequency = data.get("frequency")
    if frequency not in {"daily", "weekly", "monthly", "every-other-day"}:
        raise ReminderError("Choose a supported reminder frequency.")
    try:
        raw_time = data.get("reminderTime")
        if not isinstance(raw_time, str):
            raise ValueError()
        reminder_time = datetime.fromisoformat(raw_time.replace("Z", "+00:00"))
        if reminder_time.tzinfo is None or reminder_time.utcoffset() is None:
            raise ValueError()
    except (TypeError, ValueError):
        raise ReminderError("Reminder time must be an ISO date with a timezone.")
    token = data.get("notificationToken")
    if token and (not isinstance(token, str) or not re.fullmatch(r"(?:ExponentPushToken|ExpoPushToken)\[[^\]]+\]", token)):
        raise ReminderError("The notification token is invalid.")
    values.update(frequency=frequency, reminder_time=reminder_time.isoformat(), notification_token=token or None)
    return values


def owned_note(user, note_id, kind, lock=False):
    model = VideoNotes if kind == "video" else Notes
    objects = model.objects.select_for_update() if lock else model.objects
    note = objects.filter(id=note_id, user=user).first()
    # Old video clients sent video_id. Resolve it to an owned note once and store
    # its actual note primary key consistently for save/get/delete.
    if note is None and kind == "video":
        matches = objects.filter(video_id=note_id, user=user)
        if matches.count() > 1:
            raise ReminderError("Choose a specific saved video note.", 400, "AmbiguousVideoNote")
        note = matches.first()
    if note is None:
        raise ReminderError("This note was not found.", 404, "NoteNotFound")
    return note


def note_aliases(note, kind):
    # Migration 0016 canonicalizes legacy video_id rows before allowing many
    # notes per video. Never include source IDs here: a sibling note can share it.
    return [str(note.pk)]


def save_reminder(user, data, kind="book"):
    values = validate_payload(data)
    usage_type = "video_reminders" if kind == "video" else "reminders"
    with transaction.atomic():
        # Serialize this user's creates, updates and quota checks. This avoids
        # duplicate rows and double charges from concurrent taps/retries.
        User.objects.select_for_update().get(pk=user.pk)
        note = owned_note(user, values["noteId"], kind, lock=True)
        rows = NoteNotification.objects.filter(user=user, noteId__in=note_aliases(note, kind)).order_by("created_at", "id")
        record = rows.first()
        created = record is None
        usage = None
        if created:
            expire_verified_subscription(user)
            try:
                usage = UserSubscriptionUsage.objects.select_for_update().get(user=user)
            except UserSubscriptionUsage.DoesNotExist:
                raise ReminderError("No active subscription was found.", 403, "NoSubscription")
            if getattr(usage, usage_type) <= 0:
                raise ReminderError("You've reached your reminder limit.", 403, "UsageLimitReached")
            record = NoteNotification(user=user)
        record.noteId = str(note.pk)
        record.title = values["title"]
        record.content = values["content"]
        record.frequency = values["frequency"]
        record.reminder_time = values["reminder_time"]
        record.save()
        # Repair duplicates left by the previous all-fields get_or_create lookup.
        rows.exclude(pk=record.pk).delete()
        if not note.has_notification:
            note.has_notification = True
            note.save(update_fields=["has_notification"])
        if created:
            setattr(usage, usage_type, getattr(usage, usage_type) - 1)
            usage.save(update_fields=[usage_type])
        if values["notification_token"]:
            user.notification_token = values["notification_token"]
            user.save(update_fields=["notification_token"])
        return record, created


def delete_reminder(user, note_id, kind="book"):
    with transaction.atomic():
        User.objects.select_for_update().get(pk=user.pk)
        note = owned_note(user, note_id, kind, lock=True)
        NoteNotification.objects.filter(user=user, noteId__in=note_aliases(note, kind)).delete()
        if note.has_notification:
            note.has_notification = False
            note.save(update_fields=["has_notification"])


def get_reminder(user, note_id, kind="book"):
    note = owned_note(user, note_id, kind)
    record = NoteNotification.objects.filter(user=user, noteId__in=note_aliases(note, kind)).order_by("created_at", "id").first()
    if record is None:
        raise ReminderError("This reminder was not found.", 404, "ReminderNotFound")
    return record
