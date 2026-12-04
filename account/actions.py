from typing import Literal
from secrets import compare_digest
from django.db import transaction
from django.utils import timezone
from .models import OTPService

OtpType = Literal["email_verification", "password_reset"]


def save_otp(email: str, otp: str, type: OtpType):
    email = email.strip().lower()
    with transaction.atomic():
        OTPService.objects.filter(email__iexact=email, type=type).delete()
        OTPService.objects.create(email=email, otp=otp, type=type)
    return True


def validate_otp(email: str, otp: str, type: OtpType):
    with transaction.atomic():
        saved = OTPService.objects.select_for_update().filter(
            email__iexact=email.strip(), type=type,
        ).order_by('-id').first()
        if not saved:
            return False
        if saved.expires_at <= timezone.now() or saved.attempts >= 5:
            saved.delete()
            return False
        if not isinstance(otp, str) or not compare_digest(saved.otp, otp):
            saved.attempts += 1
            saved.save(update_fields=['attempts'])
            return False
        saved.delete()
        return True
