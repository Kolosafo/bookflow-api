from django.shortcuts import render
from rest_framework.decorators import api_view, permission_classes, authentication_classes
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer, TokenRefreshSerializer
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework.response import Response
from rest_framework import exceptions, status
from rest_framework.permissions import IsAuthenticated, AllowAny
from .models import User
from .serializers import (
    SignUpSerializer, SupportSerializer, BioAuthSerializer, 
    PrivacyPolicySerializer, TermsOfUsSerializer, SubscriptionUsageSerializer,
    UserSerializer
)
from django.utils import timezone
from rest_framework.permissions import IsAuthenticated
from books.tasks import SCHEDULE_FREE_TIER
from .models import OTPService, PrivacyPolicy, TermsOfUse, UserSubscriptionUsage, SubscribeInApp
from .emailFunc import send_verification_email, send_free_trial_email
from .utils import generate_otp, generate_social_username
from books.tasks import single_free_trial
from .actions import save_otp, validate_otp
from django.core.mail import send_mail, get_connection
from django.conf import settings
from .subscription_utils import getSubcriptionUsage, create_subscription, allowedUsage, update_all_usage_for_plan
from .subscription_verification import VerificationError, verify_revenuecat, verify_paystack
from .subscription_storage import apply_verified_subscription, expire_verified_subscription
# from notification.models import UserNotification
from django.db.models import Q
import json
import logging
import os
from pathlib import Path
import time
# from .helpers import send_notiifcation
from django.views.decorators.cache import cache_page
from django_ratelimit.decorators import ratelimit
from django.db import IntegrityError, transaction
from .auth_verification import (
    IdentityConfigurationError, IdentityVerificationError,
    verify_google_identity, verify_apple_identity, is_identity_jwt_format,
)
from .apple_revocation import AppleRevocationUnavailable, revoke_apple_authorization
from .deletion_tasks import delete_account_with_follow_up
# from .scheduler import scheduler

BASE_DIR = Path(__file__).resolve().parent.parent
logger = logging.getLogger(__name__)
# Create your views here.



@api_view(['POST'])
@authentication_classes([])
@permission_classes([AllowAny])
@ratelimit(key='ip', rate='10/m', method='POST', block=True)
def register(request):
    # The public legacy app expects usable access tokens before verification and
    # cannot consume the replacement OTP session. Reject before creating a user.
    if request.headers.get('X-BookFlow-Auth-Version') != '2':
        return _app_update_required()
    data = request.data
            
    data = data.copy()
    email = str(data.get('email', '')).strip().lower()
    data['email'] = email
    username = data.get('username')

    if not username or not email:
        return Response({
            "errors": "Both Username and Email are required",
            "message": "Both Username and Email are required",
            "status": status.HTTP_400_BAD_REQUEST,
        }, status=status.HTTP_400_BAD_REQUEST)

    if User.objects.filter(email=email).exists():
        return Response({
            "errors": "email already exists",
            "message": "email already exists",
            "status": status.HTTP_409_CONFLICT,
        }, status=status.HTTP_409_CONFLICT)
        
    if User.objects.filter(username=username).exists():
        return Response({
            "errors": "username already exists",
            "message": "username already exists",
            "status": status.HTTP_409_CONFLICT,
        }, status=status.HTTP_409_CONFLICT)
            
    if not data.get('password') or data.get('password') != data.get('password_confirm'):
        return Response({
            "errors": "Passwords do not match",
            "message": "Passwords do not match",
            "status": status.HTTP_409_CONFLICT,
        }, status=status.HTTP_409_CONFLICT)
    try:
        serializer = SignUpSerializer(data=data)
        if serializer.is_valid(raise_exception=True):
            user = serializer.save()
            create_subscription(user)
            
            # Email verification for traditional sign up
            OTP = generate_otp()
            save_otp(email, str(OTP), "email_verification")
            send_verification_email(email, str(OTP))

            user_serializer = UserSerializer(user)
            return Response({
                "data": user_serializer.data, 
                "status": status.HTTP_201_CREATED
            })
    except Exception as e:
        return Response({
            "errors": str(e),
            "message": "An error occurred",
            "status": "error",
        }, status=status.HTTP_400_BAD_REQUEST)
        
    else:
        return Response({
            "errors": serializer.errors,
            "message": "An error occurred",
            "status": "error",
        }, status=status.HTTP_400_BAD_REQUEST)
        


