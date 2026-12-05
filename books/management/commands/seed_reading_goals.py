"""Create screenshot data only in an explicitly local SQLite development DB."""
from datetime import datetime, timedelta

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from account.models import User
from books.models import BookCompletion, ReadingGoal, UserExtractedBooks
from books.reading_goals import GoalError, local_year, local_zone, valid_year

DEMO_BOOKS = [
    ("reading-goals-demo-atomic-habits", "Atomic Habits", "James Clear"),
    ("reading-goals-demo-deep-work", "Deep Work", "Cal Newport"),
    ("reading-goals-demo-psychology-of-money", "The Psychology of Money", "Morgan Housel"),
]


class Command(BaseCommand):
    help = "Seed a local demo account's goal (12 books, 3 finished); refuses production."

    def add_arguments(self, parser):
        parser.add_argument("--user-email", required=True)
        parser.add_argument("--year", type=int)
        parser.add_argument("--timezone", default="Africa/Lagos")

    def handle(self, *args, **options):
        database = settings.DATABASES["default"]
        if not settings.DEBUG or database.get("ENGINE") != "django.db.backends.sqlite3":
            raise CommandError("Demo data requires DEBUG=True and a local SQLite database.")
        # SQLite URI files can name remote mounts; this command accepts plain
        # local paths only, never network DB configurations or URI connections.
        if database.get("HOST") or str(database.get("NAME", "")).startswith("file:"):
            raise CommandError("Demo data requires a plain local SQLite file.")
        try:
            zone = local_zone(options["timezone"])
            year = valid_year(options["year"] if options["year"] is not None else local_year(zone), zone)
        except GoalError as error:
            raise CommandError(str(error))
        user = User.objects.filter(email=options["user_email"]).first()
        if user is None:
            raise CommandError("Create a dedicated local demo account with this email first.")
        ids = [book[0] for book in DEMO_BOOKS]
        with transaction.atomic():
            User.objects.select_for_update().get(pk=user.pk)
            if BookCompletion.objects.filter(user=user, goal_year=year).exclude(book_id__in=ids).exists():
                raise CommandError("Use a dedicated demo account; this year already contains real completions.")
            ReadingGoal.objects.update_or_create(user=user, year=year,
                defaults={"target_count": 12, "milestones_reached": [25]})
            now = timezone.now().astimezone(zone)
            end = now if now.year == year else datetime(year, 12, 31, 12, tzinfo=zone)
            start = datetime(year, 1, 1, tzinfo=zone)
            for index, (book_id, title, author) in enumerate(DEMO_BOOKS):
                UserExtractedBooks.objects.update_or_create(user=user, book_id=book_id,
                    defaults={"book_title": title, "book_author": author})
                BookCompletion.objects.update_or_create(user=user, book_id=book_id, goal_year=year,
                    defaults={"book_title": title, "book_author": author,
                              "completed_at": max(start, end - timedelta(days=index * 7))})
        self.stdout.write(self.style.SUCCESS(f"Local demo ready: {year}, 3 of 12 books (25%)."))
