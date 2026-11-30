import base64
import json
import time
import uuid
from importlib.metadata import version
from unittest import mock

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from django.test import SimpleTestCase, override_settings
from django.urls import reverse
from helusers.jwt import JWT as HelusersJWT
from jwt.algorithms import RSAAlgorithm
from resilient_logger.models import ResilientLogEntry
from rest_framework import status
from rest_framework.test import APITestCase

from core.test_audit import CREATE_ENTRY, only_entry
from guardian.models.application import ApplicationStatus, PreschoolApplication
from vtj.models import Dependant, Guardian

from .models import CustomUser
from .profile import ProfileError

PROFILE_UUID = "6b4ba7a5-7f3e-4a62-9b6d-2a8c1f0e3d11"

PROFILE_RESPONSE = {
    "data": {
        "myProfile": {
            "id": base64.b64encode(f"ProfileNode:{PROFILE_UUID}".encode()).decode(),
            "verifiedPersonalInformation": {
                "firstName": "Parent",
                "lastName": "Example",
                "nationalIdentificationNumber": "010170-999X",
            },
            "primaryEmail": {"email": "parent@example.com"},
            "primaryPhone": {"phone": "+358401234567"},
        }
    }
}


def profile_response(body: dict) -> mock.Mock:
    response = mock.Mock()
    response.json.return_value = body
    return response


