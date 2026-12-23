from django.contrib import admin
from .models import Task, Goal, Context, CheckListItem, ApiToken, AnthropicCredential


@admin.register(Task)
class TaskAdmin(admin.ModelAdmin):
    list_display = ("title", "owner", "task_type", "state", "done", "due_date")
    list_filter = ("task_type", "state", "done", "archived")
    search_fields = ("title",)


@admin.register(Goal)
class GoalAdmin(admin.ModelAdmin):
    list_display = ("title", "owner", "goal_type", "status")
    list_filter = ("goal_type",)


admin.site.register(Context)
admin.site.register(CheckListItem)


@admin.register(ApiToken)
class ApiTokenAdmin(admin.ModelAdmin):
    """BR-40: admins can see and revoke (delete) tokens, never create or read them."""
    list_display = ("user", "prefix", "created", "last_used")
    readonly_fields = ("user", "key_hash", "prefix", "created", "last_used")

    def has_add_permission(self, request):
        return False


@admin.register(AnthropicCredential)
class AnthropicCredentialAdmin(admin.ModelAdmin):
    """BR-41: admins can see that a key exists and delete it; the ciphertext isn't shown."""
    list_display = ("user", "last4", "updated")
    fields = ("user", "last4", "created", "updated")
    readonly_fields = fields

    def has_add_permission(self, request):
        return False
