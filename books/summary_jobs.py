"""Owner-scoped durable summary requests and success-only quota accounting."""
import uuid
from datetime import timedelta
from django.conf import settings
from django.db import transaction
from django.db.models import Q, Case, When, Value, IntegerField
from django.utils import timezone
from account.models import User, UserSubscriptionUsage
from account.subscription_storage import expire_verified_subscription
from notifications.models import PushDevice
from .models import (BookAnalysisResponse, UserExtractedBooks, SummaryGeneration,
                     SummaryJob, SummaryRequestKey, SummaryNotificationDelivery,
                     SummaryWorkerHeartbeat)
from .summary_access import grant_summary_access
from .serializers import BookAnalysisResponseSerializer

ACTIVE = ("queued", "running")
MESSAGES = {
    "UsageLimitReached": "You've reached your summary limit.",
    "GenerationFailed": "We couldn't create this summary. You can try again.",
    "GenerationTimeout": "Summary generation timed out. You can try again.",
    "InvalidSummary": "We couldn't create a complete summary. You can try again.",
    "AccountUnavailable": "This account is unavailable.",
    "SummaryRemoved": "This summary was removed from your library.",
    "SummaryUnavailable": "This summary is unavailable. You can try again.",
}


class SummaryJobError(Exception):
    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code, self.status = code, status


def parse_uuid(value, field):
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        raise SummaryJobError("InvalidRequest", f"A valid {field} is required.")


def active_user(user):
    return user is not None and user.is_active and user.status == "activated"


def validate_metadata(data):
    values = {}
    for field in ("book_id", "title", "author"):
        value = data.get(field)
        if not isinstance(value, str) or not value.strip() or len(value) > 255:
            raise SummaryJobError("InvalidRequest", "A book ID, title and author are required.")
        values[field] = value.strip()
    image = data.get("img", "")
    if not isinstance(image, str) or len(image) > 500:
        raise SummaryJobError("InvalidRequest", "The book image is invalid.")
    values["img"] = image
    return values


def ensure_available():
    if not getattr(settings, "SUMMARY_JOBS_ENABLED", False):
        raise SummaryJobError("SummaryJobsUnavailable", "Background summaries are temporarily unavailable. Please try again shortly.", 503)


def ensure_worker():
    cutoff = timezone.now() - timedelta(seconds=300)
    if not SummaryWorkerHeartbeat.objects.filter(name="summary", last_seen_at__gte=cutoff).exists():
        raise SummaryJobError("SummaryWorkerUnavailable", "Summary generation is temporarily unavailable. Please try again shortly.", 503)


def owned_summary(user, book_id):
    if not UserExtractedBooks.objects.filter(user=user, book_id=book_id).exists():
        return None
    book = BookAnalysisResponse.objects.filter(book_id=book_id).first()
    return BookAnalysisResponseSerializer(book).data if book else None


def job_dto(job, include_summary=True, available_books=None):
    summary = owned_summary(job.user, job.generation.book_id) if job.status == "ready" and include_summary else None
    state, code = job.status, job.error_code
    accessible = summary is not None if include_summary else job.generation.book_id in (available_books or set())
    if state == "ready" and not accessible:
        state, code = "failed", "SummaryRemoved"
    if state in ACTIVE and job.generation.status == "running":
        state = "running"
    return {
        "id": str(job.pk), "book_id": job.generation.book_id,
        "title": job.title, "author": job.author, "img": job.img,
        "status": state, "summary": summary,
        "error_code": code, "message": MESSAGES.get(code, ""),
        "notify_when_ready": job.notify_when_ready,
        "created_at": job.created_at.isoformat(), "updated_at": job.updated_at.isoformat(),
    }


def get_job(user, job_id):
    record = SummaryJob.objects.select_related("generation", "user").filter(pk=job_id, user=user).first()
    if record is None:
        raise SummaryJobError("SummaryJobNotFound", "This summary request was not found.", 404)
    return record


def list_jobs(user):
    recent = timezone.now() - timedelta(days=7)
    return SummaryJob.objects.select_related("generation", "user").filter(user=user).filter(
        Q(status__in=ACTIVE) | Q(updated_at__gte=recent)
    ).order_by(Case(When(status__in=ACTIVE, then=Value(0)), default=Value(1), output_field=IntegerField()), "-updated_at")[:100]


