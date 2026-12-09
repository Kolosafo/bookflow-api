from django.apps import AppConfig
import logging

logger = logging.getLogger(__name__)


class BooksConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "books"

    def ready(self):
        """
        Initialize the background scheduler when Django starts.
        This scheduler handles one-off async tasks like book summary generation.
        """
        # Only start the scheduler if this is not a management command
        # and not during migrations
        import sys
        import os

        # Retention preview/apply must not start unrelated DB-backed jobs.
        if ('migrate' not in sys.argv and 'collectstatic' not in sys.argv
                and 'scheduler' not in sys.argv and 'purge_support_retention' not in sys.argv
                and 'run_summary_worker' not in sys.argv
                and os.environ.get('BOOKFLOW_SUMMARY_PROVIDER_CHILD') != '1'):
            try:
                from .scheduler import scheduler

                # Only start if not already running
                if not scheduler.running:
                    scheduler.start()
                    logger.info("Background scheduler started successfully for async tasks.")
            except Exception as e:
                logger.error(f"Failed to start background scheduler: {e}")
