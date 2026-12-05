"""Apply the approved 90-day policy only with explicit --apply; never purge pending tasks."""
from datetime import timedelta
import json
from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from account.models import DeleteAccount, SupportMessage


class Command(BaseCommand):
    help = 'Preview 90-day support/feedback/completed-task retention; use --apply to remove eligible rows.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Delete only eligible records; default is a read-only preview.')

    def handle(self, *args, **options):
        cutoff = timezone.now() - timedelta(days=90)
        completed = Q(request_kind=SupportMessage.RequestKind.ACCOUNT_DELETION,
                      isResolved=True, completed_at__isnull=False)
        support = SupportMessage.objects.filter(request_kind=SupportMessage.RequestKind.SUPPORT,
                                                 retention_started_at__lte=cutoff)
        tasks = SupportMessage.objects.filter(completed, completed_at__lte=cutoff)
        pending = SupportMessage.objects.filter(request_kind=SupportMessage.RequestKind.ACCOUNT_DELETION).exclude(completed)
        feedback = DeleteAccount.objects.filter(created_at__lte=cutoff)
        report = {'dry_run': not options['apply'], 'retention_days': 90, 'cutoff_utc': cutoff.isoformat(),
                  'support_reports_eligible': support.count(), 'completed_tasks_eligible': tasks.count(),
                  'historical_feedback_eligible': feedback.count(), 'pending_tasks_preserved': pending.count(),
                  'overdue_pending_tasks': pending.filter(retention_started_at__lte=cutoff).count(),
                  'unknown_kind_records_preserved': SupportMessage.objects.exclude(request_kind__in=[
                      SupportMessage.RequestKind.SUPPORT, SupportMessage.RequestKind.ACCOUNT_DELETION]).count()}
        if options['apply']:
            with transaction.atomic():
                # Lock selection so completion-state changes cannot race purging.
                support_ids = list(support.select_for_update().values_list('pk', flat=True))
                task_ids = list(tasks.select_for_update().values_list('pk', flat=True))
                feedback_ids = list(feedback.select_for_update().values_list('pk', flat=True))
                support_deleted = SupportMessage.objects.filter(pk__in=support_ids, request_kind=SupportMessage.RequestKind.SUPPORT).delete()[0]
                tasks_deleted = SupportMessage.objects.filter(completed, pk__in=task_ids, completed_at__lte=cutoff).delete()[0]
                feedback_deleted = DeleteAccount.objects.filter(pk__in=feedback_ids).delete()[0]
            report['applied'] = True
            report['deleted'] = {'support_reports': support_deleted, 'completed_tasks': tasks_deleted,
                                 'historical_feedback': feedback_deleted}
        else:
            report['applied'] = False
        self.stdout.write(json.dumps(report, sort_keys=True))
