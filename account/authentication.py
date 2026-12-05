from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.authentication import JWTAuthentication


class BookFlowJWTAuthentication(JWTAuthentication):
    """Existing tokens must stop working when an account is no longer active."""

    def get_user(self, validated_token):
        user = super().get_user(validated_token)
        if user.status != "activated":
            raise AuthenticationFailed("This account is unavailable. Please sign in again.")
        if validated_token.get("auth_version", 0) != user.auth_version:
            raise AuthenticationFailed("Update BookFlow and sign in again to renew this session.")
        return user
