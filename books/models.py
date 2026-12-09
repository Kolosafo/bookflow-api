from django.db import models
from account.utils import generate_id
from account.models import User
import uuid
from .summary_models import SummaryGeneration, SummaryJob, SummaryRequestKey, SummaryNotificationDelivery, SummaryWorkerHeartbeat

class ThemeCategory(models.TextChoices):
    MINDSET = "mindset", "Mindset"
    STRATEGY = "strategy", "Strategy"
    EXECUTION = "execution", "Execution"
    LEADERSHIP = "leadership", "Leadership"
    PERSONAL_DEVELOPMENT = "personal_development", "Personal Development"
    SYSTEMS = "systems", "Systems"
    RELATIONSHIPS = "relationships", "Relationships"
    OTHER = "other", "Other"


class MainArgument(models.Model):
    problem_identified = models.TextField()
    solution_proposed = models.TextField()
    why_it_matters = models.TextField()


class Framework(models.Model):
    name = models.CharField(max_length=255)
    overview = models.TextField()
    visual_representation = models.TextField(blank=True, null=True)


class FrameworkComponent(models.Model):
    framework = models.ForeignKey(Framework, on_delete=models.CASCADE, related_name="components")
    name = models.CharField(max_length=255)
    description = models.TextField()
    example = models.TextField()


class KeyInsight(models.Model):
    title = models.CharField(max_length=255)
    description = models.TextField()
    theme = models.CharField(max_length=50, choices=ThemeCategory.choices)
    practical_application = models.TextField()
    supporting_quote = models.TextField(blank=True, null=True)


class ImplementationGuide(models.Model):
    overview = models.TextField()


class ImplementationStep(models.Model):
    guide = models.ForeignKey(ImplementationGuide, on_delete=models.CASCADE, related_name="steps")
    step_number = models.PositiveIntegerField()
    title = models.CharField(max_length=255)
    description = models.TextField()
    time_estimate = models.CharField(max_length=100, blank=True, null=True)
    resources_needed = models.JSONField(default=list)  # list of strings
    success_criteria = models.TextField()


class ImplementationMeta(models.Model):
    """Stores quick wins and pitfalls for each guide"""
    guide = models.OneToOneField(ImplementationGuide, on_delete=models.CASCADE, related_name="meta")
    common_pitfalls = models.JSONField(default=list)
    quick_wins = models.JSONField(default=list)


class OnePageSummary(models.Model):
    headline = models.CharField(max_length=255)
    core_message = models.TextField()
    key_principles = models.JSONField(default=list)
    actionable_takeaways = models.JSONField(default=list)
    memorable_quote = models.TextField()
    who_should_read = models.TextField()
    bottom_line = models.TextField()


class BookAnalysisResponse(models.Model):
    """Top-level model for saving the full analysis."""
    book_id = models.CharField(max_length=255, unique=True)
    book_title = models.CharField(max_length=255)
    book_author = models.CharField(max_length=255)
    main_argument = models.OneToOneField(MainArgument, on_delete=models.CASCADE, related_name="book_analysis")
    framework = models.OneToOneField(Framework, on_delete=models.SET_NULL, null=True, blank=True, related_name="book_analysis")
    implementation_guide = models.OneToOneField(ImplementationGuide, on_delete=models.CASCADE, related_name="book_analysis")
    one_page_summary = models.OneToOneField(OnePageSummary, on_delete=models.CASCADE, related_name="book_analysis")
    key_insights = models.ManyToManyField(KeyInsight, related_name="book_analyses")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    def __str__(self):
        return f"{self.book_title}"



# OTHER MODELS
class UserExtractedBooks(models.Model):
    id = models.CharField(primary_key=True, default=generate_id(), editable=False, blank=True, max_length=100)
    book_id = models.CharField(max_length=255)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='user_extracted_book')
    book_title = models.CharField(max_length=255)
    book_img = models.CharField(max_length=500, blank=True, null=True)
    book_author = models.CharField(max_length=255)
    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "book_id"], name="unique_user_extracted_book")]

    def __str__(self):
        return f"{self.book_title}"
    

