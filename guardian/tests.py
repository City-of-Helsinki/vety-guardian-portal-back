import json
import uuid
from datetime import UTC, date, datetime
from io import StringIO
from unittest import mock

import requests
from django.core import mail
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from django.core.management import CommandError, call_command
from django.db import IntegrityError, transaction
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from resilient_logger.models import ResilientLogEntry
from rest_framework import status
from rest_framework.test import APITestCase

from authentication.models import CustomUser
from core.test_audit import CREATE_ENTRY, only_entry
from vtj.models import Dependant, Guardian

from .eligibility import NOT_PRESCHOOL_AGE, NOT_RESIDENT_HELSINKI, check_eligibility, is_allowed_municipality
from .emails import CONFIRMATION_CONTEXT, confirmation_recipients, send_submission_confirmation
from .models.application import ApplicationStatus, PreschoolApplication
from .models.config import PortalConfig
from .pdf import application_pdf_filename, render_application_html
from .preschool_year import get_target_preschool_year
from .translations import TranslationError, Translator

GUARDIAN_SSN = "010170-999X"
CHILD_SSN = "180121A998X"

VALID_SUBMISSION = {
    "status": "submitted",
    "kieli": "fi",
    "hakenutEnsisijaisestiYksityiseen": False,
    "taydentavaVarhaiskasvatus": False,
    "h1Sahkoposti": "huoltaja@example.com",
}


def create_user(ssn: str = "") -> CustomUser:
    return CustomUser.objects.create(uuid=uuid.uuid4(), national_identification_number=ssn, helsinki_profile_id=uuid.uuid4() if ssn else None)


# Pins the eligibility rules so the tests don't depend on the clock or the environment:
# children born in 2021 living in Helsinki are eligible.
ELIGIBILITY_SETTINGS = {"ESIOPETUS_TARGET_YEAR": 2027, "ESIOPETUS_MUNICIPALITY_NAME": "Helsinki", "ESIOPETUS_MUNICIPALITY_CODE": ""}
ELIGIBLE_DEPENDANT = {"date_of_birth": date(2021, 1, 18), "postal_district": "HELSINKI"}


