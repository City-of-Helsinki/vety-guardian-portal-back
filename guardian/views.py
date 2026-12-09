import logging
import uuid
from typing import Any

from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.auth.models import AnonymousUser
from django.db import transaction
from django.db.models import QuerySet
from django.http import HttpResponse
from django.utils.http import content_disposition_header
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework import generics, status
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.serializers import BaseSerializer
from rest_framework.views import APIView

from authentication.permissions import HasVerifiedIdentity
from core.audit import Message, Operation, Role, TargetType, audit
from vtj.models import Dependant, Guardian
from vtj.serializers import ErrorResponseSerializer

from .eligibility import check_eligibility
from .emails import send_submission_confirmation
from .models.application import ApplicationStatus, PreschoolApplication
from .models.config import PortalConfig
from .pdf import application_pdf_filename, render_application_pdf
from .serializers import PortalConfigSerializer, PreschoolApplicationSerializer
from .translations import FALLBACK_LANGUAGE, SUPPORTED_LANGUAGES, TranslationError

logger = logging.getLogger(__name__)


def applications_for_guardian(user: AbstractBaseUser | AnonymousUser) -> QuerySet[PreschoolApplication]:
    # Only applications for the logged-in guardian's own dependants; others look nonexistent.
    ssn = user.national_identification_number  # pyright: ignore[reportAttributeAccessIssue]
    return PreschoolApplication.objects.filter(dependant__guardians__ssn=ssn).distinct()


class PreschoolApplicationDetailView(generics.RetrieveUpdateAPIView):
    """
    GET /preschool-application-form/<uuid:uuid>/
    PUT /preschool-application-form/<uuid:uuid>/

    Retrieve or update the application using its UUID.
    Fields can be null or empty in the "draft".
    When the status is changed to "submitted", then the fields are validated.
    Submitted applications cannot be modified.
    """

    http_method_names = ["get", "put", "head", "options"]

    permission_classes = [HasVerifiedIdentity]
    serializer_class = PreschoolApplicationSerializer
    lookup_field = "id"
    lookup_url_kwarg = "uuid"

    def get_queryset(self):
        return applications_for_guardian(self.request.user)

    def retrieve(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        application = self.get_object()
        data = self.get_serializer(application).data
        # Before returning the data, so that a failed audit write fails the request.
        audit(request, Operation.READ, Message.APPLICATION_OPENED, role=Role.OWNER, target_type=TargetType.APPLICATION, target_ids=[application.pk])
        return Response(data)

    def perform_update(self, serializer: BaseSerializer[Any]) -> None:
        was_submitted = serializer.instance.status == ApplicationStatus.SUBMITTED  # pyright: ignore[reportOptionalMemberAccess]
        with transaction.atomic():
            application = serializer.save()
            submitted = not was_submitted and application.status == ApplicationStatus.SUBMITTED
            message = Message.APPLICATION_SUBMITTED if submitted else Message.APPLICATION_SAVED
            audit(self.request, Operation.UPDATE, message, role=Role.OWNER, target_type=TargetType.APPLICATION, target_ids=[application.pk])
        # After the commit: no confirmation for a submission that was rolled back.
        if application.status == ApplicationStatus.SUBMITTED:
            send_submission_confirmation(application)


class PreschoolApplicationPdfView(generics.GenericAPIView):
    """
    GET /preschool-application-form/<uuid:uuid>/pdf/?lang=fi

    Download the submitted application as a PDF, laid out like the Esikatselu step.
    Drafts look nonexistent (404).
    """

    permission_classes = [HasVerifiedIdentity]
    lookup_field = "id"
    lookup_url_kwarg = "uuid"

    def get_queryset(self):
        return applications_for_guardian(self.request.user).filter(status=ApplicationStatus.SUBMITTED)

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="lang",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                enum=list(SUPPORTED_LANGUAGES),
                default=FALLBACK_LANGUAGE,
                description="Language of the PDF texts.",
            ),
        ],
        responses={
            (200, "application/pdf"): OpenApiResponse(response=OpenApiTypes.BINARY, description="The application as a PDF file."),
            400: ErrorResponseSerializer,
            404: ErrorResponseSerializer,
            503: ErrorResponseSerializer,
        },
    )
    def get(self, request: Request, *args: object, **kwargs: object) -> HttpResponse | Response:
        lang = request.query_params.get("lang", FALLBACK_LANGUAGE)
        if lang not in SUPPORTED_LANGUAGES:
            return Response({"error": "Unsupported language"}, status=status.HTTP_400_BAD_REQUEST)

        application = self.get_object()
        ssn = request.user.national_identification_number  # pyright: ignore[reportAttributeAccessIssue]
        try:
            pdf = render_application_pdf(application, lang, ssn)
        except TranslationError as exc:
            logger.error(f"Application PDF failed: {exc!s}")
            return Response({"error": "Translations unavailable"}, status=status.HTTP_503_SERVICE_UNAVAILABLE)

        # Before returning the PDF, so that a failed audit write fails the request.
        audit(request, Operation.READ, Message.APPLICATION_PDF_DOWNLOADED, role=Role.OWNER, target_type=TargetType.APPLICATION, target_ids=[application.pk])
        response = HttpResponse(pdf, content_type="application/pdf")
        response["Content-Disposition"] = content_disposition_header(True, application_pdf_filename(application))
        return response


