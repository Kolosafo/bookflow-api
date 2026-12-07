"""Local deletion and a minimal operator follow-up; no provider/email calls."""
from django.db import transaction
import json
from .models import OTPService, SupportMessage, User


DELETION_TASK_MESSAGE = (
    'BookFlow account deletion follow-up. Account-linked data has been removed. '
    'Request RevenueCat customer deletion and remove associated support-mailbox copies. '
    'Handle any necessary provider retention separately. This account email is a contact '
    'reference, not proof of ownership of historical unlinked reports; verify those separately. '
    'Mark complete only after the external cleanup has been fulfilled.'
)
MAX_CASE_REFERENCES_PER_TASK = 100
CASE_REFERENCES_PREFIX = '\nOwned support case references: '


def deletion_task_messages(case_ids):
    # Bounded task text, with every owned case represented. Account references
    # also appear in new staff notifications so mailbox lookup does not depend
    # on the user's chosen contact email or the lifetime of the support row.
    pages = [case_ids[index:index + MAX_CASE_REFERENCES_PER_TASK]
             for index in range(0, len(case_ids), MAX_CASE_REFERENCES_PER_TASK)] or [[]]
    return [DELETION_TASK_MESSAGE + f'\nCase reference page {index + 1} of {len(pages)}'
            + CASE_REFERENCES_PREFIX + json.dumps(page, separators=(',', ':'))
            for index, page in enumerate(pages)]


def delete_account_with_follow_up(user_id):
    """Lock canonical identity, delete once, then queue follow-up atomically."""
    with transaction.atomic():
        user = User.objects.select_for_update().filter(pk=user_id).first()
        if user is None:
            return False
        account_reference, email = str(user.pk), user.email
        case_ids = [str(value) for value in SupportMessage.objects.filter(user_id=user.pk)
                    .order_by('pk').values_list('pk', flat=True).iterator(chunk_size=100)]
        messages = deletion_task_messages(case_ids)
        OTPService.objects.filter(email__iexact=email).delete()
        user.delete()
        for message in messages:
            SupportMessage.objects.create(
                user=None, request_kind=SupportMessage.RequestKind.ACCOUNT_DELETION,
                account_reference=account_reference, email=email,
                message=message, isResolved=False, completed_at=None,
            )
    return True
