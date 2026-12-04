"""Charge a summary once, only after the summary is available."""
from django.db import transaction
from account.models import User, UserSubscriptionUsage
from account.subscription_storage import expire_verified_subscription
from .models import UserExtractedBooks


def can_summarize(user, book_id):
    if UserExtractedBooks.objects.filter(user=user, book_id=book_id).exists():
        return True
    expire_verified_subscription(user)
    usage = UserSubscriptionUsage.objects.filter(user=user).first()
    return usage is not None and usage.summaries > 0


def grant_summary_access(user, book_id, title, author, image):
    with transaction.atomic():
        # Lock one user row so simultaneous requests for this user cannot
        # double-charge the same book or overdraw their remaining allowance.
        User.objects.select_for_update().get(pk=user.pk)
        if UserExtractedBooks.objects.filter(user=user, book_id=book_id).exists():
            return True
        expire_verified_subscription(user)
        usage = UserSubscriptionUsage.objects.select_for_update().filter(user=user).first()
        if usage is None or usage.summaries <= 0:
            return False
        UserExtractedBooks.objects.create(user=user, book_id=book_id, book_title=title, book_author=author, book_img=image)
        usage.summaries -= 1
        usage.save(update_fields=["summaries"])
        return True