class BookmarkBook(models.Model):
    id = models.CharField(primary_key=True, default=generate_id(), editable=False, blank=True, max_length=100)
    book_id = models.CharField(max_length=255)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='book_marked_books')
    book_img = models.CharField(max_length=500, blank=True, null=True)
    book_title = models.CharField(max_length=255)
    book_author = models.CharField(max_length=255)
    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "book_id"], name="unique_user_bookmark")]

    def __str__(self):
        return f"{self.book_title}"
    
    

class Notes(models.Model):
    id = models.CharField(primary_key=True, default=generate_id(), editable=False, blank=True, max_length=100)
    book_id = models.CharField(max_length=255)
    has_notification = models.BooleanField(default=False)
    book_title = models.CharField(max_length=255)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='user_note')
    content = models.TextField(blank=True, null=True)
    title = models.CharField(max_length=255)
    book_author = models.CharField(max_length=255)
    note_type = models.CharField(max_length=255, blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True, blank=True, null=True)
    def __str__(self):
        return f"{self.book_title}"


class ChatHistory(models.Model):
    id = models.CharField(primary_key=True, default=generate_id(), editable=False, blank=True, max_length=100)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='chat_history')
    book_id = models.CharField(max_length=255, db_index=True)
    book_title = models.CharField(max_length=255)
    book_author = models.CharField(max_length=255)
    user_message = models.TextField()
    ai_response = models.TextField()
    noteable = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['user', 'book_id', '-created_at']),
        ]

    def __str__(self):
        return f"Chat for {self.book_title} by {self.user.email}"




class VideoNotes(models.Model):
    id = models.CharField(primary_key=True, default=generate_id(), editable=False, blank=True, max_length=100)
    video_id = models.CharField(max_length=255)
    has_notification = models.BooleanField(default=False)
    video_title = models.CharField(max_length=255)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='user_video_note')
    content = models.TextField(blank=True, null=True)
    title = models.CharField(max_length=255)
    note_type = models.CharField(max_length=255, blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True, blank=True, null=True)
    def __str__(self):
        return f"{self.video_title}"




# EXTRACTED VIDEO MODEL
class ExtractVideoInsights(models.Model):
    id = models.CharField(primary_key=True, default=generate_id(), editable=False, blank=True, max_length=100)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='extracted_video_insights')
    videoTitle = models.CharField(max_length=505)
    # thumbnail = models.ImageField(upload_to='images/', blank=True, null=True)   
    summary = models.TextField()
    key_takeaways = models.JSONField(default=list)
    reminders = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Extracted video insights for {self.videoTitle} by {self.user.email}"


class ReadingGoal(models.Model):
    """One yearly target. Progress always comes from BookCompletion rows."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="reading_goals")
    year = models.PositiveSmallIntegerField()
    target_count = models.PositiveSmallIntegerField()
    milestones_reached = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "year"], name="unique_user_reading_goal_year"),
            models.CheckConstraint(check=models.Q(target_count__gte=1, target_count__lte=365), name="reading_goal_target_1_365"),
            models.CheckConstraint(check=models.Q(year__gte=1900, year__lte=9999), name="reading_goal_valid_year"),
        ]


class BookCompletion(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="book_completions")
    # Book IDs come from the shared summary service rather than a local FK.
    book_id = models.CharField(max_length=255)
    book_title = models.CharField(max_length=255)
    book_author = models.CharField(max_length=255, blank=True)
    goal_year = models.PositiveSmallIntegerField()
    completed_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "book_id", "goal_year"], name="unique_user_book_completion_year"),
            models.CheckConstraint(check=models.Q(goal_year__gte=1900, goal_year__lte=9999), name="book_completion_valid_year"),
        ]
        indexes = [models.Index(fields=["user", "goal_year", "-completed_at"], name="completion_user_year_date")]
        ordering = ["-completed_at", "-created_at"]


class ReadingGoalProfile(models.Model):
    """Lifetime review trigger survives undoing the first finished book."""
    user = models.OneToOneField(User, on_delete=models.CASCADE, primary_key=True, related_name="reading_goal_profile")
    first_finished_at = models.DateTimeField(null=True, blank=True)
