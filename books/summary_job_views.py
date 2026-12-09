from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from .summary_jobs import SummaryJobError, enqueue_summary, get_job, list_jobs, job_dto, patch_job
from .models import UserExtractedBooks, BookAnalysisResponse


def error_response(error):
    return Response({"errors": error.code, "message": str(error), "status": "error"}, status=error.status)


@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
def summary_jobs(request):
    try:
        if request.method == "GET":
            jobs = list(list_jobs(request.user))
            # Poll compact metadata, not up to 100 complete nested analyses.
            ready_ids = [job.generation.book_id for job in jobs if job.status == 'ready']
            owned = UserExtractedBooks.objects.filter(user=request.user, book_id__in=ready_ids).values('book_id')
            available = set(BookAnalysisResponse.objects.filter(book_id__in=owned).values_list('book_id', flat=True))
            return Response({"data": [job_dto(job, include_summary=False, available_books=available) for job in jobs], "status": "success"})
        job = enqueue_summary(request.user, request.data)
        result = job_dto(job)
        return Response({"data": result, "status": "success"}, status=202 if result["status"] in ("queued", "running") else 200)
    except SummaryJobError as error:
        return error_response(error)


@api_view(["GET", "PATCH"])
@permission_classes([IsAuthenticated])
def summary_job_detail(request, job_id):
    try:
        job = patch_job(request.user, job_id, request.data) if request.method == "PATCH" else get_job(request.user, job_id)
        return Response({"data": job_dto(job), "status": "success"})
    except SummaryJobError as error:
        return error_response(error)
