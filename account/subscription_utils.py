from .models import UserSubscriptionUsage
from functools import wraps
from rest_framework.response import Response
from rest_framework import status


def getSubcriptionUsage(summaries, notes, reminders, smart_search, video_extractions, video_notes, video_reminders):
    return {
      "summaries": summaries,
      "notes": notes,
      "reminders": reminders,
      "smart_search": smart_search,
      "video_extractions": video_extractions,
      "video_notes": video_notes,
      "video_reminders": video_reminders
      }
      


def allowedUsage(plan):
  subscription_plans = {
    "free":{
      "summaries": 1,
      "notes": 3,
      "reminders": 2,
      "smart_search": 3,
      "video_extractions": 3,
      "video_notes": 3,
      "video_reminders": 2
      },
    "basic":{
      "summaries": 10,
      "notes": 25,
      "reminders": 10,
      "smart_search": 10,
      "video_extractions": 10,
      "video_notes": 10,
      "video_reminders": 9
      },
    "premium":{
      "summaries": 25,
      "notes": 50,
      "reminders": 20,
      "smart_search": 25,
      "video_extractions": 25,
      "video_notes": 25,
      "video_reminders": 25
      },
    "scholar":{
      "summaries": 60,
      "notes": 150,
      "reminders": 150,
      "smart_search": 70,
      "video_extractions": 60,
      "video_notes": 25,
      "video_reminders": 25
    }
  }
  
  return subscription_plans[plan]

def create_subscription(user):
    UserSubscriptionUsage.objects.create(user=user)
    return True



def update_subscription_usage(user, usage):
    get_user_subscription = UserSubscriptionUsage.objects.get(user=user)
    if usage == "summaries":
        get_user_subscription.summaries -= 1
    elif usage == "notes":
        get_user_subscription.notes -= 1
    elif usage == "reminders":
        get_user_subscription.reminders -= 1
    elif usage == "smart_search":
        get_user_subscription.smart_search -= 1
    elif usage == "video_extractions":
        get_user_subscription.video_extractions -= 1
    elif usage == "video_notes":
        get_user_subscription.video_notes -= 1
    elif usage == "video_reminders":
        get_user_subscription.video_reminders -= 1
    else:
        return False
    get_user_subscription.save()
    return True




def update_all_usage_for_plan(user, plan: str):
    """
    Reset a user's subscription usage counters to the limits for the given plan.
    Called whenever a user subscribes or upgrades.
    """
    limits = allowedUsage(plan)
    try:
        usage = UserSubscriptionUsage.objects.get(user=user)
    except UserSubscriptionUsage.DoesNotExist:
        UserSubscriptionUsage.objects.create(
            user=user,
            summaries=limits["summaries"],
            notes=limits["notes"],
            reminders=limits["reminders"],
            smart_search=limits["smart_search"],
            video_extractions=limits["video_extractions"],
            video_notes=limits["video_notes"],
            video_reminders=limits["video_reminders"],
        )
        return True
    usage.summaries = limits["summaries"]
    usage.notes = limits["notes"]
    usage.reminders = limits["reminders"]
    usage.smart_search = limits["smart_search"]
    usage.video_extractions = limits["video_extractions"]
    usage.video_notes = limits["video_notes"]
    usage.video_reminders = limits["video_reminders"]
    usage.save()
    return True


def subscription_limit_required(usage_type: str):
    """
    Decorator to restrict access based on user's subscription usage.
    usage_type: 'summaries', 'notes', 'reminders', 'smart_search', 'video_extractions', 'video_notes', 'video_reminders'
    """
    def decorator(view_func):
        @wraps(view_func)
        def _wrapped_view(request, *args, **kwargs):
            user = request.user
            if not user or not user.is_authenticated:
                return Response({
                    "errors": "Unauthorized",
                    "message": "Authentication required.",
                    "status": "error",
                }, status=status.HTTP_401_UNAUTHORIZED)

            from .subscription_storage import expire_verified_subscription
            expire_verified_subscription(user)

            try:
                subscription = UserSubscriptionUsage.objects.get(user=user)
            except UserSubscriptionUsage.DoesNotExist:
                # print("USER CANT USE THIS CUS OF SUB")
                return Response({
                    "errors": "NoSubscription",
                    "message": "No active subscription found.",
                    "status": "error",
                }, status=status.HTTP_403_FORBIDDEN)

            # Check available quota
            allowed = False
            if usage_type == "summaries" and subscription.summaries > 0:
                allowed = True
            elif usage_type == "notes" and subscription.notes > 0:
                allowed = True
            elif usage_type == "reminders" and subscription.reminders > 0:
                allowed = True
            elif usage_type == "smart_search" and subscription.smart_search > 0:
                allowed = True
            elif usage_type == "video_extractions" and subscription.video_extractions > 0:
                allowed = True
            elif usage_type == "video_notes" and subscription.video_notes > 0:
                allowed = True
            elif usage_type == "video_reminders" and subscription.video_reminders > 0:
                allowed = True

            if not allowed:
                return Response({
                    "errors": "UsageLimitReached",
                    "message": f"You've reached your {usage_type} usage limit. Upgrade your plan to continue.",
                    "status": "error",
                }, status=status.HTTP_403_FORBIDDEN)

            # Continue with original view
            return view_func(request, *args, **kwargs)
        return _wrapped_view
    return decorator

