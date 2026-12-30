from django import forms
from django.apps import apps
from django.contrib import admin
from solo.admin import SingletonModelAdmin

from .embeds import Notice
from .models import DiscordDelivery, DiscordRecipient, MarketSettings, SeedingTeam


class RecipientForm(forms.ModelForm):
    class Meta:
        model = DiscordRecipient
        fields = ("user", "uid")
        widgets = {"uid": forms.TextInput(attrs={"inputmode": "numeric"})}

    def clean(self):
        from .discord import fallback_allowed

        data = super().clean()
        guild_id = MarketSettings.get_solo().discord_guild_id
        if not guild_id or not apps.is_installed("aadiscordmultiverse"):
            raise forms.ValidationError("Configure a Discord Multiverse server first.")
        if self.instance.pk and self.instance.guild_id != guild_id:
            raise forms.ValidationError("This entry belongs to a different Discord server.")
        self.instance.guild_id = guild_id
        user, uid = data.get("user"), data.get("uid")
        if user and uid:
            others = DiscordRecipient.objects.filter(guild_id=guild_id).exclude(pk=self.instance.pk)
            if others.filter(user=user).exists() or others.filter(uid=uid).exists():
                raise forms.ValidationError("This account or ID already has a fallback.")
            if not fallback_allowed(user, guild_id, uid):
                raise forms.ValidationError(
                    "This account or Discord ID already has a registration."
                )
        return data


@admin.register(DiscordRecipient)
class DiscordRecipientAdmin(admin.ModelAdmin):
    form = RecipientForm
    list_display = ("user", "uid", "guild_id", "activated")
    list_select_related = ("user",)
    search_fields = ("user__username", "user__profile__main_character__character_name", "=uid")
    raw_id_fields = ("user",)
    readonly_fields = ("guild_id", "activated")

    def has_module_permission(self, request):
        return request.user.is_superuser and apps.is_installed("aadiscordmultiverse")

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)

    has_change_permission = has_add_permission = has_delete_permission = has_view_permission


@admin.register(SeedingTeam)
class SeedingTeamAdmin(admin.ModelAdmin):
    list_display = ("name", "group")
    list_select_related = ("group",)
    search_fields = ("name", "group__name")


@admin.register(MarketSettings)
class MarketSettingsAdmin(SingletonModelAdmin):
    def get_exclude(self, request, obj=None):
        if not apps.is_installed("aadiscordmultiverse"):
            return ("discord_guild_id",)
        return super().get_exclude(request, obj)

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if db_field.name == "discord_guild_id" and apps.is_installed("aadiscordmultiverse"):
            from aadiscordmultiverse.models import DiscordManagedServer

            servers = DiscordManagedServer.objects.order_by("server_name", "guild_id")
            return forms.TypedChoiceField(
                label=db_field.verbose_name,
                help_text=db_field.help_text,
                choices=[("", "Off")]
                + [(server.pk, f"{server.server_name} ({server.pk})") for server in servers],
                coerce=int,
                empty_value=None,
                required=False,
            )
        return super().formfield_for_dbfield(db_field, request, **kwargs)


@admin.register(DiscordDelivery)
class DiscordDeliveryAdmin(admin.ModelAdmin):
    list_display = (
        "reference",
        "user",
        "event_title",
        "state",
        "digest_at",
        "attempts",
        "delivered_at",
        "next_attempt_at",
        "detail",
    )
    list_filter = ("state",)
    list_select_related = ("event__order", "restock", "user")
    list_display_links = None
    ordering = ("-pk",)
    search_fields = ("event__order__reference", "restock__title", "user__username")
    exclude = ("payload",)

    @admin.display(description="Order or listing")
    def reference(self, obj):
        return obj.event.order.reference if obj.event_id else obj.restock.title

    @admin.display(description="Event")
    def event_title(self, obj):
        if obj.restock_id:
            return "Back in stock"
        notice = Notice.__members__.get(obj.kind)
        return notice.title if notice else obj.kind

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
