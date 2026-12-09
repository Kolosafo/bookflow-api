"""Durable summary work. User records cascade; shared public-book analyses do not."""
import uuid
from django.db import models
from django.utils import timezone
from django.conf import settings


class SummaryWorkerHeartbeat(models.Model):
    name = models.CharField(max_length=32, primary_key=True, default="summary")
    last_seen_at = models.DateTimeField(default=timezone.now)


class SummaryGeneration(models.Model):
    book_id = models.CharField(max_length=255, unique=True)
    title = models.CharField(max_length=255)
    author = models.CharField(max_length=255)
    status = models.CharField(max_length=16, default="queued", db_index=True)
    attempts = models.PositiveIntegerField(default=0)
    lease_token = models.UUIDField(null=True, editable=False)
    lease_expires_at = models.DateTimeField(null=True)
    available_at = models.DateTimeField(default=timezone.now, db_index=True)
    error_code = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)


class SummaryJob(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="summary_jobs")
    generation = models.ForeignKey(SummaryGeneration, on_delete=models.CASCADE, related_name="jobs")
    title = models.CharField(max_length=255)
    author = models.CharField(max_length=255)
    img = models.CharField(max_length=500, blank=True)
    status = models.CharField(max_length=16, default="queued", db_index=True)
    error_code = models.CharField(max_length=64, blank=True)
    notify_when_ready = models.BooleanField(default=False)
    device = models.ForeignKey("notifications.PushDevice", on_delete=models.SET_NULL, null=True, blank=True)
    completion_version = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "generation"], name="unique_user_summary_job")]


class SummaryRequestKey(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    key = models.UUIDField()
    job = models.ForeignKey(SummaryJob, on_delete=models.CASCADE, related_name="request_keys")

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "key"], name="unique_user_summary_request_key")]


class SummaryNotificationDelivery(models.Model):
    """Transactional outbox; transport may deliver twice after an ambiguous retry."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    job = models.ForeignKey(SummaryJob, on_delete=models.CASCADE, related_name="deliveries")
    device = models.ForeignKey("notifications.PushDevice", on_delete=models.CASCADE)
    device_revision = models.PositiveIntegerField()
    completion_version = models.PositiveIntegerField()
    status = models.CharField(max_length=16, default="pending", db_index=True)
    attempts = models.PositiveIntegerField(default=0)
    receipt_attempts = models.PositiveIntegerField(default=0)
    ticket_id = models.CharField(max_length=200, blank=True)
    available_at = models.DateTimeField(default=timezone.now, db_index=True)
    lease_token = models.UUIDField(null=True, editable=False)
    lease_expires_at = models.DateTimeField(null=True)
    error_code = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["job", "device", "completion_version"], name="unique_summary_completion_delivery")]
