from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response
from rest_framework import status
from django_ratelimit.decorators import ratelimit
from rest_framework.permissions import IsAuthenticated
from .serializers import NoteNotificationSerializer
from .reminder_service import ReminderError, save_reminder, delete_reminder, get_reminder
import json
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def reminder_response(action):
    try:
        return action()
    except ReminderError as error:
        return Response({"message": str(error), "errors": error.code, "status": error.status}, status=error.status)


def save_response(request, kind):
    def action():
        record, created = save_reminder(request.user, request.data, kind)
        return Response({"data": NoteNotificationSerializer(record).data, "message": "success", "created": created, "status": status.HTTP_200_OK})
    return reminder_response(action)


def delete_response(request, note_id, kind):
    def action():
        delete_reminder(request.user, note_id, kind)
        return Response({"data": "success", "message": "Reminder removed", "status": status.HTTP_200_OK})
    return reminder_response(action)


def get_response(request, note_id, kind):
    def action():
        record = get_reminder(request.user, note_id, kind)
        return Response({"data": NoteNotificationSerializer(record).data, "message": "success", "status": status.HTTP_200_OK})
    return reminder_response(action)


@ratelimit(key='ip', rate='30/1d')
@api_view(["POST"])
@permission_classes([IsAuthenticated])
def save_note_notification(request):
    return save_response(request, "book")


@ratelimit(key='ip', rate='30/1d')
@api_view(["POST"])
@permission_classes([IsAuthenticated])
def save_video_note_notification(request):
    return save_response(request, "video")


@ratelimit(key='ip', rate='30/1d')
@api_view(["POST"])
@permission_classes([IsAuthenticated])
def delete_note_notification(request, noteId):
    return delete_response(request, noteId, "book")


@ratelimit(key='ip', rate='30/1d')
@api_view(["POST"])
@permission_classes([IsAuthenticated])
def delete_video_note_notification(request, noteId):
    return delete_response(request, noteId, "video")


@ratelimit(key='ip', rate='30/1d')
@api_view(["GET"])
@permission_classes([IsAuthenticated])
def get_note_notification(request, noteId):
    return get_response(request, noteId, "book")


@ratelimit(key='ip', rate='30/1d')
@api_view(["GET"])
@permission_classes([IsAuthenticated])
def get_video_note_notification(request, noteId):
    return get_response(request, noteId, "video")


@ratelimit(key='ip', rate='30/1d')
@api_view(["GET"])
def load_notification_schedule_times(request):
    try:
        notification_times = os.path.join(BASE_DIR, 'static', "notification_times.json")
        load_times = open(notification_times, 'r')
        times = json.load(load_times)
        
        # print(extract_books)
        return Response({   
            "data": times, 
            "message":"success",
            "status": status.HTTP_200_OK,
            }, status=status.HTTP_200_OK)
            
    except Exception as e:
        return Response(
            {
                "message": f"Error loading pricing: {str(e)}",
                "status": status.HTTP_400_BAD_REQUEST,
            },
            status=status.HTTP_400_BAD_REQUEST
        )