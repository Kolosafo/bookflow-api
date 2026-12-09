from django.urls import path
from . import views
from . import reading_goal_views
from . import summary_job_views
from .chat_ai import views as chat_views
from django.conf import settings
from django.conf.urls.static import static


app_name = 'books'
urlpatterns = [
    path('summary-jobs/', summary_job_views.summary_jobs, name='summary_jobs'),
    path('summary-jobs/<uuid:job_id>/', summary_job_views.summary_job_detail, name='summary_job_detail'),
    path('goals/', reading_goal_views.current_goal, name='reading_goal'),
    path('goals/completions/', reading_goal_views.completions, name='book_completions'),
    path('goals/completions/<path:book_id>/', reading_goal_views.undo_completion, name='undo_book_completion'),
    path('goals/history/', reading_goal_views.history, name='reading_goal_history'),
    path('summarize/',
         views.summarize_book, name="summarize"),
     path('get_summary/<str:id>/',
         views.get_summarized_book, name="get_summary"),
    path('search/',
         views.search_books_api, name="search"),
    path('search_category/<str:category>/',
         views.search_books_by_category_api, name="search_category"),
    path('search/<str:id>/',
         views.get_book_by_id_api, name="get_book_by_id_api"),
    path('categories/',
         views.load_book_categories, name="categories"),
    path('popular_books/',
         views.load_popular_books, name="load_popular_books"),
    path('top_50/',
         views.get_50_books, name="get_50_books"),
    
    # USER BOOK URLS
     path('get_extracted/',
         views.get_user_extracted_books, name="get_extracted"),
    path('delete_extracted/',
         views.delete_user_extracted_books, name="delete_user_extracted_books"),
     path('save_bookmark/',
         views.save_book_mark, name="save_bookmark"),
    path('remove_bookmark/',
         views.remove_book_mark, name="remove_book_mark"),
     path('get_bookmarks/',
         views.get_book_marks, name="get_bookmarks"),
     
     path('save_note/',
         views.save_note, name="save_note"),
     path('remove_note/',
         views.remove_note, name="remove_note"),
     path('get_notes/',
         views.get_notes, name="get_notes"),
     
    
     # BOOK SEARCH
    path('ai_search_book/',
         views.ai_search_book, name="ai_search_book"),

    # VIDEO INSIGHTS
    path('analyze-video/', views.analyze_video_insight, name='analyze_video_insight'),
    path('save-video-note/', views.save_video_note, name='save_video_note'),
    path('get-video-notes/', views.get_video_notes, name='get_video_notes'),
    path('delete-video-note/', views.delete_video_note, name='delete_video_note'),
    path('get-extracted-videos/', views.get_extracted_videos, name='get_extracted_videos'),
    path('delete-extracted-video/', views.delete_extracted_video, name='delete_extracted_video'),

    # CHAT AI ENDPOINTS
    path('chat_with_ai/',
         chat_views.chat_with_book_ai, name="chat_with_book_ai"),
    path('chat-history/<str:book_id>/',
         chat_views.get_chat_history, name="get_chat_history"),

]

urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
