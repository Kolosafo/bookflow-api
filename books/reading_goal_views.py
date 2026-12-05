"""Authenticated Reading Goals HTTP endpoints (free on every plan)."""
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from .models import BookCompletion
from .reading_goals import (
    GoalError, completion_data, finish_book, goal_history, goal_snapshot,
    local_year, local_zone, set_goal, unfinish_book, valid_year,
)


@api_view(["GET", "PUT"])
@permission_classes([IsAuthenticated])
def current_goal(request):
    try:
        if request.method == "PUT":
            return Response(set_goal(request.user, request.data))
        zone = local_zone(request.query_params.get("timezone"))
        return Response(goal_snapshot(request.user, zone))
    except GoalError as error:
        return Response({"detail": str(error)}, status=error.status)


@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
def completions(request):
    try:
        if request.method == "POST":
            return Response(finish_book(request.user, request.data))
        zone = local_zone(request.query_params.get("timezone"))
        year = valid_year(request.query_params.get("year", local_year(zone)), zone)
        return Response([completion_data(row) for row in BookCompletion.objects.filter(user=request.user, goal_year=year)])
    except GoalError as error:
        return Response({"detail": str(error)}, status=error.status)


@api_view(["DELETE"])
@permission_classes([IsAuthenticated])
def undo_completion(request, book_id):
    try:
        return Response(unfinish_book(request.user, book_id, request.query_params))
    except GoalError as error:
        return Response({"detail": str(error)}, status=error.status)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def history(request):
    try:
        zone = local_zone(request.query_params.get("timezone"))
        return Response(goal_history(request.user, local_year(zone)))
    except GoalError as error:
        return Response({"detail": str(error)}, status=error.status)