@api_view(['POST'])
@authentication_classes([])
@permission_classes([AllowAny])
@ratelimit(key='ip', rate='20/m', method='POST', block=True)
def confirm_email(request):
    if request.headers.get('X-BookFlow-Auth-Version') != '2':
        return _app_update_required()
    user_email = request.data.get('email')
    otp = request.data.get('otp')
    
    if not user_email:
         return Response({"message": "Email is required", "status": status.HTTP_400_BAD_REQUEST}, status=status.HTTP_400_BAD_REQUEST)

    try:
        check_user = User.objects.filter(email__iexact=user_email).first()
        if not check_user:
             return Response("User not found!", status=status.HTTP_404_NOT_FOUND)
             
        if not check_user.status == "not activated":
            return Response({"message": "Sign in with your email and password.", "errors": "AlreadyVerified"}, status=status.HTTP_400_BAD_REQUEST)

        otp_validation = validate_otp(user_email, otp, "email_verification")
        if not otp_validation:
            raise ValueError(f"Invalid OTP")
 
        check_user.auth_version += 1
        check_user.status = "activated"
        check_user.save()
        single_free_trial(check_user)
        

    except Exception as E:
        return Response(str(E), status=status.HTTP_400_BAD_REQUEST)

    refresh = RefreshToken.for_user(check_user)
    refresh['auth_version'] = check_user.auth_version
    return Response({
                "refresh": str(refresh),
                "access": str(refresh.access_token),
                "data": UserSerializer(check_user).data,
                "errors": None,
                "message": "success",
                "status": status.HTTP_200_OK,
            })




   
# TODO: NEW LOGIN
class MyTokenObtainPairSerializer(TokenObtainPairSerializer):
    
    # Define which fields to include in JWT token claims (can be different from response)
    JWT_CLAIMS_FIELDS = [
        'email',
        'deviceId',
        'id',
        'status',
        'subscription',
        'free_trail',
        'date_subscription_ends',
        'auth_version',
    ]
    
    # Define which fields to include in JWT token claims (can be different from response)
    def get_token(cls, user):
        token = super().get_token(user)            
        if user.status == "blocked":
            raise Exception("account blocked")            
        

        # Add only specified fields to JWT token claims
        for field in cls.JWT_CLAIMS_FIELDS:
            if hasattr(user, field):
                if field == "subscription":
                    value = user.subscription  # use modified value
                else:
                    value = getattr(user, field)

                # Handle date/datetime fields
                if hasattr(value, 'isoformat'):
                    token[field] = value.isoformat()
                elif value is not None:
                    token[field] = value

        return token



class MyTokenObtainPairView(TokenObtainPairView):
    serializer_class = MyTokenObtainPairSerializer
    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        try:
            serializer.is_valid(raise_exception=True)
            
            email = request.data.get('email')
            if not email:
                raise Exception("Email is required.")
                
            user = User.objects.filter(email__iexact=email).first()
            
            if not user:
                raise Exception("User not found.")
            if user.status == "not activated":
                return Response({"message": "Verify your email to finish signing in.", "errors": "EmailVerificationRequired"}, status=status.HTTP_403_FORBIDDEN)
            if not user.is_active or user.status != "activated":
                raise Exception("This account is unavailable. Contact support.")
                
            user_serializer = UserSerializer(user)
            
            # Return custom structure: tokens + data
            token_data = serializer.validated_data
            return Response({
                "refresh": token_data['refresh'],
                "access": token_data['access'],
                "data": user_serializer.data,
                "message": "Login successful",
                "status": status.HTTP_200_OK
            }, status=status.HTTP_200_OK)
        except Exception as e:
            return Response({"detail": str(e)}, status=status.HTTP_403_FORBIDDEN)


