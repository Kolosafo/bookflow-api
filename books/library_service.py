"""Owned library writes with retry-safe note allowance accounting."""
from django.db import transaction
from account.models import User, UserSubscriptionUsage
from account.subscription_storage import expire_verified_subscription
from .models import BookmarkBook, Notes, VideoNotes


class LibraryError(Exception):
    def __init__(self, message, status=400, code="InvalidNote"):
        super().__init__(message)
        self.status = status
        self.code = code


def text_field(data, name, maximum, required=True):
    value = data.get(name, "")
    if not isinstance(value, str) or len(value) > maximum or (required and not value.strip()):
        raise LibraryError("The book or note details are missing or invalid.")
    return value.strip()


def save_bookmark(user, data):
    book_id = text_field(data, "book_id", 255)
    defaults = {
        "book_title": text_field(data, "book_title", 255),
        "book_author": text_field(data, "book_author", 255, required=False),
        "book_img": text_field(data, "book_img", 500, required=False),
    }
    with transaction.atomic():
        User.objects.select_for_update().get(pk=user.pk)
        return BookmarkBook.objects.update_or_create(user=user, book_id=book_id, defaults=defaults)


def save_library_note(user, data, kind="book"):
    video = kind == "video"
    source = "video" if video else "book"
    model = VideoNotes if video else Notes
    source_id = text_field(data, source + "_id", 255)
    source_title = text_field(data, source + "_title", 255)
    content = text_field(data, "content", 10000)
    title = text_field(data, "title", 255, required=False) or "Saved insight"
    note_type = text_field(data, "note_type", 255, required=False) or "note"
    lookup = {"user": user, source + "_id": source_id, "content": content, "title": title, "note_type": note_type}
    defaults = {source + "_title": source_title}
    if not video:
        defaults["book_author"] = text_field(data, "book_author", 255, required=False)
    usage_type = "video_notes" if video else "notes"
    with transaction.atomic():
        User.objects.select_for_update().get(pk=user.pk)
        existing = model.objects.filter(**lookup).first()
        if existing is not None:
            return existing, False
        expire_verified_subscription(user)
        usage = UserSubscriptionUsage.objects.select_for_update().filter(user=user).first()
        if usage is None:
            raise LibraryError("No active subscription was found.", 403, "NoSubscription")
        if getattr(usage, usage_type) <= 0:
            raise LibraryError("You've reached your notes limit.", 403, "UsageLimitReached")
        note = model.objects.create(**lookup, **defaults)
        setattr(usage, usage_type, getattr(usage, usage_type) - 1)
        usage.save(update_fields=[usage_type])
        return note, True