@mock.patch("authentication.views.validate_profile_token")
@mock.patch("authentication.profile.requests.post")
class IdentityViewTests(APITestCase):
    url = reverse("auth-identity")

    def setUp(self):
        self.user = CustomUser.objects.create(uuid=uuid.uuid4())
        self.client.force_authenticate(self.user)

    def test_stores_national_identification_number(self, post, validate):
        post.return_value = profile_response(PROFILE_RESPONSE)
        response = self.client.post(self.url, {"profileApiToken": "token"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assertEqual(
            response.json(),
            {"firstName": "Parent", "lastName": "Example", "email": "parent@example.com", "phone": "+358401234567"},
        )
        validate.assert_called_once_with("token", str(self.user.uuid))
        self.user.refresh_from_db()
        self.assertEqual(self.user.national_identification_number, "010170-999X")
        self.assertEqual(self.user.helsinki_profile_id, uuid.UUID(PROFILE_UUID))

    @override_settings(VTJ_MOCK_ENABLED=True)
    @mock.patch.dict("authentication.views.LOGIN_SSN_ALIASES", {"010170-999X": "011190-TP01"})
    def test_stores_aliased_ssn_when_vtj_mock_enabled(self, post, validate):
        post.return_value = profile_response(PROFILE_RESPONSE)
        response = self.client.post(self.url, {"profileApiToken": "token"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.user.refresh_from_db()
        self.assertEqual(self.user.national_identification_number, "011190-TP01")

    @override_settings(VTJ_MOCK_ENABLED=False)
    @mock.patch.dict("authentication.views.LOGIN_SSN_ALIASES", {"010170-999X": "011190-TP01"})
    def test_ignores_aliases_when_vtj_mock_disabled(self, post, validate):
        post.return_value = profile_response(PROFILE_RESPONSE)
        self.client.post(self.url, {"profileApiToken": "token"}, format="json")

        self.user.refresh_from_db()
        self.assertEqual(self.user.national_identification_number, "010170-999X")

    def test_rejects_unexpected_profile_id(self, post, validate):
        body = {"data": {"myProfile": {**PROFILE_RESPONSE["data"]["myProfile"], "id": "not-a-global-id"}}}
        post.return_value = profile_response(body)
        response = self.client.post(self.url, {"profileApiToken": "token"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_502_BAD_GATEWAY)
        self.user.refresh_from_db()
        self.assertIsNone(self.user.helsinki_profile_id)

    def test_requires_strong_authentication(self, post, validate):
        post.return_value = profile_response({"data": {"myProfile": {"verifiedPersonalInformation": None}}})
        response = self.client.post(self.url, {"profileApiToken": "token"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.user.refresh_from_db()
        self.assertEqual(self.user.national_identification_number, "")

    def test_rejects_invalid_profile_token(self, post, validate):
        validate.side_effect = ProfileError("Profile API token belongs to another user")
        response = self.client.post(self.url, {"profileApiToken": "token"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        post.assert_not_called()

    def test_profile_errors(self, post, validate):
        post.return_value = profile_response({"errors": [{"message": "PERMISSION_DENIED"}]})
        response = self.client.post(self.url, {"profileApiToken": "token"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_502_BAD_GATEWAY)

    def test_unauthenticated(self, post, validate):
        self.client.force_authenticate(None)
        response = self.client.post(self.url, {"profileApiToken": "token"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_new_identity_writes_update_entry(self, post, validate):
        post.return_value = profile_response(PROFILE_RESPONSE)
        self.client.post(self.url, {"profileApiToken": "token"}, format="json")

        entry = only_entry(self)
        self.assertEqual(entry.message, "Identity updated")
        context = entry.context
        self.assertEqual(context["operation"], "UPDATE")
        self.assertEqual(context["actor"]["role"], "OWNER")
        self.assertEqual(context["actor"]["uuid"], str(self.user.uuid))
        self.assertEqual(context["target"]["object_ids"], [str(self.user.uuid)])
        self.assertEqual(context["target_type"], "user")
        self.assertEqual(context["helsinki_profile_id"], PROFILE_UUID)
        self.assertNotIn("010170-999X", json.dumps(context))

    def test_unchanged_identity_writes_read_entry(self, post, validate):
        self.user.national_identification_number = "010170-999X"
        self.user.helsinki_profile_id = uuid.UUID(PROFILE_UUID)
        self.user.save()
        post.return_value = profile_response(PROFILE_RESPONSE)
        self.client.post(self.url, {"profileApiToken": "token"}, format="json")

        entry = only_entry(self)
        self.assertEqual(entry.message, "Identity verified")
        self.assertEqual(entry.context["operation"], "READ")

    def test_failed_audit_write_rolls_back_identity(self, post, validate):
        post.return_value = profile_response(PROFILE_RESPONSE)
        with mock.patch(CREATE_ENTRY, side_effect=RuntimeError("database down")), self.assertRaises(RuntimeError):
            self.client.post(self.url, {"profileApiToken": "token"}, format="json")

        self.user.refresh_from_db()
        self.assertEqual(self.user.national_identification_number, "")
        self.assertIsNone(self.user.helsinki_profile_id)

    def test_refused_request_writes_no_entry(self, post, validate):
        post.return_value = profile_response({"data": {"myProfile": {"verifiedPersonalInformation": None}}})
        self.client.post(self.url, {"profileApiToken": "token"}, format="json")

        self.assertFalse(ResilientLogEntry.objects.exists())


TOKEN_AUDIENCE = "vety-api-test"
SIGNING_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
JWKS = {"keys": [{**RSAAlgorithm.to_jwk(SIGNING_KEY.public_key(), as_dict=True), "kid": "test"}]}


def signed_token(iat_offset: int) -> str:
    now = int(time.time())
    claims = {"iat": now + iat_offset, "exp": now + 300, "aud": TOKEN_AUDIENCE, "sub": "user"}
    return jwt.encode(claims, SIGNING_KEY, algorithm="RS256", headers={"kid": "test"})


@override_settings(OIDC_API_TOKEN_AUTH_LEEWAY=10)
class TokenClockSkewTests(SimpleTestCase):
    """
    Tunnistus's clock may run slightly ahead of ours, so a fresh token's iat can be in our future.

    Note: HelusersJWT (helusers.jwt.JWT) does not use PyJWT directly. AuthenticationConfig.ready() overwrites
    helusers.jwt.pyjwt with the leeway wrapper from authentication/jwt_leeway.py, so these tests
    exercise that wrapper. The module-level `jwt` in this file is still plain PyJWT.
    """

    def test_accepts_token_issued_slightly_in_the_future(self):
        HelusersJWT(signed_token(iat_offset=1)).validate(JWKS, TOKEN_AUDIENCE)

    def test_rejects_token_issued_beyond_leeway(self):
        with self.assertRaises(jwt.ImmatureSignatureError):
            HelusersJWT(signed_token(iat_offset=60)).validate(JWKS, TOKEN_AUDIENCE)

    @override_settings(OIDC_API_TOKEN_AUTH_LEEWAY=0)
    def test_without_leeway_rejects_token_issued_in_the_future(self):
        # signed_token rounds the time down to a whole second, so iat_offset=1 can be only milliseconds ahead and
        # already past when validated. A larger offset stays in the future even on a slow run.
        with self.assertRaises(jwt.ImmatureSignatureError):
            HelusersJWT(signed_token(iat_offset=30)).validate(JWKS, TOKEN_AUDIENCE)

    def test_reminder_to_recheck_leeway_wrapper_on_helusers_upgrade(self):
        # jwt_leeway.py patches helusers internals. After a helusers upgrade, check whether helusers now has
        # a leeway setting of its own (then remove jwt_leeway.py) and whether it still uses PyJWT the same way,
        # then update the version here. PyJWT upgrades are covered by the behaviour tests above.
        self.assertEqual(
            version("django-helusers"),
            "1.3.0",
            "helusers was upgraded: recheck authentication/jwt_leeway.py (see this test's comment)",
        )


GDPR_QUERY_SCOPE = "gdprquery"
GDPR_DELETE_SCOPE = "gdprdelete"


def gdpr_token(*scopes: str) -> mock.Mock:
    """request.auth with the given API scopes (helusers ApiTokenAuthentication's ApiAuthorization)."""
    token = mock.Mock()
    token.has_api_scopes.side_effect = lambda *required: all(scope in scopes for scope in required)
    return token


def find_child(node: dict, key: str) -> dict:
    return next(child for child in node["children"] if child["key"] == key)


@override_settings(GDPR_API_QUERY_SCOPE=GDPR_QUERY_SCOPE, GDPR_API_DELETE_SCOPE=GDPR_DELETE_SCOPE)
class GdprApiTests(APITestCase):
    guardian_ssn = "010170-999X"

    def setUp(self):
        self.user = CustomUser.objects.create(
            uuid=uuid.uuid4(), username="guardian", national_identification_number=self.guardian_ssn, helsinki_profile_id=uuid.uuid4()
        )
        self.url = reverse("helsinki_gdpr:gdpr_v1", kwargs={"uuid": self.user.uuid})
        guardian = Guardian.objects.create(ssn=self.guardian_ssn, last_name="Example")
        dependant = Dependant.objects.create(ssn="010118-9998")
        dependant.guardians.add(guardian)
        self.application = PreschoolApplication.objects.create(
            dependant=dependant, h1_henkilotunnus=self.guardian_ssn, h1_sahkoposti="parent@example.com", status=ApplicationStatus.SUBMITTED
        )
        self.draft = PreschoolApplication.objects.create(h2_henkilotunnus=self.guardian_ssn)
        self.other_application = PreschoolApplication.objects.create(h1_henkilotunnus="010180-9997")

    def test_query_returns_user_applications_and_guardian(self):
        self.client.force_authenticate(self.user, token=gdpr_token(GDPR_QUERY_SCOPE))
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        body = response.json()
        self.assertEqual(body["key"], "CUSTOMUSER")
        self.assertIn({"key": "NATIONAL_IDENTIFICATION_NUMBER", "value": self.guardian_ssn}, body["children"])
        applications = find_child(body, "PRESCHOOLAPPLICATIONS")["children"]
        self.assertEqual([find_child(application, "ID")["value"] for application in applications], [str(self.application.pk), str(self.draft.pk)])
        self.assertIn({"key": "H1_SAHKOPOSTI", "value": "parent@example.com"}, applications[0]["children"])
        guardians = find_child(body, "GUARDIANS")["children"]
        self.assertIn({"key": "LAST_NAME", "value": "Example"}, guardians[0]["children"])

    def test_query_without_verified_identity_returns_only_user(self):
        self.user.national_identification_number = ""
        self.user.save()
        self.client.force_authenticate(self.user, token=gdpr_token(GDPR_QUERY_SCOPE))
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn("PRESCHOOLAPPLICATIONS", [child["key"] for child in response.json()["children"]])

    def test_query_requires_query_scope(self):
        self.client.force_authenticate(self.user, token=gdpr_token(GDPR_DELETE_SCOPE))
        self.assertEqual(self.client.get(self.url).status_code, status.HTTP_403_FORBIDDEN)

    def test_other_users_data_is_forbidden(self):
        other = CustomUser.objects.create(uuid=uuid.uuid4(), username="other")
        self.client.force_authenticate(other, token=gdpr_token(GDPR_QUERY_SCOPE, GDPR_DELETE_SCOPE))

        self.assertEqual(self.client.get(self.url).status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.delete(self.url).status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(CustomUser.objects.filter(pk=self.user.pk).exists())

    def test_delete_removes_user_and_keeps_applications(self):
        self.client.force_authenticate(self.user, token=gdpr_token(GDPR_DELETE_SCOPE))
        response = self.client.delete(self.url)

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(CustomUser.objects.filter(pk=self.user.pk).exists())
        self.assertEqual(PreschoolApplication.objects.count(), 3)
        self.assertTrue(Guardian.objects.filter(ssn=self.guardian_ssn).exists())

    def test_delete_dry_run_keeps_user(self):
        self.client.force_authenticate(self.user, token=gdpr_token(GDPR_DELETE_SCOPE))
        response = self.client.delete(f"{self.url}?dry_run=true")

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertTrue(CustomUser.objects.filter(pk=self.user.pk).exists())

    def test_delete_requires_delete_scope(self):
        self.client.force_authenticate(self.user, token=gdpr_token(GDPR_QUERY_SCOPE))
        self.assertEqual(self.client.delete(self.url).status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(CustomUser.objects.filter(pk=self.user.pk).exists())

    def assert_only_system_entry(self, operation: str, message: str) -> None:
        entry = only_entry(self)
        self.assertEqual(entry.message, message)
        context = entry.context
        self.assertEqual(context["operation"], operation)
        self.assertEqual(context["actor"], {"role": "SYSTEM"})
        self.assertEqual(context["target"], {"object_ids": [str(self.user.uuid)]})
        self.assertEqual(context["target_type"], "user")
        self.assertNotIn(self.guardian_ssn, json.dumps(context))

    def test_query_writes_entry(self):
        self.client.force_authenticate(self.user, token=gdpr_token(GDPR_QUERY_SCOPE))
        self.assertEqual(self.client.get(self.url).status_code, status.HTTP_200_OK)
        self.assert_only_system_entry("READ", "GDPR data exported")

    def test_delete_writes_entry(self):
        self.client.force_authenticate(self.user, token=gdpr_token(GDPR_DELETE_SCOPE))
        self.assertEqual(self.client.delete(self.url).status_code, status.HTTP_204_NO_CONTENT)
        self.assert_only_system_entry("DELETE", "GDPR data deleted")

    def test_delete_dry_run_writes_no_entry(self):
        self.client.force_authenticate(self.user, token=gdpr_token(GDPR_DELETE_SCOPE))
        self.client.delete(f"{self.url}?dry_run=true")
        self.assertFalse(ResilientLogEntry.objects.exists())

    def test_failed_audit_write_fails_query(self):
        self.client.force_authenticate(self.user, token=gdpr_token(GDPR_QUERY_SCOPE))
        with mock.patch(CREATE_ENTRY, side_effect=RuntimeError("database down")), self.assertRaises(RuntimeError):
            self.client.get(self.url)

    def test_failed_audit_write_keeps_user(self):
        self.client.force_authenticate(self.user, token=gdpr_token(GDPR_DELETE_SCOPE))
        with mock.patch(CREATE_ENTRY, side_effect=RuntimeError("database down")), self.assertRaises(RuntimeError):
            self.client.delete(self.url)
        self.assertTrue(CustomUser.objects.filter(pk=self.user.pk).exists())

    def test_refused_requests_write_no_entry(self):
        self.client.force_authenticate(self.user, token=gdpr_token())
        self.assertEqual(self.client.get(self.url).status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.delete(self.url).status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(ResilientLogEntry.objects.exists())
