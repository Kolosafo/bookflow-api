import time
from django.core.management.base import BaseCommand
from django.db import close_old_connections
from books.summary_worker import heartbeat, reconcile_jobs, run_generation_once
from notifications.summary_delivery import send_once


class Command(BaseCommand):
    help = "Run the durable summary database queue and completion notification outbox."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Process at most one generation and one delivery, then exit.")

    def handle(self, *args, **options):
        try:
            while True:
                close_old_connections()
                heartbeat()
                reconcile_jobs()
                worked = run_generation_once()
                reconcile_jobs()
                heartbeat()
                notified = send_once()
                if options["once"]:
                    break
                if not worked and not notified:
                    time.sleep(2)
        except KeyboardInterrupt:
            pass
        finally:
            close_old_connections()