@api_view(['POST'])
@authentication_classes([])
@permission_classes([AllowAny])
@ratelimit(key='ip', rate='20/m', method='POST', block=True)
def google_auth(request):
    return _verified_social_sign_in(request, verify_google_identity)


@api_view(['POST'])
@authentication_classes([])
@permission_classes([AllowAny])
@ratelimit(key='ip', rate='20/m', method='POST', block=True)
def apple_auth(request):
    return _verified_social_sign_in(request, verify_apple_identity)


def _app_update_required():
    return Response({
        "message": "Update BookFlow from the App Store, then try again. Your existing account is safe.",
        "errors": "AppUpdateRequired",
        "update_url": "https://apps.apple.com/app/id6754346251",
    }, status=status.HTTP_426_UPGRADE_REQUIRED)


def _verified_social_sign_in(request, verifier):
    raw_token = request.data.get('token')
    if not is_identity_jwt_format(raw_token):
        # Legacy Apple user IDs and Google access tokens are not identity JWTs.
        # Do not restore the former client-email/raw-ID authentication bypass.
        return _app_update_required()
    try:
        identity = verifier(raw_token)
    except IdentityConfigurationError:
        return Response({"message": "This sign-in option is not configured. Please use email."}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
    except IdentityVerificationError:
        return Response({"message": "Unable to verify your sign-in. Please try again."}, status=status.HTTP_401_UNAUTHORIZED)

    identity_field = 'google_user_id' if identity.provider == 'google' else 'apple_user_id'
    try:
        with transaction.atomic():
            user = User.objects.select_for_update().filter(**{identity_field: identity.subject}).first()
            new_user = False
            if not user and identity.email:
                user = User.objects.select_for_update().filter(email__iexact=identity.email).first()
                if user and getattr(user, identity_field) not in (None, '', identity.subject):
                    return Response({"message": "Use the sign-in method already linked to this account."}, status=status.HTTP_409_CONFLICT)
            if user and (not user.is_active or user.status not in ('activated', 'not activated')):
                return Response({"message": "This account is unavailable. Contact support."}, status=status.HTTP_403_FORBIDDEN)
            if not user:
                if not identity.email:
                    return Response({"message": "Share your email with Apple to create an account."}, status=status.HTTP_400_BAD_REQUEST)
                username = generate_social_username()
                while User.objects.filter(username=username).exists():
                    username = generate_social_username()
                user = User.objects.create_user(
                    username=username, email=identity.email, password=None, status='activated',
                    **{identity_field: identity.subject},
                )
                create_subscription(user)
                new_user = True
            setattr(user, identity_field, identity.subject)
            if user.status == 'not activated':
                user.auth_version += 1
            user.status = 'activated'
            if identity.provider == 'apple':
                user.is_apple_signin = True
            user.save()
    except IntegrityError:
        return Response({"message": "Unable to finish sign-in. Please try again."}, status=status.HTTP_409_CONFLICT)

    refresh = RefreshToken.for_user(user)
    refresh['auth_version'] = user.auth_version
    return Response({
        "refresh": str(refresh), "access": str(refresh.access_token),
        "data": UserSerializer(user).data, "message": "Sign-in successful",
        "newUser": new_user, "status": status.HTTP_200_OK,
    })


class BookFlowTokenRefreshSerializer(TokenRefreshSerializer):
    def validate(self, attrs):
        refresh = RefreshToken(attrs['refresh'])
        user = User.objects.filter(id=refresh['user_id']).first()
        if not user or not user.is_active or user.status != 'activated':
            raise exceptions.AuthenticationFailed('Sign in again to continue.')
        if refresh.get('auth_version', 0) != user.auth_version:
            raise exceptions.AuthenticationFailed('Update BookFlow and sign in again to renew this session.')
        return super().validate(attrs)


class BookFlowTokenRefreshView(TokenRefreshView):
    serializer_class = BookFlowTokenRefreshSerializer


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def current_account(request):
    if request.user.status != 'activated':
        return Response({"message": "Verify your email to continue."}, status=status.HTTP_403_FORBIDDEN)
    return Response({"data": UserSerializer(request.user).data})


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def update_username(request):
    user = request.user
    new_username = request.data.get('username')
    
    if not new_username:
        return Response({"message": "Username is required"}, status=status.HTTP_400_BAD_REQUEST)
    
    if User.objects.filter(username=new_username).exclude(id=user.id).exists():
        return Response({"message": "Username already exists"}, status=status.HTTP_409_CONFLICT)
        
    user.username = new_username
    user.save()
    
    user_serializer = UserSerializer(user)
    return Response({
        "data": user_serializer.data,
        "message": "Username updated successfully",
        "status": status.HTTP_200_OK
    }, status=status.HTTP_200_OK)



@api_view(['POST'])
@authentication_classes([])
@permission_classes([AllowAny])
@ratelimit(key='ip', rate='5/m', method='POST', block=True)
def resend_OTP(request):
    email = request.data.get('email')
    if not email:
         return Response({"message": "Email is required", "status": status.HTTP_400_BAD_REQUEST}, status=status.HTTP_400_BAD_REQUEST)
         
    user = User.objects.filter(email__iexact=email).first()
    if not user:
         return Response({"message": "User not found or has no email associated", "status": status.HTTP_404_NOT_FOUND}, status=status.HTTP_404_NOT_FOUND)

    
    get_previous = OTPService.objects.filter(email=email).last()
    if get_previous:
        get_previous.delete()
        
    OTP = generate_otp()
    save_otp(email, str(OTP), "email_verification")
    send_verification_email(email, str(OTP))
    
    return Response({
                "data": None,
                "errors": None,
                "message": "success",
                "status": status.HTTP_200_OK,
    })



@api_view(['POST'])
@authentication_classes([])
@permission_classes([AllowAny])
@ratelimit(key='ip', rate='5/m', method='POST', block=True)
def forgot_password(request):
    try:
        email = request.data.get('email')
        if not email:
            raise ValueError("Email is required")
            
        otp = generate_otp()
        get_user = User.objects.filter(email__iexact=email).first()
        
        if not get_user:
            raise ValueError("User with that email doesn't exist!")

        if(get_user.status == "suspended"):
            return Response("error", status.HTTP_400_BAD_REQUEST)
        
        try:
            # DELETE ANYONE THAT ALREADY EXISTS
            reset_password = OTPService.objects.filter(email=email, type="password_reset").first()
            if reset_password:
                reset_password.delete()
        except:
            pass
        
        save_otp(email, otp, "password_reset")

        email_message = f"Reset your password \nHere is your One Time Password (OTP): {otp} \n\nIF YOU DIDN'T REQUEST TO CHANGE YOUR PASSWORD, PLEASE IGNORE THIS MESSAGE AND DO NOT SHARE THIS CODE WITH ANYONE, INCLUDING US. \n\nSincerely, BookFlow Team"

        send_mail("Change Password", email_message, settings.EMAIL_HOST_USER, [
            email], fail_silently=False)
        return Response({
                "data": None,
                "errors": None,
                "message": "success",
                "status": status.HTTP_200_OK,
    })
    except Exception as E:
        return Response({
                "data": None,
                "errors": True,
                "message": str(E),
                "status": status.HTTP_400_BAD_REQUEST,
    })


@api_view(['POST'])
@authentication_classes([])
@permission_classes([AllowAny])
@ratelimit(key='ip', rate='20/m', method='POST', block=True)
def password_reset(request):
    data = request.data
    email = data.get('email')
    
    if not email:
        return Response({
                "data": "Email is required",
                "errors": True,
                "message": "Email is required",
                "status": status.HTTP_400_BAD_REQUEST,
            }, status=status.HTTP_400_BAD_REQUEST)

    if data['password'] != data['confirm_password']:
        raise exceptions.APIException({
                "data": "passwords do not match",
                "errors": True,
                "message": "passwords do not match",
                "status": status.HTTP_400_BAD_REQUEST,
            }, status=status.HTTP_400_BAD_REQUEST)

    user = User.objects.filter(email__iexact=email).first()
    if not user:
        return Response({
                "data": "this user does not exist",
                "errors": True,
                "message": "this user does not exist",
                "status": status.HTTP_404_NOT_FOUND,
            }, status=status.HTTP_404_NOT_FOUND)

    _validate_reset_otp = validate_otp(email, data['otp'], "password_reset")
    
    if not _validate_reset_otp:
        return Response({
                "data": "invalid OTP",
                "errors": True,
                "message": "invalid OTP",
                "status": status.HTTP_400_BAD_REQUEST,
            }, status=status.HTTP_400_BAD_REQUEST)
        
    try:
        user.deviceId = data['deviceId']
    except:
        pass
    
    user.set_password(data['password'])
    user.save()

    return Response({
                "data": "success",
                "errors": None,
                "message": "success",
                "status": status.HTTP_200_OK,
            }, status=status.HTTP_200_OK)



@api_view(['POST'])
@permission_classes([IsAuthenticated])
def update_user_interests(request):
    """
    Update only the user's interests field.
    Any other data passed will be completely ignored.
    
    Expected payload:
    {
        "interests": ["Entrepreneurship", "Mental Health", "Investing"]
    }
    """
    user = request.user
    
    # Extract ONLY the 'interests' field from request data
    interests_data = request.data['interests']
    
    # Validate that interests data is provided
    if interests_data is None:
        return Response(
            {"error": "The 'interests' field is required"},
            status=status.HTTP_400_BAD_REQUEST
        )
    
    # Validate that it's a list
    if not isinstance(interests_data, list):
        return Response(
            {"error": "The 'interests' field must be a list"},
            status=status.HTTP_400_BAD_REQUEST
        )
    
    # Update ONLY the interests field, ignore everything else
    user.interests = interests_data
    user.save(update_fields=['interests'])
    
    return Response(
        {
            "message": "Interests updated successfully",
            "interests": user.interests
        },
        status=status.HTTP_200_OK
    )
    
    
@api_view(['POST'])
@authentication_classes([])
@permission_classes([AllowAny])
def biometric_login(request):
    # A local biometric prompt proves nothing to this server. The former
    # email-only endpoint let callers mint tokens for any known email address.
    return Response({"message": "Sign in with email, Google, or Apple."}, status=status.HTTP_410_GONE)
        



@ratelimit(key='ip', rate='10/60m')
# @cache_page(60 * 60)
@api_view(["GET"])
def load_pricing(request):
    pricing_path = os.path.join(BASE_DIR, 'static', "pricing.json")
    load_pricing = open(pricing_path, 'r')
    pricing = json.load(load_pricing)
    return Response({   
        "data": pricing, 
        "message":"success",
        "status": status.HTTP_200_OK,
        }, status=status.HTTP_200_OK)
    
    

@ratelimit(key='ip', rate='1000/1d')
# @cache_page(60 * 60)
@api_view(["GET"])
@permission_classes([IsAuthenticated])
def load_subscription_usage(request):
    user = request.user
    expire_verified_subscription(user)
    get_user_obj = User.objects.get(id=user.id)
    subscription_usage = UserSubscriptionUsage.objects.get(user=user)
    usage = getSubcriptionUsage(
        subscription_usage.summaries,
        subscription_usage.notes,
        subscription_usage.reminders,
        subscription_usage.smart_search,
        subscription_usage.video_extractions,
        subscription_usage.video_notes,
        subscription_usage.video_reminders
    )
    # Free trial users get basic-tier limits
    effective_plan = "basic" if get_user_obj.free_trail else get_user_obj.subscription
    _allowedUsage = allowedUsage(effective_plan)
    return Response({   
        "data": {"allowedUsage": _allowedUsage, "currentUsage":usage}, 
        "message":"success",
        "status": status.HTTP_200_OK,
        }, status=status.HTTP_200_OK)
    
    


@ratelimit(key='ip', rate='10/60m')
@api_view(["POST"])
@permission_classes([IsAuthenticated])
def subscribe(request):
    try:
        provider = request.data.get("provider", "apple")
        if provider == "apple":
            verified = verify_revenuecat(str(request.user.id))
        elif provider == "google":
            verified = verify_revenuecat(str(request.user.id), expected_store="play_store")
        elif provider == "paystack":
            with open(BASE_DIR / "static" / "pricing.json") as source:
                pricing = json.load(source)
            verified = verify_paystack(str(request.user.id), request.user.email,
                                       request.data.get("transactionRef"), pricing)
        else:
            raise VerificationError("This payment provider is not supported.", 400)
        get_user = apply_verified_subscription(request.user.id, verified)
        return Response({
            "data": {
                     "subscription": get_user.subscription,
                     "date_subscribed":get_user.date_subscribed,
                     "date_subscription_ends": verified.expires_at.isoformat(),
                     },
            "message":"success",
            "status": status.HTTP_200_OK,
            }, status=status.HTTP_200_OK)
    except VerificationError as error:
        return Response({"data": None, "message": str(error), "status": error.status},
                        status=error.status)
    except Exception:
        return Response({
            "data": None, 
            "message":"We could not update your subscription. Please try restoring it shortly.",
            "status": status.HTTP_503_SERVICE_UNAVAILABLE,
            }, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        
 
 
 
@api_view(["POST"])
@permission_classes([IsAuthenticated])
def delete_account(request):
    data = request.data
    user = User.objects.filter(id=request.user.id).first()
    if user is None:
        return Response({"message": "account already deleted", "status": status.HTTP_200_OK}, status=status.HTTP_200_OK)
    manual_apple_revoke = False
    if user.apple_user_id or user.is_apple_signin:
        try:
            manual_apple_revoke = not revoke_apple_authorization(
                data.get('appleAuthorizationCode'), data.get('appleIdentityToken'), user.apple_user_id,
            )
        except IdentityConfigurationError:
            manual_apple_revoke = True
        except IdentityVerificationError:
            return Response({"message": "Verify with the Apple Account linked to BookFlow and try again."}, status=status.HTTP_400_BAD_REQUEST)
        except AppleRevocationUnavailable:
            # Apple TN3194 requires deletion even if token revocation is unavailable.
            manual_apple_revoke = True
    try:
        # Existing feedback fields are accepted without persisting free text.
        delete_account_with_follow_up(user.pk)
    except Exception as error:
        logger.warning("BookFlow account deletion could not be completed", extra={
            "event": "account_deletion_failed", "exception_type": type(error).__name__,
        })
        return Response({"message": "We could not delete your account. Please try again.",
                         "status": status.HTTP_503_SERVICE_UNAVAILABLE}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
    
    return Response({   
        "data": {"apple_revocation_required": manual_apple_revoke, "external_cleanup_pending": True},
        "message":"account successfully deleted",
        "status": status.HTTP_200_OK,
        }, status=status.HTTP_200_OK)
    


@ratelimit(key='ip', rate='10/30m')
@cache_page(60 * 60)
@api_view(['GET'])
@authentication_classes([])
@permission_classes([AllowAny])
def get_legal(request):
    try:
        from .legal_pages import policy_payload, SUPPORT_EMAIL
        policy = PrivacyPolicy.objects.filter(is_active=True).order_by('-created_at').first()
        terms = TermsOfUse.objects.filter(is_active=True).order_by('-created_at').first()
        privacy_data = PrivacyPolicySerializer(policy).data if policy else policy_payload("privacy")
        terms_data = TermsOfUsSerializer(terms).data if terms else policy_payload("terms")
        for document in (privacy_data, terms_data):
            for key in ("content", "content_html"):
                if isinstance(document.get(key), str):
                    document[key] = document[key].replace("[insert your support email]", SUPPORT_EMAIL)
        return Response({
            "data": {
                "privacy": privacy_data,
                "terms": terms_data
                },
            "message": "Privacy policy retrieved successfully",
            "status": status.HTTP_200_OK
        })
    except (OSError, UnicodeError):
        return Response({
            "data": None,
            "message": "Documents are temporarily unavailable. Please contact app.bookflow@yahoo.com.",
            "status": status.HTTP_503_SERVICE_UNAVAILABLE
        }, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        
        

@ratelimit(key='ip', rate='10/1d')
@api_view(['POST'])
def contact_support(request):
    serializer = SupportSerializer(data=request.data)
    if not serializer.is_valid():
        return Response({
            "data": None, "errors": serializer.errors,
            "message": "Enter a valid email address and a message.",
            "status": status.HTTP_400_BAD_REQUEST,
        }, status=status.HTTP_400_BAD_REQUEST)
    try:
        # The contact email remains user supplied; ownership comes only from
        # authentication so an alternate reply address cannot orphan a report.
        owner = request.user if request.user.is_authenticated else None
        report = serializer.save(user=owner, request_kind='support', account_reference=None, completed_at=None)
    except Exception as error:
        logger.warning("BookFlow support report could not be saved", extra={
            "event": "support_save_failed", "exception_type": type(error).__name__,
        })
        return Response({
            "data": None, "errors": True,
            "message": "We could not save your message. Please try again.",
            "status": status.HTTP_503_SERVICE_UNAVAILABLE,
        }, status=status.HTTP_503_SERVICE_UNAVAILABLE)

    # Receipt is durable before delivery is attempted. A mail outage must not
    # report a failed submission and encourage duplicate reports on retry.
    deliveries = [
        ("staff", ["kolosafo@gmail.com"],
         f"BookFlow support case: {report.pk}\nBookFlow account reference: {report.user_id or 'unlinked'}\nFrom: {report.email}\nMessage: {report.message}"),
        ("confirmation", [report.email], "Thanks for contacting BookFlow support. Your message has been received."),
    ]
    for channel, recipients, body in deliveries:
        try:
            # Limit this support connection's blocking socket operations only.
            # This is not an end-to-end HTTP deadline or an OTP setting change.
            connection = get_connection(timeout=5)
            send_mail("BookFlow Support", body, settings.EMAIL_HOST_USER, recipients,
                      fail_silently=False, connection=connection)
        except Exception as error:
            # No address, report text, provider error, or traceback in logs.
            logger.warning("BookFlow support email delivery failed", extra={
                "event": "support_email_failed", "delivery_channel": channel,
                "exception_type": type(error).__name__,
            })
    return Response({
        "data": None, "errors": False, "message": "success",
        "status": status.HTTP_200_OK,
    }, status=status.HTTP_200_OK)
        
        


@api_view(['POST'])
def give_free_trial(request):
    try:
        SCHEDULE_FREE_TIER()
        return Response({
        "errors": None,
        "message": "success",
        "data": None,
        "status": "success",
    }, status=status.HTTP_200_OK)
    except Exception as E:
        # print("EXCEPTION: ", E)
        return Response({
            "data": None,
            "message": "not found",
            "status": status.HTTP_400_BAD_REQUEST
        }, status=status.HTTP_400_BAD_REQUEST)


@api_view(['POST'])
# @permission_classes([IsAuthenticated])
def update_subscription_usage(request):
    """
    Endpoint to update all users' subscription usage values.
    Updates all UserSubscriptionUsage records to:
    - summaries: 10
    - notes: 25
    - reminders: 10
    - smart_search: 10

    Requires authentication (staff/admin users only recommended).
    """
    try:
        # Optional: Restrict to admin/staff users only
        # if not request.user.is_staff:
        #     return Response({
        #         "errors": "Unauthorized. Admin access required.",
        #         "message": "Permission denied",
        #         "status": status.HTTP_403_FORBIDDEN,
        #     }, status=status.HTTP_403_FORBIDDEN)

        # Import the function
        from .tasks import update_all_user_subscription_usage

        # Execute the update
        result = update_all_user_subscription_usage()

        # Return success response
        if result['status'] == 'SUCCESS':
            return Response({
                "errors": None,
                "message": "Subscription usage updated successfully",
                "data": {
                    "total_users": result['total_users'],
                    "created_count": result['created_count'],
                    "updated_count": result['updated_count'],
                    "errors_count": result['errors_count'],
                    "errors": result['errors']
                },
                "status": "success",
            }, status=status.HTTP_200_OK)
        else:
            return Response({
                "errors": result.get('error', 'Unknown error'),
                "message": "Update failed",
                "data": None,
                "status": "error",
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    except Exception as e:
        return Response({
            "data": None,
            "errors": str(e),
            "message": "Internal server error",
            "status": status.HTTP_500_INTERNAL_SERVER_ERROR
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