def notification_device(user, data):
    enabled = data.get("notify_when_ready")
    if not isinstance(enabled, bool):
        raise SummaryJobError("InvalidRequest", "Choose whether to notify you when ready.")
    if not enabled:
        return None
    if not getattr(settings, "SUMMARY_PUSH_ENABLED", False):
        raise SummaryJobError("PushNotConfigured", "Completion notifications are not available yet. Your summary will still be saved.", 503)
    device_id = parse_uuid(data.get("device_id"), "device ID")
    device = PushDevice.objects.filter(pk=device_id, user=user, active=True).first()
    if device is None:
        raise SummaryJobError("PushDeviceNotFound", "Enable notifications on this device again.", 404)
    return device


def queue_completion(job, explicit=False):
    """Call in the same transaction as access grant / explicit notification opt-in."""
    if not job.notify_when_ready or job.status != "ready" or not job.device_id:
        return
    device = PushDevice.objects.filter(pk=job.device_id, user_id=job.user_id, active=True).first()
    if device is None:
        return
    delivery, created = SummaryNotificationDelivery.objects.get_or_create(
        job=job, device=device, completion_version=job.completion_version,
        defaults={"device_revision": device.revision},
    )
    if explicit and not created:
        # A fresh opt-in can restore a notification cancelled before transport
        # began, including token rotation for this same current owner. Never
        # replay a ticket, an in-flight attempt or an ambiguous previous send.
        SummaryNotificationDelivery.objects.filter(
            pk=delivery.pk, status__in=["pending", "cancelled", "failed"],
            attempts=0, ticket_id="", lease_token__isnull=True,
        ).update(status="pending", device_revision=device.revision, error_code="",
                 receipt_attempts=0, available_at=timezone.now(),
                 lease_expires_at=None, updated_at=timezone.now())


def _set_notification(job, data):
    device = notification_device(job.user, data)
    job.notify_when_ready = data["notify_when_ready"]
    job.device = device
    job.save(update_fields=["notify_when_ready", "device", "updated_at"])
    # Explicit disabling also cancels unsent work; an already accepted OS alert
    # cannot be recalled. Generic text and authenticated taps protect its content.
    pending = job.deliveries.filter(status__in=["pending", "sending"])
    if not job.notify_when_ready:
        pending.update(status="cancelled", lease_token=None, lease_expires_at=None)
    else:
        pending.exclude(device=device).update(status="cancelled", lease_token=None, lease_expires_at=None)
        queue_completion(job, explicit=True)


def patch_job(user, job_id, data):
    with transaction.atomic():
        current = User.objects.select_for_update().filter(pk=user.pk).first()
        if not active_user(current):
            raise SummaryJobError("AccountUnavailable", MESSAGES["AccountUnavailable"], 403)
        job = SummaryJob.objects.select_for_update().select_related("generation", "user").filter(pk=job_id, user=current).first()
        if job is None:
            raise SummaryJobError("SummaryJobNotFound", "This summary request was not found.", 404)
        _set_notification(job, data)
        return job


def _has_capacity(user, book_id):
    if UserExtractedBooks.objects.filter(user=user, book_id=book_id).exists():
        return True
    expire_verified_subscription(user)
    usage = UserSubscriptionUsage.objects.select_for_update().filter(user=user).first()
    owned = UserExtractedBooks.objects.filter(user=user).values_list("book_id", flat=True)
    reserved = SummaryJob.objects.filter(user=user, status__in=ACTIVE).exclude(generation__book_id__in=owned).count()
    return usage is not None and usage.summaries > reserved


