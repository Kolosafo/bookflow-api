from django.contrib import admin
from .models import User, OTPService, SubscribeInApp, DeleteAccount, PrivacyPolicy, TermsOfUse, SupportMessage, PaystackResponse, UserSubscriptionUsage
from django.db import transaction
from django.utils import timezone
from django.core.exceptions import PermissionDenied
from .deletion_tasks import delete_account_with_follow_up
# Register your models here.
admin.site.register(OTPService)
admin.site.register(SubscribeInApp)
admin.site.register(DeleteAccount)
admin.site.register(PaystackResponse)
admin.site.register(PrivacyPolicy)
admin.site.register(TermsOfUse)
admin.site.register(UserSubscriptionUsage)

@admin.register(User)
class UserAdmin(admin.ModelAdmin):
    list_display = ('email', 'status', 'subscription', 'free_trail', 'date_joined')
    list_filter = ('email',)
    search_fields = ('email',)
    date_hierarchy = 'date_joined'
    ordering = ('-date_joined',)

    def delete_model(self, request, obj):
        delete_account_with_follow_up(obj.pk)

    def delete_queryset(self, request, queryset):
        with transaction.atomic():
            for user_id in list(queryset.order_by('pk').values_list('pk', flat=True)):
                delete_account_with_follow_up(user_id)


@admin.register(SupportMessage)
class SupportMessageAdmin(admin.ModelAdmin):
    list_display = ('email', 'account_reference', 'request_kind', 'isResolved', 'retention_started_at', 'completed_at')
    list_filter = ('request_kind', 'isResolved')
    search_fields = ('email', 'account_reference')
    readonly_fields = ('user', 'request_kind', 'account_reference', 'email', 'message',
                       'retention_started_at', 'completed_at', 'isResolved')
    actions = ('mark_external_cleanup_complete', 'mark_support_resolved')

    def has_add_permission(self, request):
        return False

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop('delete_selected', None)
        return actions

    def has_delete_permission(self, request, obj=None):
        if obj is not None and obj.request_kind == SupportMessage.RequestKind.ACCOUNT_DELETION:
            if not obj.isResolved or obj.completed_at is None:
                return False
        return super().has_delete_permission(request, obj)

    def delete_queryset(self, request, queryset):
        # Protect pending/inconsistent tasks from bulk delete as well.
        queryset.exclude(request_kind=SupportMessage.RequestKind.ACCOUNT_DELETION,
                         completed_at__isnull=True).exclude(
            request_kind=SupportMessage.RequestKind.ACCOUNT_DELETION, isResolved=False).delete()

    @admin.action(permissions=['change'], description='Mark selected external deletion cleanup complete')
    def mark_external_cleanup_complete(self, request, queryset):
        if not self.has_change_permission(request):
            raise PermissionDenied
        count = queryset.filter(request_kind=SupportMessage.RequestKind.ACCOUNT_DELETION,
                                isResolved=False).update(isResolved=True, completed_at=timezone.now())
        self.message_user(request, f'{count} deletion follow-up tasks marked complete. Confirm provider and mailbox cleanup before using this action.')

    @admin.action(permissions=['change'], description='Mark selected support reports resolved')
    def mark_support_resolved(self, request, queryset):
        if not self.has_change_permission(request):
            raise PermissionDenied
        count = queryset.filter(request_kind=SupportMessage.RequestKind.SUPPORT).update(isResolved=True)
        self.message_user(request, f'{count} support reports marked resolved.')
