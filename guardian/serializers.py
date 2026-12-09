from datetime import date
from typing import Any

from django.db import models
from django.utils import timezone
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from rest_framework.exceptions import ErrorDetail
from rest_framework.settings import api_settings

from .eligibility import check_eligibility
from .models.application import ApplicationStatus, HoidonTarve, PalvelunTarve, PreschoolApplication
from .models.config import PortalConfig

REQUIRED_MESSAGE = "This field is required."

CURRENT_GUARDIAN_CHOICES = ["h1", "h2"]

GUARDIAN_CONTACT_FIELDS = {
    "h1": ["h1_sahkoposti", "h1_puhelinnumero"],
    "h2": ["h2_sahkoposti", "h2_puhelinnumero"],
}


class PreschoolApplicationSerializer(serializers.ModelSerializer):
    """
    Serializer for PreschoolApplication.

    Drafts accept any subset of fields, and null / empty values.
    Full validation is run only when the status is changed to "submitted".
    Submitted applications cannot be modified.
    """

    current_guardian = serializers.SerializerMethodField()

    class Meta:
        model = PreschoolApplication
        fields = [
            "id",
            "created_at",
            "updated_at",
            "status",
            "submitted_at",
            "hakenut_ensisijaisesti_yksityiseen",
            "kieli",
            "taydentava_varhaiskasvatus",
            "taydentava_varhaiskasvatus_aloitus",
            "hoidon_tarve",
            "palvelun_tarve",
            "arkipoissaolot_lkm",
            "erityisen_tuen_tarve",
            "laakehoidon_tarve",
            "dependant",
            "nimi",
            "henkilotunnus",
            "karttaosoite",
            "syntymavuosi",
            "h1_nimi",
            "h1_osoite",
            "h1_henkilotunnus",
            "h1_sahkoposti",
            "h1_puhelinnumero",
            "h2_nimi",
            "h2_osoite",
            "h2_henkilotunnus",
            "h2_sahkoposti",
            "h2_puhelinnumero",
            "h1_yhteystiedot_tallennettu",
            "h2_yhteystiedot_tallennettu",
            "current_guardian",
        ]
        read_only_fields = [
            "id",
            "created_at",
            "updated_at",
            "submitted_at",
            # Set from VTJ by PreschoolApplicationForDependantView only.
            "dependant",
            "nimi",
            "henkilotunnus",
            "karttaosoite",
            "syntymavuosi",
            "h1_nimi",
            "h1_osoite",
            "h1_henkilotunnus",
            "h2_nimi",
            "h2_osoite",
            "h2_henkilotunnus",
            "h1_yhteystiedot_tallennettu",
            "h2_yhteystiedot_tallennettu",
        ]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # In the draft, all fields are optional and can be null.
        for name, field in self.fields.items():
            if field.read_only or name == "status":
                continue
            field.required = False
            field.allow_null = True
            if isinstance(field, serializers.ChoiceField):
                field.allow_blank = True

    @extend_schema_field(serializers.ChoiceField(choices=CURRENT_GUARDIAN_CHOICES, allow_null=True, read_only=True))
    def get_current_guardian(self, instance: PreschoolApplication) -> str | None:
        """Which guardian slot (h1 / h2) the logged-in user is in."""
        request = self.context.get("request")
        ssn = getattr(getattr(request, "user", None), "national_identification_number", "")
        return instance.guardian_slot(ssn)

    def to_representation(self, instance: PreschoolApplication) -> dict[str, Any]:
        data = super().to_representation(instance)
        current_guardian = data.get("current_guardian")
        for guardian in CURRENT_GUARDIAN_CHOICES:
            if guardian != current_guardian:
                data[f"{guardian}_henkilotunnus"] = ""
        return data

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        instance: PreschoolApplication | None = self.instance

        # The text fields in the database are not nullable -> nulls are stored as empty strings.
        for name, value in attrs.items():
            if value is None and isinstance(PreschoolApplication._meta.get_field(name), models.CharField):
                attrs[name] = ""

        if instance is not None and instance.status == ApplicationStatus.SUBMITTED:
            raise serializers.ValidationError({"status": "Submitted application cannot be edited."}, code="application_submitted")

        # A guardian can enter the other guardian's contact details until that guardian has saved their own.
        current_guardian = self.get_current_guardian(instance) if instance else None
        for guardian, fields in GUARDIAN_CONTACT_FIELDS.items():
            if guardian == current_guardian:
                if any(attrs.get(name) for name in fields):
                    attrs[f"{guardian}_yhteystiedot_tallennettu"] = True
            elif instance is not None and getattr(instance, f"{guardian}_yhteystiedot_tallennettu"):
                for name in fields:
                    attrs.pop(name, None)

        status = attrs.get("status", ApplicationStatus.DRAFT)
        # No endpoint creates applications through this serializer (for-dependant creates them directly).
        # Kept as a guard in case one is added back.
        if instance is None and status != ApplicationStatus.DRAFT:
            raise serializers.ValidationError({"status": "New application is created as a draft."}, code="new_application_not_draft")

        if status == ApplicationStatus.SUBMITTED:
            data = {name: getattr(instance, name) for name in self.Meta.fields if name != "current_guardian"} if instance else {}
            data.update(attrs)
            self._validate_eligibility(instance)
            self._validate_submission(data)
            if not data.get("taydentava_varhaiskasvatus"):
                attrs["palvelun_tarve"] = PalvelunTarve.ESIOPETUS_4H

        return attrs

    def validate_taydentava_varhaiskasvatus_aloitus(self, value: date | None) -> date | None:
        minimum = PortalConfig.load().taydentava_varhaiskasvatus_aloitus_min
        if value is not None and minimum is not None and value < minimum:
            raise serializers.ValidationError(f"Date must be on or after {minimum.isoformat()}.", code="min_date")
        return value

    def _validate_eligibility(self, instance: PreschoolApplication | None) -> None:
        """Also covers drafts created before the eligibility rules existed, or before the child's VTJ data changed."""
        if instance is None or instance.dependant is None:
            return
        reasons = check_eligibility(instance.dependant)
        if reasons:
            errors = [ErrorDetail("The child is not eligible for this preschool application.", code=reason) for reason in reasons]
            raise serializers.ValidationError({api_settings.NON_FIELD_ERRORS_KEY: errors})

    def _validate_submission(self, data: dict[str, Any]) -> None:
        required = ["kieli", "hakenut_ensisijaisesti_yksityiseen", "taydentava_varhaiskasvatus", "h1_sahkoposti"]
        if data.get("taydentava_varhaiskasvatus"):
            required += ["taydentava_varhaiskasvatus_aloitus", "hoidon_tarve", "palvelun_tarve"]
            if data.get("hoidon_tarve") != HoidonTarve.VUOROHOITO_VARHAISKASVATUS:
                required.append("arkipoissaolot_lkm")

        errors = {name: [ErrorDetail(REQUIRED_MESSAGE, code="required")] for name in required if data.get(name) in (None, "")}
        if data.get("taydentava_varhaiskasvatus") and data.get("palvelun_tarve") == PalvelunTarve.ESIOPETUS_4H:
            errors["palvelun_tarve"] = [ErrorDetail("Choose the scope of supplementary early childhood education.", code="palvelun_tarve_esiopetus_only")]
        if errors:
            raise serializers.ValidationError(errors)

    def update(self, instance: PreschoolApplication, validated_data: dict[str, Any]) -> PreschoolApplication:
        if validated_data.get("status") == ApplicationStatus.SUBMITTED:
            validated_data["submitted_at"] = timezone.now()
        return super().update(instance, validated_data)


class PortalConfigSerializer(serializers.ModelSerializer):
    class Meta:
        model = PortalConfig
        fields = ["taydentava_varhaiskasvatus_aloitus_min"]