def enqueue_summary(user, data, legacy=False):
    values = validate_metadata(data)
    key = parse_uuid(data.get("request_key"), "request key") if not legacy else None
    retry = data.get("retry", False)
    if not isinstance(retry, bool):
        raise SummaryJobError("InvalidRequest", "Retry must be true or false.")
    with transaction.atomic():
        current = User.objects.select_for_update().filter(pk=user.pk).first()
        if not active_user(current):
            raise SummaryJobError("AccountUnavailable", MESSAGES["AccountUnavailable"], 403)
        previous_key = SummaryRequestKey.objects.select_related("job__generation").filter(user=current, key=key).first() if key else None
        if previous_key and previous_key.job.generation.book_id != values["book_id"]:
            raise SummaryJobError("RequestKeyConflict", "This request key was already used for another book.", 409)
        job = SummaryJob.objects.select_for_update().select_related("generation", "user").filter(user=current, generation__book_id=values["book_id"]).first()
        already_owned = bool(owned_summary(current, values["book_id"])) if job else False
        if job and (job.status in ACTIVE or (job.status == "failed" and not retry and not already_owned) or (job.status == "ready" and already_owned)):
            if key:
                SummaryRequestKey.objects.get_or_create(user=current, key=key, defaults={"job": job})
            if "notify_when_ready" in data:
                _set_notification(job, data)
            return job
        cached = BookAnalysisResponse.objects.filter(book_id=values["book_id"]).exists()
        if not cached:
            ensure_available()
            ensure_worker()
        if not _has_capacity(current, values["book_id"]):
            raise SummaryJobError("UsageLimitReached", MESSAGES["UsageLimitReached"], 403)
        device = notification_device(current, data) if "notify_when_ready" in data else None
        generation, _ = SummaryGeneration.objects.get_or_create(book_id=values["book_id"], defaults={"title": values["title"], "author": values["author"], "status": "ready" if cached else "queued"})
        # Serialize shared generation resets, but never hold this lock for AI.
        generation = SummaryGeneration.objects.select_for_update().get(pk=generation.pk)
        if cached:
            generation.status = "ready"
            generation.lease_token = None
            generation.lease_expires_at = None
            generation.error_code = ""
            generation.save()
        elif generation.status in ("failed", "ready"):
            generation.status = "queued"
            generation.attempts = 0
            generation.error_code = ""
            generation.lease_token = None
            generation.lease_expires_at = None
            generation.available_at = timezone.now()
            generation.save()
        if job is None:
            job = SummaryJob.objects.create(user=current, generation=generation, title=generation.title, author=generation.author, img=values["img"])
        else:
            job.status, job.error_code = "queued", ""
            job.save(update_fields=["status", "error_code", "updated_at"])
        if "notify_when_ready" in data:
            job.notify_when_ready = data["notify_when_ready"]
            job.device = device
            job.save(update_fields=["notify_when_ready", "device", "updated_at"])
        if key:
            SummaryRequestKey.objects.get_or_create(user=current, key=key, defaults={"job": job})
        if cached:
            fulfill_job(job.pk)
            job.refresh_from_db()
        return job


def fulfill_job(job_id):
    """Finalize each owner independently; success, credit and outbox commit together."""
    owner_id = SummaryJob.objects.filter(pk=job_id).values_list("user_id", flat=True).first()
    if owner_id is None:
        return False
    with transaction.atomic():
        user = User.objects.select_for_update().filter(pk=owner_id).first()
        job = SummaryJob.objects.select_for_update().select_related("generation").filter(pk=job_id, user_id=owner_id).first()
        if job is None or job.status not in ACTIVE:
            return False
        if not active_user(user):
            job.status, job.error_code = "failed", "AccountUnavailable"
        elif job.generation.status == "failed":
            job.status, job.error_code = "failed", job.generation.error_code or "GenerationFailed"
        elif job.generation.status != "ready":
            return False
        elif not BookAnalysisResponse.objects.filter(book_id=job.generation.book_id).exists():
            job.status, job.error_code = "failed", "SummaryUnavailable"
        elif not grant_summary_access(user, job.generation.book_id, job.title, job.author, job.img):
            job.status, job.error_code = "failed", "UsageLimitReached"
        else:
            job.status, job.error_code = "ready", ""
            job.completion_version += 1
        job.save(update_fields=["status", "error_code", "completion_version", "updated_at"])
        queue_completion(job)
        return True


def remove_summary_job(user, book_id):
    """Deleting a library entry must not let outstanding work silently restore it."""
    jobs = SummaryJob.objects.filter(user=user, generation__book_id=book_id)
    SummaryNotificationDelivery.objects.filter(job__in=jobs, status__in=["pending", "sending"]).update(status="cancelled", lease_token=None, lease_expires_at=None)
    jobs.update(status="failed", error_code="SummaryRemoved", notify_when_ready=False, updated_at=timezone.now())