class PreschoolApplicationForDependantView(APIView):
    """
    POST /preschool-application-form/for-dependant/<uuid:dependant_id>/

    Returns the dependant's existing application (200), or creates a new draft (201)
    prefilled with the child's and guardians' VTJ data.
    Refused (403) when the family has an active Turvakielto, and creating a new draft is refused (403) when the
    child is not eligible (guardian/eligibility.py; `code` is the reason, e.g. "not_preschool_age").
    """

    permission_classes = [HasVerifiedIdentity]

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="dependant_id",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.PATH,
                required=True,
                description="Database id (UUID) of the Dependant the application is for.",
            ),
        ],
        request=None,
        responses={
            200: PreschoolApplicationSerializer,
            201: PreschoolApplicationSerializer,
            403: ErrorResponseSerializer,
            404: ErrorResponseSerializer,
        },
    )
    def post(self, request: Request, dependant_id: uuid.UUID) -> Response:
        ssn = request.user.national_identification_number  # pyright: ignore[reportAttributeAccessIssue]
        try:
            guardian = Guardian.objects.get(ssn=ssn)
        except Guardian.DoesNotExist:
            return Response({"error": "No such guardian"}, status=status.HTTP_404_NOT_FOUND)

        try:
            dependant = Dependant.objects.get(pk=dependant_id)
        except Dependant.DoesNotExist:
            return Response({"error": "No such dependant"}, status=status.HTTP_404_NOT_FOUND)

        guardians = list(dependant.guardians.all())
        if guardian not in guardians:
            return Response({"error": "Not a guardian of this dependant"}, status=status.HTTP_403_FORBIDDEN)

        if dependant.address_protected or any(g.address_protected for g in guardians):
            return Response({"error": "Turvakielto"}, status=status.HTTP_403_FORBIDDEN)

        with transaction.atomic():
            # Lock the dependant so concurrent requests can't create two drafts.
            Dependant.objects.select_for_update().get(pk=dependant.pk)
            application = PreschoolApplication.objects.filter(dependant=dependant).order_by("-created_at").first()
            if application is not None:
                # Returns the dependant's existing application (200)
                audit(request, Operation.READ, Message.APPLICATION_OPENED, role=Role.OWNER, target_type=TargetType.APPLICATION, target_ids=[application.pk])
                return Response(PreschoolApplicationSerializer(application, context={"request": request}).data, status=status.HTTP_200_OK)

            reasons = check_eligibility(dependant)
            if reasons:
                return Response({"error": "Not eligible for preschool application", "code": reasons[0]}, status=status.HTTP_403_FORBIDDEN)

            # Creates a new draft application (201)
            other_guardian = next((g for g in guardians if g.pk != guardian.pk), None)
            application = PreschoolApplication.objects.create(
                dependant=dependant,
                nimi=dependant.full_name,
                henkilotunnus=dependant.ssn,
                syntymavuosi=dependant.date_of_birth.year if dependant.date_of_birth else None,
                karttaosoite=dependant.format_address(),
                h1_nimi=guardian.full_name,
                h1_osoite=guardian.format_address(),
                h1_henkilotunnus=guardian.ssn,
                h2_nimi=other_guardian.full_name if other_guardian else "",
                h2_osoite=other_guardian.format_address() if other_guardian else "",
                h2_henkilotunnus=other_guardian.ssn if other_guardian else "",
            )
            audit(request, Operation.CREATE, Message.APPLICATION_CREATED, role=Role.OWNER, target_type=TargetType.APPLICATION, target_ids=[application.pk])

        return Response(PreschoolApplicationSerializer(application, context={"request": request}).data, status=status.HTTP_201_CREATED)


class PortalConfigView(generics.RetrieveAPIView):
    """
    GET /config/

    Portal-wide settings, e.g. the earliest selectable taydentava_varhaiskasvatus_aloitus.
    """

    permission_classes = [HasVerifiedIdentity]
    serializer_class = PortalConfigSerializer

    def get_object(self) -> PortalConfig:
        return PortalConfig.load()