@override_settings(**ELIGIBILITY_SETTINGS)
class PreschoolApplicationApiTests(APITestCase):
    def setUp(self):
        guardian = Guardian.objects.create(ssn=GUARDIAN_SSN)
        self.dependant = Dependant.objects.create(ssn="180121A998X", **ELIGIBLE_DEPENDANT)
        self.dependant.guardians.add(guardian)
        self.client.force_authenticate(create_user(GUARDIAN_SSN))

    def create_draft(self) -> str:
        return str(PreschoolApplication.objects.create(dependant=self.dependant, h1_henkilotunnus=GUARDIAN_SSN).pk)

    def detail_url(self, application_id: str) -> str:
        return reverse("preschool-application-detail", kwargs={"uuid": application_id})

    def test_put_draft_with_nulls(self):
        application_id = self.create_draft()
        body = {
            "status": "draft",
            "kieli": None,
            "hoidonTarve": None,
            "h1Sahkoposti": None,
            "taydentavaVarhaiskasvatus": None,
            "taydentavaVarhaiskasvatusAloitus": None,
            "arkipoissaolotLkm": None,
        }
        response = self.client.put(self.detail_url(application_id), body, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

        application = PreschoolApplication.objects.get(pk=application_id)
        self.assertEqual(application.status, ApplicationStatus.DRAFT)
        self.assertEqual(application.kieli, "")
        self.assertEqual(application.h1_sahkoposti, "")
        self.assertIsNone(application.taydentava_varhaiskasvatus)

    def test_submit_missing_required_fields(self):
        application_id = self.create_draft()
        body = {"status": "submitted", "taydentavaVarhaiskasvatus": True}
        response = self.client.put(self.detail_url(application_id), body, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        for field in [
            "kieli",
            "hakenutEnsisijaisestiYksityiseen",
            "h1Sahkoposti",
            "taydentavaVarhaiskasvatusAloitus",
            "hoidonTarve",
            "palvelunTarve",
            "arkipoissaolotLkm",
        ]:
            self.assertEqual(response.json()[field][0]["code"], "required")
        self.assertEqual(PreschoolApplication.objects.get(pk=application_id).status, ApplicationStatus.DRAFT)

    def test_submit_valid(self):
        application_id = self.create_draft()
        response = self.client.put(self.detail_url(application_id), VALID_SUBMISSION, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assertEqual(response.data["status"], "submitted")
        self.assertIsNotNone(response.json()["submittedAt"])
        # No supplementary early education -> preschool only.
        self.assertEqual(response.json()["palvelunTarve"], "esiopetus_4h")

    def test_submit_with_taydentava_rejects_preschool_only_scope(self):
        application_id = self.create_draft()
        body = {
            **VALID_SUBMISSION,
            "taydentavaVarhaiskasvatus": True,
            "taydentavaVarhaiskasvatusAloitus": "2027-08-11",
            "hoidonTarve": "paivaaikainen_varhaiskasvatus",
            "palvelunTarve": "esiopetus_4h",
            "arkipoissaolotLkm": 0,
        }
        response = self.client.put(self.detail_url(application_id), body, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["palvelunTarve"][0]["code"], "palvelun_tarve_esiopetus_only")

    def test_submit_sends_confirmation_to_both_guardians(self):
        application_id = self.create_draft()
        body = {**VALID_SUBMISSION, "h2Sahkoposti": "toinen@example.com"}
        response = self.client.put(self.detail_url(application_id), body, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

        self.assertEqual([m.to for m in mail.outbox], [["huoltaja@example.com"], ["toinen@example.com"]])
        message = mail.outbox[0]
        self.assertIn("esiopetukseen", message.subject)
        for text in ("Kiitos ilmoittautumisesta esiopetukseen", "Tack för din anmälan till förskolan", "Thank you for enrolling in pre-primary education"):
            self.assertIn(text, message.body)

    def test_draft_save_sends_no_email(self):
        application_id = self.create_draft()
        self.client.put(self.detail_url(application_id), {"status": "draft", "h1Sahkoposti": "huoltaja@example.com"}, format="json")
        self.assertEqual(mail.outbox, [])

    def test_resubmit_sends_no_second_email(self):
        application_id = self.create_draft()
        self.client.put(self.detail_url(application_id), VALID_SUBMISSION, format="json")
        response = self.client.put(self.detail_url(application_id), VALID_SUBMISSION, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(len(mail.outbox), 1)

    def test_submit_succeeds_when_email_fails(self):
        application_id = self.create_draft()
        with (
            mock.patch("guardian.emails.EmailMultiAlternatives.send", side_effect=OSError("SMTP down")),
            self.assertLogs("guardian.emails", "ERROR"),
        ):
            response = self.client.put(self.detail_url(application_id), VALID_SUBMISSION, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(PreschoolApplication.objects.get(pk=application_id).status, ApplicationStatus.SUBMITTED)

    def test_submitted_application_is_locked(self):
        application_id = self.create_draft()
        self.client.put(self.detail_url(application_id), VALID_SUBMISSION, format="json")

        response = self.client.put(self.detail_url(application_id), {**VALID_SUBMISSION, "kieli": "sv"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["status"][0]["code"], "application_submitted")
        self.assertEqual(PreschoolApplication.objects.get(pk=application_id).kieli, "fi")

    def test_field_validation_error_has_code(self):
        application_id = self.create_draft()
        response = self.client.put(self.detail_url(application_id), {"status": "draft", "h1Sahkoposti": "x"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["h1Sahkoposti"], [{"message": "Enter a valid email address.", "code": "invalid"}])

    def test_patch_not_allowed(self):
        application_id = self.create_draft()
        response = self.client.patch(self.detail_url(application_id), {"kieli": "sv"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    def test_unauthenticated_is_rejected(self):
        application_id = self.create_draft()
        self.client.force_authenticate(None)
        response = self.client.get(self.detail_url(application_id))
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_user_without_verified_identity_is_rejected(self):
        application_id = self.create_draft()
        self.client.force_authenticate(create_user())
        response = self.client.get(self.detail_url(application_id))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_other_guardians_application_is_not_found(self):
        application_id = self.create_draft()
        self.client.force_authenticate(create_user("010101-0101"))
        response = self.client.get(self.detail_url(application_id))
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_for_dependant_uses_logged_in_guardian(self):
        url = reverse("preschool-application-for-dependant", kwargs={"dependant_id": self.dependant.pk})
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())

        self.client.force_authenticate(create_user("010101-0101"))
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_for_dependant_assigns_guardian_slots(self):
        other_ssn = "020270-998W"
        self.dependant.guardians.add(Guardian.objects.create(ssn=other_ssn))
        url = reverse("preschool-application-for-dependant", kwargs={"dependant_id": self.dependant.pk})

        # The guardian who opens the application first is h1.
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())
        application = PreschoolApplication.objects.get(pk=response.data["id"])
        self.assertEqual(application.h1_henkilotunnus, GUARDIAN_SSN)
        self.assertEqual(application.h2_henkilotunnus, other_ssn)
        self.assertEqual(response.data["current_guardian"], "h1")

        self.client.force_authenticate(create_user(other_ssn))
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assertEqual(response.data["current_guardian"], "h2")
        response = self.client.get(self.detail_url(response.data["id"]))
        self.assertEqual(response.data["current_guardian"], "h2")

    def create_two_guardian_application(self, **fields):
        other_ssn = "020270-9985"
        self.dependant.guardians.add(Guardian.objects.create(ssn=other_ssn))
        application = PreschoolApplication.objects.create(dependant=self.dependant, h1_henkilotunnus=GUARDIAN_SSN, h2_henkilotunnus=other_ssn, **fields)
        return application, other_ssn

    def test_guardian_sees_only_own_henkilotunnus(self):
        application, other_ssn = self.create_two_guardian_application()

        response = self.client.get(self.detail_url(str(application.pk)))
        self.assertEqual(response.data["h1_henkilotunnus"], GUARDIAN_SSN)
        self.assertEqual(response.data["h2_henkilotunnus"], "")

        self.client.force_authenticate(create_user(other_ssn))
        response = self.client.get(self.detail_url(str(application.pk)))
        self.assertEqual(response.data["h1_henkilotunnus"], "")
        self.assertEqual(response.data["h2_henkilotunnus"], other_ssn)

    def test_guardian_can_edit_other_guardians_unsaved_contact_details(self):
        application, _ = self.create_two_guardian_application()

        body = {"status": "draft", "h1Sahkoposti": "h1@example.com", "h2Sahkoposti": "h2@example.com", "h2Puhelinnumero": "0402222222"}
        response = self.client.put(self.detail_url(str(application.pk)), body, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

        application.refresh_from_db()
        self.assertEqual(application.h2_sahkoposti, "h2@example.com")
        self.assertEqual(application.h2_puhelinnumero, "0402222222")
        # h1 saved their own details, h2's were entered by h1.
        self.assertTrue(application.h1_yhteystiedot_tallennettu)
        self.assertFalse(application.h2_yhteystiedot_tallennettu)

    def test_other_guardian_can_update_details_entered_for_them(self):
        application, other_ssn = self.create_two_guardian_application(h2_sahkoposti="h2@example.com")
        self.client.force_authenticate(create_user(other_ssn))

        body = {"status": "draft", "h2Sahkoposti": "own@example.com"}
        response = self.client.put(self.detail_url(str(application.pk)), body, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assertTrue(response.data["h2_yhteystiedot_tallennettu"])

        application.refresh_from_db()
        self.assertEqual(application.h2_sahkoposti, "own@example.com")

    def test_guardian_cannot_edit_other_guardians_saved_contact_details(self):
        application, other_ssn = self.create_two_guardian_application(h1_sahkoposti="h1@example.com", h1_yhteystiedot_tallennettu=True)
        self.client.force_authenticate(create_user(other_ssn))

        body = {"status": "draft", "h1Sahkoposti": "changed@example.com", "h1Puhelinnumero": "0401111111"}
        response = self.client.put(self.detail_url(str(application.pk)), body, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

        application.refresh_from_db()
        self.assertEqual(application.h1_sahkoposti, "h1@example.com")
        self.assertEqual(application.h1_puhelinnumero, "")


@override_settings(ESIOPETUS_TARGET_YEAR=None)
class PreschoolYearTests(SimpleTestCase):
    def test_next_calendar_year(self):
        self.assertEqual(get_target_preschool_year(date(2026, 11, 19)), 2027)
        self.assertEqual(get_target_preschool_year(date(2027, 1, 1)), 2028)

    @override_settings(ESIOPETUS_TARGET_YEAR=2030)
    def test_setting_overrides(self):
        self.assertEqual(get_target_preschool_year(date(2026, 11, 19)), 2030)

    def test_year_changes_at_helsinki_midnight(self):
        # 2026-12-31 22:30 UTC is already 2027-01-01 in Helsinki.
        with mock.patch("guardian.preschool_year.timezone.now", return_value=datetime(2026, 12, 31, 22, 30, tzinfo=UTC)):
            self.assertEqual(get_target_preschool_year(), 2028)
        with mock.patch("guardian.preschool_year.timezone.now", return_value=datetime(2026, 12, 31, 21, 30, tzinfo=UTC)):
            self.assertEqual(get_target_preschool_year(), 2027)


class MunicipalityTests(SimpleTestCase):
    @override_settings(ESIOPETUS_MUNICIPALITY_NAME="Helsinki", ESIOPETUS_MUNICIPALITY_CODE="")
    def test_name_is_compared_to_postal_district(self):
        self.assertTrue(is_allowed_municipality("", "Helsinki"))
        self.assertTrue(is_allowed_municipality("", " HELSINKI "))
        self.assertFalse(is_allowed_municipality("091", "Espoo"))
        self.assertFalse(is_allowed_municipality("091", ""))
        self.assertFalse(is_allowed_municipality("091", None))

    @override_settings(ESIOPETUS_MUNICIPALITY_NAME="", ESIOPETUS_MUNICIPALITY_CODE="091")
    def test_code_is_compared_to_home_municipality_code(self):
        self.assertTrue(is_allowed_municipality("091", "Espoo"))
        self.assertFalse(is_allowed_municipality("049", "Helsinki"))
        self.assertFalse(is_allowed_municipality("", "Helsinki"))
        self.assertFalse(is_allowed_municipality(None, "Helsinki"))

    @override_settings(ESIOPETUS_MUNICIPALITY_NAME="Helsinki", ESIOPETUS_MUNICIPALITY_CODE="091")
    def test_name_wins_when_both_are_set(self):
        self.assertTrue(is_allowed_municipality("049", "Helsinki"))
        self.assertFalse(is_allowed_municipality("091", "Espoo"))

    @override_settings(ESIOPETUS_MUNICIPALITY_NAME=" ", ESIOPETUS_MUNICIPALITY_CODE="")
    def test_neither_set_is_a_configuration_error(self):
        with self.assertRaises(ImproperlyConfigured):
            is_allowed_municipality("091", "Helsinki")


@override_settings(**ELIGIBILITY_SETTINGS)
class CheckEligibilityTests(SimpleTestCase):
    def dependant(self, **fields) -> Dependant:
        return Dependant(ssn="180121A998X", **{**ELIGIBLE_DEPENDANT, **fields})

    def test_eligible(self):
        self.assertEqual(check_eligibility(self.dependant()), [])

    def test_wrong_age(self):
        self.assertEqual(check_eligibility(self.dependant(date_of_birth=date(2020, 12, 31))), [NOT_PRESCHOOL_AGE])
        self.assertEqual(check_eligibility(self.dependant(date_of_birth=date(2022, 1, 1))), [NOT_PRESCHOOL_AGE])
        self.assertEqual(check_eligibility(self.dependant(date_of_birth=None)), [NOT_PRESCHOOL_AGE])

    def test_wrong_age_is_reported_alone(self):
        dependant = self.dependant(date_of_birth=date(2016, 2, 1), postal_district="ESPOO")
        self.assertEqual(check_eligibility(dependant), [NOT_PRESCHOOL_AGE])

    def test_not_resident(self):
        self.assertEqual(check_eligibility(self.dependant(postal_district="ESPOO")), [NOT_RESIDENT_HELSINKI])
        self.assertEqual(check_eligibility(self.dependant(postal_district="")), [NOT_RESIDENT_HELSINKI])

    def test_explicit_target_year(self):
        self.assertEqual(check_eligibility(self.dependant(), target_year=2028), [NOT_PRESCHOOL_AGE])


@override_settings(**ELIGIBILITY_SETTINGS)
class EligibilityApiTests(APITestCase):
    def setUp(self):
        guardian = Guardian.objects.create(ssn=GUARDIAN_SSN)
        self.dependant = Dependant.objects.create(ssn="180121A998X", **ELIGIBLE_DEPENDANT)
        self.dependant.guardians.add(guardian)
        self.client.force_authenticate(create_user(GUARDIAN_SSN))

    def for_dependant(self):
        return self.client.post(reverse("preschool-application-for-dependant", kwargs={"dependant_id": self.dependant.pk}))

    def update_dependant(self, **fields):
        Dependant.objects.filter(pk=self.dependant.pk).update(**fields)

    def test_draft_is_not_created_for_wrong_age(self):
        self.update_dependant(date_of_birth=date(2016, 2, 1))
        response = self.for_dependant()
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["code"], NOT_PRESCHOOL_AGE)
        self.assertFalse(PreschoolApplication.objects.exists())

    def test_draft_is_not_created_outside_helsinki(self):
        self.update_dependant(postal_district="ESPOO")
        response = self.for_dependant()
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["code"], NOT_RESIDENT_HELSINKI)
        self.assertFalse(PreschoolApplication.objects.exists())

    def test_existing_draft_cannot_be_submitted_when_not_eligible(self):
        application_id = self.for_dependant().json()["id"]
        self.update_dependant(postal_district="ESPOO")

        response = self.client.put(reverse("preschool-application-detail", kwargs={"uuid": application_id}), VALID_SUBMISSION, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["nonFieldErrors"][0]["code"], NOT_RESIDENT_HELSINKI)
        self.assertEqual(PreschoolApplication.objects.get(pk=application_id).status, ApplicationStatus.DRAFT)

    def test_dependant_list_has_eligibility(self):
        other = Dependant.objects.create(ssn="010216-998X", date_of_birth=date(2016, 2, 1), postal_district="HELSINKI")
        other.guardians.add(Guardian.objects.get(ssn=GUARDIAN_SSN))

        response = self.client.get(reverse("vtj:dependants"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        eligibility = {d["ssn"]: d["eligibility"] for d in response.json()["dependants"]}
        self.assertEqual(eligibility["180121A998X"], {"canApply": True, "reasons": [], "targetPreschoolYear": 2027})
        self.assertEqual(eligibility["010216-998X"], {"canApply": False, "reasons": [NOT_PRESCHOOL_AGE], "targetPreschoolYear": 2027})


TRANSLATIONS = {
    "fi": {
        "title": "Esiopetukseen ilmoittautuminen",
        "language": {"fi": "Suomi"},
        "esikatselu": {
            "title": "Esikatselu ja lähetys",
            "alreadySubmitted": "Ilmoittautuminen on lähetetty",
            "lapsenNimi": "Lapsen nimi",
            "lapsenTiedotText": "Tiedot ovat [DVV:ltä](https://dvv.fi).",
            "muutHuoltajatTitle": "Muut huoltajat",
            "muutHuoltajatText": "Muut huoltajat saavat **tiedon**.",
            "sahkoposti": "Sähköpostiosoite",
        },
        "edit": "Muokkaa",
    },
    "sv": {"esikatselu": {"lapsenNimi": "Barnets namn"}},
    "en": {},
}


def fake_get_translations(lang: str) -> dict:
    return TRANSLATIONS[lang]


@mock.patch("guardian.translations.get_translations", side_effect=fake_get_translations)
class PreschoolApplicationPdfTests(APITestCase):
    def setUp(self):
        guardian = Guardian.objects.create(ssn=GUARDIAN_SSN)
        self.dependant = Dependant.objects.create(ssn="010118-9998")
        self.dependant.guardians.add(guardian)
        self.client.force_authenticate(create_user(GUARDIAN_SSN))

    def create_application(self, **fields) -> PreschoolApplication:
        defaults = {
            "dependant": self.dependant,
            "status": ApplicationStatus.SUBMITTED,
            "nimi": "Testi Lapsi",
            "henkilotunnus": "010118-9998",
            "kieli": "fi",
            "h1_nimi": "Huoltaja Yksi",
            "h1_sahkoposti": "huoltaja@example.com",
        }
        return PreschoolApplication.objects.create(**(defaults | fields))

    def pdf_url(self, application: PreschoolApplication) -> str:
        return reverse("preschool-application-pdf", kwargs={"uuid": application.pk})

    def test_download_submitted(self, _):
        application = self.create_application(submitted_at=datetime(2026, 10, 20, 12, tzinfo=UTC))
        response = self.client.get(self.pdf_url(application), {"lang": "sv"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertEqual(response["Content-Disposition"], 'attachment; filename="esiopetusilmoittautuminen_2026-10-20_Testi_Lapsi.pdf"')
        self.assertTrue(response.content.startswith(b"%PDF"))

    def test_filename(self, _):
        # 22:30 UTC is already the next day in Helsinki.
        application = self.create_application(nimi='Äijä  Ö/l*j"y', submitted_at=datetime(2026, 10, 20, 22, 30, tzinfo=UTC))
        self.assertEqual(application_pdf_filename(application), "esiopetusilmoittautuminen_2026-10-21_Äijä_Öljy.pdf")

    def test_filename_non_latin_and_invisible_characters(self, _):
        submitted_at = datetime(2026, 10, 20, 12, tzinfo=UTC)
        cases = {
            "Владимир Петров": "esiopetusilmoittautuminen_2026-10-20_Владимир_Петров.pdf",
            "李 小龙": "esiopetusilmoittautuminen_2026-10-20_李_小龙.pdf",
            # Control characters count as spaces.
            "Testi\tLapsi\n": "esiopetusilmoittautuminen_2026-10-20_Testi_Lapsi.pdf",
            # Format characters (right-to-left override, zero-width joiner, BOM) are dropped.
            "Testi\u202e\u200d\ufeffLapsi": "esiopetusilmoittautuminen_2026-10-20_TestiLapsi.pdf",
        }
        for nimi, expected in cases.items():
            with self.subTest(nimi=nimi):
                application = self.create_application(nimi=nimi, submitted_at=submitted_at)
                self.assertEqual(application_pdf_filename(application), expected)

    def test_filename_max_length(self, _):
        submitted_at = datetime(2026, 10, 20, 12, tzinfo=UTC)
        # "esiopetusilmoittautuminen_2026-10-20_" is 37 characters, leaving 63 for the name.
        filename = application_pdf_filename(self.create_application(nimi="A" * 63 + "B", submitted_at=submitted_at))
        self.assertEqual(filename, "esiopetusilmoittautuminen_2026-10-20_" + "A" * 63 + ".pdf")
        # Counted in characters, not bytes.
        filename = application_pdf_filename(self.create_application(nimi="😀" * 80, submitted_at=submitted_at))
        self.assertEqual(len(filename.removesuffix(".pdf")), 100)
        # No trailing underscore when the cut lands right after one.
        filename = application_pdf_filename(self.create_application(nimi="A" * 62 + " B", submitted_at=submitted_at))
        self.assertEqual(filename, "esiopetusilmoittautuminen_2026-10-20_" + "A" * 62 + ".pdf")

    def test_filename_without_date_and_name(self, _):
        application = self.create_application(nimi="", submitted_at=None)
        self.assertEqual(application_pdf_filename(application), "esiopetusilmoittautuminen.pdf")

    def test_filename_header_with_non_ascii_name(self, _):
        application = self.create_application(nimi="Äijä", submitted_at=datetime(2026, 10, 20, 12, tzinfo=UTC))
        response = self.client.get(self.pdf_url(application))
        self.assertEqual(response["Content-Disposition"], "attachment; filename*=utf-8''esiopetusilmoittautuminen_2026-10-20_%C3%84ij%C3%A4.pdf")

    def test_draft_is_not_found(self, _):
        application = self.create_application(status=ApplicationStatus.DRAFT)
        response = self.client.get(self.pdf_url(application))
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_other_guardians_application_is_not_found(self, _):
        application = self.create_application()
        self.client.force_authenticate(create_user("010101-0101"))
        response = self.client.get(self.pdf_url(application))
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_unsupported_language(self, _):
        response = self.client.get(self.pdf_url(self.create_application()), {"lang": "de"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_translations_unavailable(self, get_translations):
        get_translations.side_effect = TranslationError("down")
        response = self.client.get(self.pdf_url(self.create_application()))
        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)

    def test_html_content(self, _):
        html = render_application_html(self.create_application(h1_henkilotunnus=GUARDIAN_SSN), "fi", GUARDIAN_SSN)
        for text in ["Esiopetukseen ilmoittautuminen", "Testi Lapsi", "010118-9998", "huoltaja@example.com", "Lapsen nimi", "Suomi"]:
            self.assertIn(text, html)
        self.assertInHTML(
            f'<div class="label-value" data-testid="summary-h1-henkilotunnus"><span class="label">esikatselu.henkilotunnus</span><span>{GUARDIAN_SSN}</span></div>',
            html,
        )
        self.assertIn('<a href="https://dvv.fi">DVV:ltä</a>', html)
        self.assertIn("data:image/svg+xml;base64,", html)
        # Left out of the PDF: the step title, edit links, the "already submitted" notification and the empty muut huoltajat.
        for text in ["Esikatselu ja lähetys", "Muokkaa", "Ilmoittautuminen on lähetetty", "Muut huoltajat"]:
            self.assertNotIn(text, html)

    def test_html_muut_huoltajat(self, _):
        application = self.create_application(h1_henkilotunnus=GUARDIAN_SSN, h2_nimi="Huoltaja Kaksi", h2_henkilotunnus="010101-0101")
        html = render_application_html(application, "fi", GUARDIAN_SSN)
        self.assertIn("Muut huoltajat", html)
        self.assertIn("Huoltaja Kaksi", html)
        # Markdown like <MarkdownContent> in Esikatselu.tsx
        self.assertInHTML("<p>Muut huoltajat saavat <strong>tiedon</strong>.</p>", html)

    def test_html_shows_only_viewers_henkilotunnus(self, _):
        application = self.create_application(h1_henkilotunnus=GUARDIAN_SSN, h2_nimi="Huoltaja Kaksi", h2_henkilotunnus="010101-0101")

        html = render_application_html(application, "fi", GUARDIAN_SSN)
        self.assertIn("summary-h1-henkilotunnus", html)
        self.assertNotIn("summary-h2-henkilotunnus", html)
        self.assertNotIn("010101-0101", html)

        html = render_application_html(application, "fi", "010101-0101")
        self.assertIn("summary-h2-henkilotunnus", html)
        self.assertNotIn("summary-h1-henkilotunnus", html)
        self.assertNotIn(GUARDIAN_SSN, html)

    def test_html_escapes_values(self, _):
        html = render_application_html(self.create_application(h1_puhelinnumero="<b>040</b>"), "fi", GUARDIAN_SSN)
        self.assertIn("&lt;b&gt;040&lt;/b&gt;", html)

    def test_html_falls_back_to_finnish_then_key(self, _):
        html = render_application_html(self.create_application(), "sv", GUARDIAN_SSN)
        self.assertIn("Barnets namn", html)
        self.assertIn("Sähköpostiosoite", html)
        self.assertIn("esikatselu.henkilotunnus", html)


@override_settings(LOCIZE_CDN_URL="https://locize.example", LOCIZE_PROJECT_ID="project", LOCIZE_VERSION="latest")
class TranslationsTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    @mock.patch("guardian.translations.requests.get")
    def test_fetches_and_caches(self, get):
        get.return_value.json.return_value = {"esikatselu": {"kieli": "Kieli"}}
        self.assertEqual(Translator("fi")("esikatselu.kieli"), "Kieli")
        Translator("fi")
        get.assert_called_once_with("https://locize.example/project/latest/fi/lomake", timeout=10)

    @mock.patch("guardian.translations.requests.get", side_effect=requests.ConnectionError("down"))
    def test_request_failure(self, _):
        with self.assertRaises(TranslationError):
            Translator("fi")


@override_settings(VETY_API_URL="https://vety.example.fi/api/", VETY_API_TOKEN="secret-token")
class SendApplicationsToVetyTests(TestCase):
    def create_application(self, **fields) -> PreschoolApplication:
        defaults = {
            "status": ApplicationStatus.SUBMITTED,
            "submitted_at": datetime(2026, 1, 15, 10, 0, tzinfo=UTC),
            "henkilotunnus": "010120A9998",
            "nimi": "Lapsi Testi",
            "syntymavuosi": 2020,
            "kieli": "fi",
            "h1_nimi": "Huoltaja Testi",
            "h1_henkilotunnus": GUARDIAN_SSN,
        }
        return PreschoolApplication.objects.create(**{**defaults, **fields})

    def response(self, status_code: int, body: dict | None = None) -> mock.Mock:
        return mock.Mock(status_code=status_code, json=mock.Mock(return_value=body or {}), text="")

    @mock.patch("guardian.vety.requests.put")
    def test_sends_unsent_submitted_applications(self, put):
        put.return_value = self.response(201)
        application = self.create_application(taydentava_varhaiskasvatus_aloitus=date(2026, 8, 1))
        self.create_application(status=ApplicationStatus.DRAFT, submitted_at=None)
        self.create_application(vety_sent_at=datetime(2026, 1, 16, tzinfo=UTC))

        call_command("send_applications_to_vety", stdout=StringIO())

        put.assert_called_once()
        url, kwargs = put.call_args.args[0], put.call_args.kwargs
        self.assertEqual(url, f"https://vety.example.fi/api/ilmoittautuneet/{application.pk}")
        self.assertEqual(kwargs["headers"], {"Authorization": "Token secret-token"})
        self.assertEqual(kwargs["json"]["status"], "submitted")
        self.assertEqual(kwargs["json"]["submitted_at"], "2026-01-15T10:00:00+00:00")
        self.assertEqual(kwargs["json"]["taydentava_varhaiskasvatus_aloitus"], "2026-08-01")
        self.assertEqual(kwargs["json"]["henkilotunnus"], "010120A9998")
        self.assertNotIn("h1_yhteystiedot_tallennettu", kwargs["json"])
        # Unticked checkboxes are sent as False.
        self.assertIs(kwargs["json"]["erityisen_tuen_tarve"], False)
        self.assertIs(kwargs["json"]["laakehoidon_tarve"], False)
        application.refresh_from_db()
        self.assertIsNotNone(application.vety_sent_at)

    @mock.patch("guardian.vety.requests.put")
    def test_failed_application_stays_unsent_and_others_are_sent(self, put):
        failing = self.create_application()
        ok = self.create_application(submitted_at=datetime(2026, 1, 16, tzinfo=UTC))
        put.side_effect = [self.response(400, {"viesti": "Lähetetystä ilmoittautumisesta puuttuu: hoidon_tarve"}), self.response(200)]

        stderr = StringIO()
        with self.assertRaises(CommandError):
            call_command("send_applications_to_vety", stdout=StringIO(), stderr=stderr)

        self.assertIn("puuttuu: hoidon_tarve", stderr.getvalue())
        failing.refresh_from_db()
        ok.refresh_from_db()
        self.assertIsNone(failing.vety_sent_at)
        self.assertIsNotNone(ok.vety_sent_at)

    @mock.patch("guardian.vety.requests.put", side_effect=requests.ConnectionError("down"))
    def test_connection_error_leaves_application_unsent(self, put):
        application = self.create_application()
        with self.assertRaises(CommandError):
            call_command("send_applications_to_vety", stdout=StringIO(), stderr=StringIO())
        application.refresh_from_db()
        self.assertIsNone(application.vety_sent_at)

    @mock.patch("guardian.vety.requests.put")
    def test_rejected_token_stops_the_run(self, put):
        put.return_value = self.response(401)
        self.create_application()
        self.create_application()
        with self.assertRaises(CommandError):
            call_command("send_applications_to_vety", stdout=StringIO(), stderr=StringIO())
        put.assert_called_once()

    @override_settings(VETY_API_URL="")
    @mock.patch("guardian.vety.requests.put")
    def test_missing_configuration_fails(self, put):
        self.create_application()
        with self.assertRaises(CommandError):
            call_command("send_applications_to_vety", stdout=StringIO(), stderr=StringIO())
        put.assert_not_called()

    @mock.patch("guardian.vety.requests.put")
    def test_sent_application_writes_entry(self, put):
        put.return_value = self.response(201)
        application = self.create_application()

        call_command("send_applications_to_vety", stdout=StringIO())

        entry = only_entry(self)
        self.assertEqual(entry.message, "Application sent to vety-data-export-web")
        context = entry.context
        self.assertEqual(context["operation"], "READ")
        self.assertEqual(context["actor"], {"role": "SYSTEM"})
        self.assertEqual(context["target"], {"object_ids": [str(application.pk)]})
        self.assertEqual(context["target_type"], "application")
        self.assertEqual(context["recipient"], "vety-data-export-web")
        serialized = json.dumps(context)
        for ssn in (GUARDIAN_SSN, "010120A9998"):
            self.assertNotIn(ssn, serialized)

    @mock.patch("guardian.vety.requests.put")
    def test_failed_send_writes_no_entry(self, put):
        put.return_value = self.response(400)
        self.create_application()
        with self.assertRaises(CommandError):
            call_command("send_applications_to_vety", stdout=StringIO(), stderr=StringIO())
        self.assertFalse(ResilientLogEntry.objects.exists())

    @mock.patch("guardian.vety.requests.put")
    def test_failed_audit_write_stops_the_run_and_leaves_application_unsent(self, put):
        put.return_value = self.response(201)
        application = self.create_application()
        self.create_application()
        with mock.patch(CREATE_ENTRY, side_effect=RuntimeError("database down")), self.assertRaises(RuntimeError):
            call_command("send_applications_to_vety", stdout=StringIO(), stderr=StringIO())
        put.assert_called_once()
        application.refresh_from_db()
        self.assertIsNone(application.vety_sent_at)


class ConfirmationRecipientsTests(SimpleTestCase):
    def test_skips_blank_and_duplicate_addresses(self):
        cases = [
            (("a@example.com", "b@example.com"), ["a@example.com", "b@example.com"]),
            (("a@example.com", ""), ["a@example.com"]),
            (("A@example.com", " a@example.com "), ["A@example.com"]),
            (("", ""), []),
        ]
        for (h1, h2), expected in cases:
            with self.subTest(h1=h1, h2=h2):
                self.assertEqual(confirmation_recipients(PreschoolApplication(h1_sahkoposti=h1, h2_sahkoposti=h2)), expected)

    def test_one_failed_recipient_does_not_stop_the_other(self):
        application = PreschoolApplication(h1_sahkoposti="a@example.com", h2_sahkoposti="b@example.com")
        with (
            mock.patch("guardian.emails.EmailMultiAlternatives.send", side_effect=[OSError("SMTP down"), 1]),
            self.assertLogs("guardian.emails", "ERROR") as logs,
        ):
            self.assertEqual(send_submission_confirmation(application), 1)
        self.assertNotIn("a@example.com", logs.output[0])

    def test_sends_html_with_plain_text_alternative(self):
        application = PreschoolApplication(h1_sahkoposti="a@example.com")
        self.assertEqual(send_submission_confirmation(application), 1)
        [message] = mail.outbox
        assert isinstance(message, mail.EmailMultiAlternatives)
        self.assertIn(CONFIRMATION_CONTEXT["e_services_url_fi"], message.body)
        [(html, mimetype)] = message.alternatives
        self.assertEqual(mimetype, "text/html")
        assert isinstance(html, str)
        self.assertIn(f'href="{CONFIRMATION_CONTEXT["e_services_url_fi"]}"', html)
        self.assertIn(f'href="mailto:{CONFIRMATION_CONTEXT["contact_email"]}"', html)


@override_settings(**ELIGIBILITY_SETTINGS)
@mock.patch("guardian.translations.get_translations", side_effect=fake_get_translations)
class ApplicationAuditTests(APITestCase):
    """Audit entries of the application endpoints (core/audit.py)."""

    def setUp(self):
        guardian = Guardian.objects.create(ssn=GUARDIAN_SSN)
        self.dependant = Dependant.objects.create(ssn=CHILD_SSN, **ELIGIBLE_DEPENDANT)
        self.dependant.guardians.add(guardian)
        self.user = create_user(GUARDIAN_SSN)
        self.client.force_authenticate(self.user)

    def create_application(self, **fields) -> PreschoolApplication:
        defaults = {"dependant": self.dependant, "henkilotunnus": CHILD_SSN, "h1_henkilotunnus": GUARDIAN_SSN}
        return PreschoolApplication.objects.create(**(defaults | fields))

    def for_dependant_url(self) -> str:
        return reverse("preschool-application-for-dependant", kwargs={"dependant_id": self.dependant.pk})

    def detail_url(self, application: PreschoolApplication) -> str:
        return reverse("preschool-application-detail", kwargs={"uuid": application.pk})

    def assert_only_entry(self, operation: str, message: str, application_id: object) -> None:
        entry = only_entry(self)
        self.assertEqual(entry.message, message)
        context = entry.context
        self.assertEqual(context["operation"], operation)
        self.assertEqual(context["actor"]["role"], "OWNER")
        self.assertEqual(context["actor"]["uuid"], str(self.user.uuid))
        self.assertEqual(context["target"]["object_ids"], [str(application_id)])
        self.assertEqual(context["target_type"], "application")
        serialized = json.dumps(context)
        for ssn in (GUARDIAN_SSN, CHILD_SSN):
            self.assertNotIn(ssn, serialized)

    def test_creating_draft(self, _):
        response = self.client.post(self.for_dependant_url())
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())
        self.assert_only_entry("CREATE", "Application created", response.data["id"])

    def test_opening_existing_application_through_for_dependant(self, _):
        application = self.create_application()
        response = self.client.post(self.for_dependant_url())
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assert_only_entry("READ", "Application opened", application.pk)

    def test_opening_application(self, _):
        application = self.create_application()
        response = self.client.get(self.detail_url(application))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assert_only_entry("READ", "Application opened", application.pk)

    def test_saving_draft(self, _):
        application = self.create_application()
        response = self.client.put(self.detail_url(application), {"status": "draft", "kieli": "fi"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assert_only_entry("UPDATE", "Application saved", application.pk)

    def test_submitting(self, _):
        application = self.create_application()
        response = self.client.put(self.detail_url(application), VALID_SUBMISSION, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assert_only_entry("UPDATE", "Application submitted", application.pk)

    def test_downloading_pdf(self, _):
        application = self.create_application(status=ApplicationStatus.SUBMITTED, kieli="fi")
        response = self.client.get(reverse("preschool-application-pdf", kwargs={"uuid": application.pk}))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assert_only_entry("READ", "Application PDF downloaded", application.pk)

    def test_failed_audit_write_rolls_back_creation(self, _):
        with mock.patch(CREATE_ENTRY, side_effect=RuntimeError("database down")), self.assertRaises(RuntimeError):
            self.client.post(self.for_dependant_url())
        self.assertFalse(PreschoolApplication.objects.exists())

    def test_failed_audit_write_rolls_back_submission_and_sends_no_email(self, _):
        application = self.create_application()
        with mock.patch(CREATE_ENTRY, side_effect=RuntimeError("database down")), self.assertRaises(RuntimeError):
            self.client.put(self.detail_url(application), VALID_SUBMISSION, format="json")
        application.refresh_from_db()
        self.assertEqual(application.status, ApplicationStatus.DRAFT)
        self.assertEqual(mail.outbox, [])

    def test_failed_audit_write_fails_reads(self, _):
        application = self.create_application(status=ApplicationStatus.SUBMITTED, kieli="fi")
        for url in (self.detail_url(application), reverse("preschool-application-pdf", kwargs={"uuid": application.pk})):
            with self.subTest(url=url), mock.patch(CREATE_ENTRY, side_effect=RuntimeError("database down")), self.assertRaises(RuntimeError):
                self.client.get(url)

    def test_refused_requests_write_no_entry(self, _):
        application = self.create_application()
        # Validation error: submitting without the required fields.
        self.assertEqual(self.client.put(self.detail_url(application), {"status": "submitted"}, format="json").status_code, status.HTTP_400_BAD_REQUEST)
        # A draft has no PDF.
        self.assertEqual(self.client.get(reverse("preschool-application-pdf", kwargs={"uuid": application.pk})).status_code, status.HTTP_404_NOT_FOUND)
        # Another guardian's application looks nonexistent.
        self.client.force_authenticate(create_user("010101-0101"))
        self.assertEqual(self.client.get(self.detail_url(application)).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(self.client.post(self.for_dependant_url()).status_code, status.HTTP_404_NOT_FOUND)

        self.assertFalse(ResilientLogEntry.objects.exists())


@override_settings(**ELIGIBILITY_SETTINGS)
class PortalConfigTests(APITestCase):
    def setUp(self):
        guardian = Guardian.objects.create(ssn=GUARDIAN_SSN)
        self.dependant = Dependant.objects.create(ssn=CHILD_SSN, **ELIGIBLE_DEPENDANT)
        self.dependant.guardians.add(guardian)
        self.client.force_authenticate(create_user(GUARDIAN_SSN))

    def set_min_date(self, value: date | None) -> None:
        config = PortalConfig.load()
        config.taydentava_varhaiskasvatus_aloitus_min = value
        config.save()

    def put_aloitus(self, value: str):
        application = PreschoolApplication.objects.create(dependant=self.dependant, h1_henkilotunnus=GUARDIAN_SSN)
        url = reverse("preschool-application-detail", kwargs={"uuid": application.pk})
        return self.client.put(url, {"taydentavaVarhaiskasvatusAloitus": value}, format="json")

    def test_get_config_without_value(self):
        response = self.client.get(reverse("portal-config"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {"taydentavaVarhaiskasvatusAloitusMin": None})

    def test_get_config_with_value(self):
        self.set_min_date(date(2027, 8, 1))
        response = self.client.get(reverse("portal-config"))
        self.assertEqual(response.json(), {"taydentavaVarhaiskasvatusAloitusMin": "2027-08-01"})

    def test_get_config_requires_verified_identity(self):
        self.client.force_authenticate(create_user())
        response = self.client.get(reverse("portal-config"))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_only_one_row_allowed(self):
        PortalConfig.load()
        PortalConfig.load()
        self.assertEqual(PortalConfig.objects.count(), 1)
        with self.assertRaises(IntegrityError), transaction.atomic():
            PortalConfig.objects.create(id=2)

    def test_aloitus_before_min_is_rejected(self):
        self.set_min_date(date(2027, 8, 1))
        response = self.put_aloitus("2027-07-31")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["taydentavaVarhaiskasvatusAloitus"][0]["code"], "min_date")

    def test_aloitus_on_min_is_accepted(self):
        self.set_min_date(date(2027, 8, 1))
        response = self.put_aloitus("2027-08-01")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_aloitus_without_min_is_accepted(self):
        response = self.put_aloitus("2020-01-01")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_set_portal_config_command(self):
        out = StringIO()
        call_command("set_portal_config", "taydentava_varhaiskasvatus_aloitus_min=2027-08-01", stdout=out)
        self.assertEqual(PortalConfig.load().taydentava_varhaiskasvatus_aloitus_min, date(2027, 8, 1))
        call_command("set_portal_config", "taydentava_varhaiskasvatus_aloitus_min=none", stdout=out)
        self.assertIsNone(PortalConfig.load().taydentava_varhaiskasvatus_aloitus_min)

    def test_set_portal_config_command_shows_values(self):
        self.set_min_date(date(2027, 8, 1))
        out = StringIO()
        call_command("set_portal_config", stdout=out)
        self.assertIn("taydentava_varhaiskasvatus_aloitus_min: 2027-08-01", out.getvalue())

    def test_set_portal_config_command_rejects_bad_input(self):
        for arg in ["taydentava_varhaiskasvatus_aloitus_min=1.8.2027", "unknown=1", "created_at=none", "no_equals_sign"]:
            with self.subTest(arg=arg), self.assertRaises(CommandError):
                call_command("set_portal_config", arg, stdout=StringIO())
