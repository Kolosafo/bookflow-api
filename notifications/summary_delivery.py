"""Bounded Expo outbox transport. Tickets are acceptance, not device delivery proof."""
import os
import uuid
from datetime import timedelta
import requests
from django.conf import settings
from django.db import transaction
from django.db.models import Q, F
from django.utils import timezone
from books.models import SummaryNotificationDelivery, UserExtractedBooks
from books.summary_worker import locked
from .models import PushDevice

SEND_URL = "https://exp.host/--/api/v2/push/send"
RECEIPT_URL = "https://exp.host/--/api/v2/push/getReceipts"
MAX_SEND_ATTEMPTS = 4
MAX_RECEIPT_ATTEMPTS = 8
HTTP_TIMEOUT = (3.05, 10)
TERMINAL = {"DeviceNotRegistered", "InvalidCredentials", "MismatchSenderId", "MessageTooBig", "InvalidPushToken"}


def eligible(record):
    job, device = record.job, record.device
    return (job.status == "ready" and job.notify_when_ready and job.device_id == device.pk
            and job.completion_version == record.completion_version
            and device.active and device.user_id == job.user_id and device.revision == record.device_revision
            and job.user.is_active and job.user.status == "activated"
            and UserExtractedBooks.objects.filter(user_id=job.user_id, book_id=job.generation.book_id).exists())


def claim_delivery(now=None):
    if not getattr(settings, "SUMMARY_PUSH_ENABLED", False):
        return None
    now = now or timezone.now()
    with transaction.atomic():
        record = locked(SummaryNotificationDelivery.objects.filter(available_at__lte=now).filter(
            Q(status__in=["pending", "receipt"]) | Q(status="sending", lease_expires_at__lte=now)
        ).order_by("available_at", "pk")).first()
        if record is None:
            return None
        # Read fresh ownership/permission immediately before each attempt.
        record = SummaryNotificationDelivery.objects.select_related("job__user", "job__generation", "device").get(pk=record.pk)
        if not eligible(record):
            record.status, record.error_code = "cancelled", "RecipientUnavailable"
            record.lease_token = record.lease_expires_at = None
            record.save()
            return None
        receipt = bool(record.ticket_id)
        attempts = record.receipt_attempts if receipt else record.attempts
        maximum = MAX_RECEIPT_ATTEMPTS if receipt else MAX_SEND_ATTEMPTS
        if attempts >= maximum or (receipt and record.created_at < now - timedelta(hours=24)):
            record.status, record.error_code = "failed", "DeliveryAttemptsExceeded"
            record.lease_token = record.lease_expires_at = None
            record.save()
            return None
        record.status = "sending"
        record.lease_token = uuid.uuid4()
        record.lease_expires_at = now + timedelta(seconds=60)
        if receipt:
            record.receipt_attempts += 1
        else:
            record.attempts += 1
        record.save()
        return record


def finish_delivery(record_id, token, outcome, code="", ticket="", now=None):
    now = now or timezone.now()
    invalid_device = None
    with transaction.atomic():
        # Related rows are read for eligibility, but must not be locked here:
        # API writes acquire User -> Job/Device -> Delivery in that order.
        record = SummaryNotificationDelivery.objects.select_for_update(of=("self",)).select_related("job__user", "job__generation", "device").filter(pk=record_id).first()
        if record is None or record.status != "sending" or record.lease_token != token or record.lease_expires_at <= now:
            return False
        if not eligible(record):
            outcome, code = "cancelled", "RecipientUnavailable"
        if code == "DeviceNotRegistered":
            invalid_device = (record.device_id, record.device_revision, record.job.user_id)
        record.error_code = code
        if outcome == "ticket":
            record.ticket_id, record.status = ticket, "receipt"
            record.available_at = now + timedelta(minutes=15)
        elif outcome == "retry":
            attempts = record.receipt_attempts if record.ticket_id else record.attempts
            maximum = MAX_RECEIPT_ATTEMPTS if record.ticket_id else MAX_SEND_ATTEMPTS
            record.status = ("receipt" if record.ticket_id else "pending") if attempts < maximum else "failed"
            record.available_at = now + timedelta(seconds=min(1800, 30 * (2 ** min(attempts, 6))))
        else:
            record.status = outcome
        record.lease_token = record.lease_expires_at = None
        record.save()
        if invalid_device:
            device_id, revision, owner_id = invalid_device
            # Registering/restoring a token may lock Device then cascade into
            # Delivery. Deactivate only after this Delivery lock is released.
            # A token rotation/account rebind in between is protected by the
            # revision + owner condition, including outer transaction commits.
            def deactivate_invalid_device():
                PushDevice.objects.filter(pk=device_id, revision=revision,
                                          user_id=owner_id, active=True).update(
                    active=False, revision=F("revision") + 1, updated_at=timezone.now())
            transaction.on_commit(deactivate_invalid_device)
    return True


def send_once(post=None):
    record = claim_delivery()
    if record is None:
        return False
    receipt = bool(record.ticket_id)
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    access = os.environ.get("EXPO_ACCESS_TOKEN", "").strip()
    if access:
        headers["Authorization"] = "Bearer " + access
    payload = {"ids": [record.ticket_id]} if receipt else {
        "to": record.device.expo_push_token, "title": "BookFlow", "body": "Your summary is ready. Open BookFlow to read it.",
        "sound": "default", "channelId": "bookflow-summary-ready",
        "data": {"type": "summary_ready", "job_id": str(record.job_id), "book_id": record.job.generation.book_id},
    }
    try:
        response = (post or requests.post)(RECEIPT_URL if receipt else SEND_URL, json=payload, headers=headers, timeout=HTTP_TIMEOUT)
        if response.status_code == 429 or response.status_code >= 500:
            finish_delivery(record.pk, record.lease_token, "retry", "PushServiceUnavailable")
        elif response.status_code >= 400:
            finish_delivery(record.pk, record.lease_token, "failed", "PushConfigurationError")
        else:
            body = response.json()
            data = body.get("data") if isinstance(body, dict) else None
            result = data.get(record.ticket_id) if receipt and isinstance(data, dict) else (data[0] if isinstance(data, list) and data else data)
            if receipt and result is None:
                finish_delivery(record.pk, record.lease_token, "retry", "ReceiptPending")
            elif not isinstance(result, dict):
                finish_delivery(record.pk, record.lease_token, "retry", "InvalidPushResponse")
            elif result.get("status") == "ok":
                if receipt:
                    finish_delivery(record.pk, record.lease_token, "delivered")
                elif isinstance(result.get("id"), str) and 0 < len(result["id"]) <= 200:
                    finish_delivery(record.pk, record.lease_token, "ticket", ticket=result["id"])
                else:
                    finish_delivery(record.pk, record.lease_token, "retry", "InvalidPushResponse")
            else:
                details = result.get("details")
                code = details.get("error") if isinstance(details, dict) else None
                if code in TERMINAL:
                    finish_delivery(record.pk, record.lease_token, "failed", code)
                elif code == "MessageRateExceeded":
                    finish_delivery(record.pk, record.lease_token, "retry", code)
                else:
                    finish_delivery(record.pk, record.lease_token, "failed", "PushRejected")
    except (requests.RequestException, ValueError, TypeError, KeyError):
        finish_delivery(record.pk, record.lease_token, "retry", "PushServiceUnavailable")
    return True
