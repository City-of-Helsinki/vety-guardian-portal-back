from django.contrib import admin
from django.http import HttpRequest

from .models.config import PortalConfig


@admin.register(PortalConfig)
class PortalConfigAdmin(admin.ModelAdmin):
    def has_add_permission(self, request: HttpRequest) -> bool:
        return not PortalConfig.objects.exists()

    def has_delete_permission(self, request: HttpRequest, obj: PortalConfig | None = None) -> bool:
        return False
