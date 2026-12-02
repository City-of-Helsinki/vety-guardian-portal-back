from typing import Self

from django.db import models

from .base import BaseModel

SINGLETON_PK = 1


class PortalConfig(BaseModel):
    """
    A single row (pk=1). Read with PortalConfig.load().
    Can be set with the management command set_portal_config.
    """

    id = models.PositiveSmallIntegerField(primary_key=True, default=SINGLETON_PK, editable=False)

    taydentava_varhaiskasvatus_aloitus_min = models.DateField(
        null=True,
        blank=True,
        verbose_name="Täydentävän varhaiskasvatuksen aloituspäivä aikaisintaan",
        help_text="Earliest selectable taydentava_varhaiskasvatus_aloitus. No limit when empty.",
    )

    class Meta:  # pyright: ignore[reportIncompatibleVariableOverride]
        verbose_name = "Asetukset"
        verbose_name_plural = "Asetukset"
        constraints = (models.CheckConstraint(condition=models.Q(id=SINGLETON_PK), name="portal_config_singleton"),)

    def __str__(self):
        return "Asetukset"

    @classmethod
    def load(cls) -> Self:
        config, _ = cls.objects.get_or_create(pk=SINGLETON_PK)
        return config
