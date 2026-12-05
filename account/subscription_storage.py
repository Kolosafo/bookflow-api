"""Persist only provider-verified billing periods and make retries idempotent."""
from django.db import transaction
from django.utils import timezone
from .models import SubscribeInApp, User
from .subscription_verification import VerificationError, parse_date
from .utils import generate_id


@transaction.atomic
def apply_verified_subscription(user_id, verified):
    from .subscription_utils import update_all_usage_for_plan
    if verified.expires_at <= timezone.now():
        raise VerificationError("This subscription has expired.")
    user = User.objects.select_for_update().get(id=user_id)
    if verified.customer_id != str(user.id):
        raise VerificationError("This purchase belongs to another account.", 403)
    latest = SubscribeInApp.objects.filter(user=user, status="server_verified").order_by("-created_at").first()
    if latest and isinstance(latest.data, dict):
        if (parse_date(latest.data.get("purchased_at")) > verified.purchased_at
                and parse_date(latest.data.get("expires_at")) > timezone.now()):
            raise VerificationError("A newer subscription is already active on this account.", 409)
    record, created = SubscribeInApp.objects.get_or_create(
        user=user, transactionRef=verified.reference,
        defaults={"id": generate_id(), "productId": verified.product_id,
                  "status": "server_verified", "amount": verified.amount,
                  "data": verified.audit_data()},
    )
    if not created:
        # Grace extensions can change the end date without creating a new period.
        record.data = verified.audit_data()
        record.status = "server_verified"
        record.save(update_fields=["data", "status"])
    user.subscription = verified.plan
    user.date_subscribed = verified.purchased_at.date()
    user.date_subscription_ends = verified.expires_at.date()
    user.free_trail = False
    user.save(update_fields=["subscription", "date_subscribed", "date_subscription_ends", "free_trail"])
    # A login, restore, app foreground, or duplicate network retry is never a refill.
    if created:
        update_all_usage_for_plan(user, verified.plan)
    return user


@transaction.atomic
def expire_verified_subscription(user):
    from .subscription_utils import update_all_usage_for_plan
    locked = User.objects.select_for_update().get(id=user.id)
    record = SubscribeInApp.objects.filter(user=locked, status="server_verified").order_by("-created_at").first()
    if not record or not isinstance(record.data, dict):
        return
    verified = record.data
    # Do not revoke a separate/newer membership acquired through another provider.
    if locked.subscription != verified.get("plan") or locked.date_subscribed != parse_date(verified.get("purchased_at")).date():
        return
    if parse_date(verified.get("expires_at")) <= timezone.now():
        locked.subscription = "free"
        locked.date_subscription_ends = None
        locked.save(update_fields=["subscription", "date_subscription_ends"])
        update_all_usage_for_plan(locked, "free")
        user.subscription = "free"
        user.date_subscription_ends = None
