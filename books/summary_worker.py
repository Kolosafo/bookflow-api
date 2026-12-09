"""Database queue with fenced leases; no network call runs under a DB transaction."""
import json
import uuid
import os
import subprocess
import sys
from pathlib import Path
from datetime import timedelta
from django.db import transaction, connection
from django.db.models import Q
from django.utils import timezone
from .models import SummaryGeneration, SummaryJob, SummaryWorkerHeartbeat, BookAnalysisResponse
from .save_summary import save_book_analysis
from .summary_jobs import ACTIVE, fulfill_job

MAX_GENERATION_ATTEMPTS = 3
GENERATION_LEASE_SECONDS = 300
PROVIDER_WALL_TIMEOUT_SECONDS = 210


class SummaryProviderTimeout(Exception):
    pass


def bounded_provider(title, author):
    env = dict(os.environ, BOOKFLOW_SUMMARY_PROVIDER_CHILD="1")
    try:
        result = subprocess.run(
            [sys.executable, "-m", "books.summary_provider"],
            input=json.dumps({"title": title, "author": author}), text=True,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=PROVIDER_WALL_TIMEOUT_SECONDS, check=False, env=env,
            cwd=str(Path(__file__).resolve().parents[1]),
        )
    except subprocess.TimeoutExpired:
        # subprocess.run kills and waits for the child on timeout.
        raise SummaryProviderTimeout() from None
    if result.returncode != 0 or len(result.stdout) > 2_100_000:
        raise RuntimeError("Summary provider failed")
    try:
        body = json.loads(result.stdout)
    except ValueError:
        raise RuntimeError("Summary provider failed") from None
    if not isinstance(body, dict) or body.get("ok") is not True:
        raise RuntimeError("Summary provider failed")
    return body.get("summary")


def heartbeat():
    SummaryWorkerHeartbeat.objects.update_or_create(name="summary", defaults={"last_seen_at": timezone.now()})


def locked(query):
    return query.select_for_update(skip_locked=True) if connection.features.has_select_for_update_skip_locked else query.select_for_update()


def claim_generation(now=None):
    now = now or timezone.now()
    pending = SummaryJob.objects.filter(status__in=ACTIVE, user__is_active=True, user__status="activated").values("generation_id")
    with transaction.atomic():
        record = locked(SummaryGeneration.objects.filter(pk__in=pending).filter(
            Q(status="queued", available_at__lte=now) | Q(status="running", lease_expires_at__lte=now)
        ).order_by("available_at", "pk")).first()
        if record is None:
            return None
        if record.attempts >= MAX_GENERATION_ATTEMPTS:
            record.status, record.error_code = "failed", "GenerationTimeout"
            record.lease_token = record.lease_expires_at = None
            record.save()
            return None
        record.status, record.error_code = "running", ""
        record.attempts += 1
        record.lease_token = uuid.uuid4()
        record.lease_expires_at = now + timedelta(seconds=GENERATION_LEASE_SECONDS)
        record.save()
        return record


def valid_lease(record, token, now):
    return record is not None and record.status == "running" and record.lease_token == token and record.lease_expires_at is not None and record.lease_expires_at > now


def validate_summary(raw):
    from .summary_response_format import BookAnalysisResponse as SummarySchema
    if not isinstance(raw, str) or not raw or len(raw) > 2_000_000:
        raise ValueError("Invalid summary")
    parsed = json.loads(raw)
    # Validate the full persisted schema before allocating any child rows.
    SummarySchema.model_validate(parsed)
    page = parsed.get("one_page_summary", {})
    if not isinstance(page.get("core_message"), str) or not page["core_message"].strip():
        raise ValueError("Empty summary")
    return parsed


def complete_generation(generation_id, token, parsed, now=None):
    now = now or timezone.now()
    with transaction.atomic():
        record = SummaryGeneration.objects.select_for_update().filter(pk=generation_id).first()
        if not valid_lease(record, token, now):
            return False
        if not BookAnalysisResponse.objects.filter(book_id=record.book_id).exists():
            # Legacy saver catches its exception. Detect failure inside the same
            # transaction, so partial child records cannot survive a failed save.
            save_book_analysis(parsed, record.title, record.author, record.book_id, raise_errors=True)
            if not BookAnalysisResponse.objects.filter(book_id=record.book_id).exists():
                raise ValueError("Summary persistence failed")
        record.status, record.error_code = "ready", ""
        record.lease_token = record.lease_expires_at = None
        record.save()
        return True


def fail_generation(generation_id, token, code="GenerationFailed", now=None):
    now = now or timezone.now()
    with transaction.atomic():
        record = SummaryGeneration.objects.select_for_update().filter(pk=generation_id).first()
        if not valid_lease(record, token, now):
            return False
        record.error_code = code
        record.status = "failed" if record.attempts >= MAX_GENERATION_ATTEMPTS or code == "InvalidSummary" else "queued"
        record.available_at = now + timedelta(seconds=min(300, 15 * (2 ** (record.attempts - 1))))
        record.lease_token = record.lease_expires_at = None
        record.save()
        return True


def reconcile_jobs(limit=100):
    # Account state can change while queued. This also releases reservations for
    # disabled accounts without depending on generation ever being claimed.
    ids = SummaryJob.objects.filter(status__in=ACTIVE).filter(
        Q(generation__status__in=["ready", "failed"]) | Q(user__is_active=False) | ~Q(user__status="activated")
    ).values_list("pk", flat=True)[:limit]
    return sum(bool(fulfill_job(job_id)) for job_id in list(ids))


def run_generation_once(generate=None):
    record = claim_generation()
    if record is None:
        return False
    # Cached analyses from a legacy request / previous interrupted completion
    # are reused without another provider call.
    if BookAnalysisResponse.objects.filter(book_id=record.book_id).exists():
        complete_generation(record.pk, record.lease_token, None)
        return True
    if generate is None:
        generate = bounded_provider
    try:
        parsed = validate_summary(generate(record.title, record.author))
    except (ValueError, TypeError, KeyError):
        fail_generation(record.pk, record.lease_token, "InvalidSummary")
    except Exception as error:
        # Never persist/return raw SDK messages, request payloads or credentials.
        code = "GenerationTimeout" if "timeout" in type(error).__name__.lower() else "GenerationFailed"
        fail_generation(record.pk, record.lease_token, code)
    else:
        try:
            complete_generation(record.pk, record.lease_token, parsed)
        except Exception:
            fail_generation(record.pk, record.lease_token, "GenerationFailed")
    return True
