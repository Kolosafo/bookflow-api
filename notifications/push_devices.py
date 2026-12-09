"""Authenticated installation ownership. Never serialize Expo tokens back to clients."""
import re
import uuid
from django.db import transaction, IntegrityError
from django.db.models import F, Q
from django.utils import timezone
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from account.models import User
from .models import PushDevice
from books.summary_jobs import SummaryJobError, parse_uuid, active_user


def device_dto(device):
    return {"id": str(device.pk), "installation_id": str(device.installation_id), "platform": device.platform}


def retire_device(device, release_installation=False):
    """Retain its owner's FK graph while freeing credentials for a fresh row."""
    device.expo_push_token = "retired:" + str(uuid.uuid4())
    device.active = False
    device.revision += 1
    fields = ["expo_push_token", "active", "revision", "updated_at"]
    if release_installation:
        device.installation_id = uuid.uuid4()
        fields.append("installation_id")
    device.save(update_fields=fields)


def register_device(user, data):
    installation = parse_uuid(data.get("installation_id"), "installation ID")
    token = data.get("expo_push_token")
    platform = data.get("platform")
    if not isinstance(token, str) or len(token) > 200 or not re.fullmatch(r"(?:ExponentPushToken|ExpoPushToken)\[[A-Za-z0-9_-]+\]", token):
        raise SummaryJobError("InvalidPushToken", "The notification token is invalid.")
    if platform not in ("ios", "android"):
        raise SummaryJobError("InvalidRequest", "Choose a supported device platform.")
    with transaction.atomic():
        current = User.objects.select_for_update().filter(pk=user.pk).first()
        if not active_user(current):
            raise SummaryJobError("AccountUnavailable", "This account is unavailable.", 403)
        # A token is associated with one installation/current signed-in account.
        # Lock the complete matching set in one stable order. Locking one row
        # by installation and then another by token allows crossed restores to
        # take Device A -> B and B -> A while each holds its own User lock.
        matches = list(PushDevice.objects.select_for_update().filter(
            Q(installation_id=installation) | Q(expo_push_token=token)
        ).order_by("pk"))
        device = next((row for row in matches if row.installation_id == installation), None)
        conflict = next((row for row in matches if row.expo_push_token == token), None)
        if conflict and (not device or conflict.pk != device.pk):
            # Keep foreign job/outbox references intact. A cascade delete would
            # acquire Delivery -> Job locks, reversing the API's Job -> Delivery
            # order. The non-deliverable tombstone frees the unique token slot;
            # owner/revision/active checks fence every former delivery.
            retire_device(conflict)
        if device and device.user_id != current.pk:
            # Keep the former owner's jobs attached to an inactive device they
            # still own. Reassigning its user would create cross-account FK
            # graphs and deletion cascades with reversed Job/Delivery locks.
            retire_device(device, release_installation=True)
            device = None
        if device:
            changed = device.user_id != current.pk or device.expo_push_token != token or device.platform != platform or not device.active
            if changed:
                device.revision += 1
            device.user = current
            device.expo_push_token = token
            device.platform = platform
            device.active = True
            device.save()
        else:
            device = PushDevice.objects.create(user=current, installation_id=installation, expo_push_token=token, platform=platform)
        return device


def revoke_device(user, installation_id=None, device_id=None):
    filters = {"user": user}
    if device_id is not None:
        filters["id"] = parse_uuid(device_id, "device ID")
    else:
        filters["installation_id"] = parse_uuid(installation_id, "installation ID")
    # Both revoke variants are idempotent and cannot disable another user's row.
    PushDevice.objects.filter(**filters).update(active=False, revision=F("revision") + 1, updated_at=timezone.now())


@api_view(["POST", "DELETE"])
@permission_classes([IsAuthenticated])
def devices(request):
    try:
        if request.method == "DELETE":
            revoke_device(request.user, installation_id=request.data.get("installation_id"))
            return Response({"data": None, "status": "success"})
        device = register_device(request.user, request.data)
        return Response({"data": device_dto(device), "status": "success"})
    except SummaryJobError as error:
        return Response({"errors": error.code, "message": str(error), "status": "error"}, status=error.status)
    except IntegrityError:
        return Response({"errors": "DeviceRegistrationConflict", "message": "Please enable notifications on this device again.", "status": "error"}, status=409)


@api_view(["DELETE"])
@permission_classes([IsAuthenticated])
def device_detail(request, device_id):
    revoke_device(request.user, device_id=device_id)
    return Response({"data": None, "status": "success"})
