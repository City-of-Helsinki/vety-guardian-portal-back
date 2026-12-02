from argparse import ArgumentParser
from typing import Any

from django.core.exceptions import FieldDoesNotExist, ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import models

from guardian.models.config import PortalConfig

# set_portal_config.py
#
# Shows or changes the portal settings (the single PortalConfig row).
#
# Show current values:
#   python manage.py set_portal_config
#
# Set or update a setting:
#   python manage.py set_portal_config taydentava_varhaiskasvatus_aloitus_min=2027-08-01
#
# Clear a setting (only nullable fields):
#   python manage.py set_portal_config taydentava_varhaiskasvatus_aloitus_min=none
#

NOT_SETTINGS = {"id", "created_at", "updated_at"}


def setting_fields() -> list[models.Field[Any, Any]]:
    return [field for field in PortalConfig._meta.concrete_fields if field.name not in NOT_SETTINGS]


class Command(BaseCommand):
    help = "Shows or sets the portal configuration (PortalConfig). Without arguments, prints the current values."

    def add_arguments(self, parser: ArgumentParser):
        names = ", ".join(field.name for field in setting_fields())
        parser.add_argument(
            "assignments",
            nargs="*",
            metavar="name=value",
            help=f"Setting to change, e.g. taydentava_varhaiskasvatus_aloitus_min=2027-08-01. Use 'none' to clear. Settings: {names}",
        )

    def handle(self, *args: Any, **options: Any):
        config = PortalConfig.load()
        if options["assignments"]:
            for arg in options["assignments"]:
                self.set_value(config, arg)
            try:
                config.full_clean()
            except ValidationError as exc:
                raise CommandError(str(exc.message_dict)) from exc
            config.save()
            self.stdout.write(self.style.SUCCESS("Portal configuration updated."))
        for field in setting_fields():
            self.stdout.write(f"{field.name}: {getattr(config, field.attname)}")

    def set_value(self, config: PortalConfig, arg: str) -> None:
        name, sep, raw = arg.partition("=")
        if not sep:
            raise CommandError(f"Invalid argument {arg!r}, use name=value.")
        try:
            field = PortalConfig._meta.get_field(name)
        except FieldDoesNotExist:
            field = None
        if not isinstance(field, models.Field) or field.name in NOT_SETTINGS or not field.concrete:
            raise CommandError(f"Unknown setting {name!r}.")
        if raw.strip().lower() == "none":
            if not field.null:
                raise CommandError(f"Setting {name!r} cannot be cleared.")
            value = None
        else:
            try:
                value = field.to_python(raw)
            except ValidationError as exc:
                raise CommandError(f"Invalid value for {name!r}: {'; '.join(exc.messages)}") from exc
        setattr(config, field.attname, value)
