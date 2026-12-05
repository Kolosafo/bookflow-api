"""Authenticate streaming connections with access JWTs and activated accounts."""
from urllib.parse import parse_qs
from account.models import User
from channels.db import database_sync_to_async
from rest_framework_simplejwt.tokens import AccessToken
from django.contrib.auth.models import AnonymousUser


@database_sync_to_async
def get_user(user_id, auth_version=0):
    try:
        user = User.objects.get(id=user_id)
        return user if user.is_active and user.status == "activated" and user.auth_version == auth_version else AnonymousUser()
    except User.DoesNotExist:
        return AnonymousUser()


class JWTAuthMiddleware:
    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        scope = dict(scope)
        scope["user"] = AnonymousUser()
        try:
            query = parse_qs(scope.get("query_string", b"").decode())
            token = (query.get("token") or [None])[0]
            if token:
                # AccessToken enforces token_type as well as signature/expiry.
                validated = AccessToken(token)
                user_id = validated.get("user_id")
                if user_id:
                    scope["user"] = await get_user(user_id, validated.get("auth_version", 0))
        except Exception:
            # Consumers reject anonymous users with a WebSocket close code.
            pass
        return await self.inner(scope, receive, send)
