"""Reading goals: user-local calendar years and retry-safe owned writes."""
import calendar
import math
from datetime import timedelta, timezone as datetime_timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.db import transaction
from django.db.models import Count
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from account.models import User
from .models import BookCompletion, ReadingGoal, ReadingGoalProfile, UserExtractedBooks

MILESTONES = (25, 50, 75, 100)


class GoalError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def local_zone(value):
    if not isinstance(value, str) or not value or len(value) > 100:
        raise GoalError("Send your IANA time zone, such as Africa/Lagos.")
    try:
        return ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        raise GoalError("Choose a valid IANA time zone.")


def local_year(zone, now=None):
    return (now or timezone.now()).astimezone(zone).year


def valid_year(value, zone):
    if isinstance(value, bool):
        raise GoalError("Choose a valid goal year.")
    try:
        year = int(value)
    except (TypeError, ValueError, OverflowError):
        raise GoalError("Choose a valid goal year.")
    if str(year) != str(value) or not 1900 <= year <= local_year(zone):
        raise GoalError("Choose this year or a past year.")
    return year


def progress(target, completed, local_date):
    if target is None:
        return {"percent": 0, "expected_by_today": 0, "pace_status": "none", "books_behind": 0}
    days = 366 if calendar.isleap(local_date.year) else 365
    expected = target * local_date.timetuple().tm_yday / days
    behind = max(0, math.ceil(expected - completed))
    return {
        "percent": min(100, math.floor(completed * 100 / target)),
        "expected_by_today": round(expected, 4),
        "pace_status": "reached" if completed >= target else "behind" if behind else "on_track",
        "books_behind": behind,
    }


def completion_data(row):
    return {"id": str(row.pk), "book_id": row.book_id, "book_title": row.book_title,
            "book_author": row.book_author, "goal_year": row.goal_year,
            "completed_at": row.completed_at.astimezone(datetime_timezone.utc).isoformat()}


def goal_history(user, year):
    counts = dict(BookCompletion.objects.filter(user=user, goal_year__lt=year)
                  .values("goal_year").annotate(total=Count("id")).values_list("goal_year", "total"))
    return [{"year": goal.year, "target_count": goal.target_count,
             "completed": counts.get(goal.year, 0),
             "percent": min(100, math.floor(counts.get(goal.year, 0) * 100 / goal.target_count))}
            for goal in ReadingGoal.objects.filter(user=user, year__lt=year).order_by("-year")]


def goal_snapshot(user, zone, year=None, now=None):
    now = now or timezone.now()
    year = local_year(zone, now) if year is None else year
    goal = ReadingGoal.objects.filter(user=user, year=year).first()
    rows = list(BookCompletion.objects.filter(user=user, goal_year=year))
    history = goal_history(user, year)
    date = now.astimezone(zone).date()
    # A historical goal's final pace is measured at the end of its year.
    if date.year != year:
        date = date.replace(year=year, month=12, day=31)
    target = goal.target_count if goal else None
    return {
        "year": year, "target_count": target, "completed": len(rows),
        **progress(target, len(rows), date),
        "milestones_reached": sorted(goal.milestones_reached) if goal else [],
        "new_milestones": [],
        "suggested_target": history[0]["target_count"] if history else 12,
        "previous_goal": history[0] if history else None,
        "completions": [completion_data(row) for row in rows], "history": history,
    }


def claim_milestones(user, year):
    goal = ReadingGoal.objects.filter(user=user, year=year).first()
    if goal is None:
        return []
    completed = BookCompletion.objects.filter(user=user, goal_year=year).count()
    reached = [mark for mark in MILESTONES if completed * 100 >= goal.target_count * mark]
    new = [mark for mark in reached if mark not in goal.milestones_reached]
    if new:
        goal.milestones_reached = sorted(set(goal.milestones_reached + new))
        goal.save(update_fields=["milestones_reached", "updated_at"])
    return new


def event_target(user, year):
    return ReadingGoal.objects.filter(user=user, year=year).values_list("target_count", flat=True).first()


def set_goal(user, data):
    zone = local_zone(data.get("timezone"))
    year = valid_year(data.get("year"), zone)
    target = data.get("target_count")
    if isinstance(target, bool) or not isinstance(target, int) or not 1 <= target <= 365:
        raise GoalError("Choose a goal from 1 to 365 books.")
    with transaction.atomic():
        User.objects.select_for_update().get(pk=user.pk)
        goal = ReadingGoal.objects.filter(user=user, year=year).first()
        old_target = goal.target_count if goal else None
        created = goal is None
        if created:
            goal = ReadingGoal.objects.create(user=user, year=year, target_count=target)
        else:
            goal.target_count = target
            goal.save(update_fields=["target_count", "updated_at"])
        new = claim_milestones(user, year)
        return {**goal_snapshot(user, zone), "new_milestones": new, "event_year": year, "event_target_count": target,
                "goal_created": created, "old_target_count": old_target,
                "first_completion": False, "completion_created": False}


def finished_at(value):
    if not isinstance(value, str):
        raise GoalError("Send the time this book was finished.")
    try:
        instant = parse_datetime(value)
    except (TypeError, ValueError, OverflowError):
        instant = None
    if instant is None or timezone.is_naive(instant) or instant.year < 1900 or instant > timezone.now() + timedelta(minutes=5):
        raise GoalError("Send a valid finished time with a UTC offset.")
    return instant


def finish_book(user, data):
    zone = local_zone(data.get("timezone"))
    instant = finished_at(data.get("completed_at"))
    year = instant.astimezone(zone).year
    valid_year(year, zone)
    book_id = data.get("book_id")
    if not isinstance(book_id, str) or not book_id.strip() or len(book_id) > 255:
        raise GoalError("Choose a valid book.")
    with transaction.atomic():
        User.objects.select_for_update().get(pk=user.pk)
        existing = BookCompletion.objects.filter(user=user, book_id=book_id, goal_year=year).first()
        created = existing is None
        if created:
            # Only books in this reader's owned summary library can be finished.
            # Never take metadata from another reader's records.
            source = UserExtractedBooks.objects.filter(user=user, book_id=book_id).first()
            if source is None:
                raise GoalError("Open this book's summary before marking it as finished.", 404)
            BookCompletion.objects.create(user=user, book_id=book_id, goal_year=year,
                                          completed_at=instant, book_title=source.book_title,
                                          book_author=source.book_author)
        profile, _ = ReadingGoalProfile.objects.get_or_create(user=user)
        first = created and profile.first_finished_at is None
        if first:
            profile.first_finished_at = instant
            profile.save(update_fields=["first_finished_at"])
        new = claim_milestones(user, year) if created else []
        return {**goal_snapshot(user, zone), "new_milestones": new, "event_year": year, "event_target_count": event_target(user, year),
                "first_completion": first, "completion_created": created}


def unfinish_book(user, book_id, data):
    zone = local_zone(data.get("timezone"))
    year = valid_year(data.get("goal_year"), zone)
    with transaction.atomic():
        User.objects.select_for_update().get(pk=user.pk)
        deleted, _ = BookCompletion.objects.filter(user=user, book_id=book_id, goal_year=year).delete()
        return {**goal_snapshot(user, zone), "event_year": year, "event_target_count": event_target(user, year), "completion_deleted": bool(deleted),
                "first_completion": False, "completion_created": False}
