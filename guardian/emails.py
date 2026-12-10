from __future__ import annotations

import logging

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string

from .models.application import PreschoolApplication

logger = logging.getLogger(__name__)

SUBJECT = "Kiitos ilmoittautumisesta esiopetukseen 2027-2028!"

CONFIRMATION_CONTEXT = {
    "subject": SUBJECT,
    "e_services_url_fi": "https://www.hel.fi/fi/kasvatus-ja-koulutus/varhaiskasvatus/sahkoinen-asiointi-ja-yhteystiedot/sahkoinen-asiointi",
    "e_services_url_sv": "https://www.hel.fi/sv/fostran-och-utbildning/smabarnspedagogik/elektronisk-arendehantering-och-kontaktuppgifter/elektronisk-arendehantering",
    "e_services_url_en": "https://www.hel.fi/en/childhood-and-education/early-childhood-education/e-service-and-contact-information/e-service",
    "contact_email": "varepalveluohjaus@hel.fi",
    "contact_phone_tel_fi": "09 310 80488",
    "contact_phone_tel_sv": "09 310 80488",
    "contact_phone_tel_en": "+358 9 310 80488",
}


def confirmation_recipients(application: PreschoolApplication) -> list[str]:
    recipients: list[str] = []
    for email in (application.h1_sahkoposti, application.h2_sahkoposti):
        email = email.strip()
        if email and email.lower() not in (r.lower() for r in recipients):
            recipients.append(email)
    return recipients


def send_submission_confirmation(application: PreschoolApplication) -> int:
    text_body = render_to_string("guardian/email/submission_confirmation.txt", CONFIRMATION_CONTEXT)
    html_body = render_to_string("guardian/email/submission_confirmation.html", CONFIRMATION_CONTEXT)
    sent = 0
    for recipient in confirmation_recipients(application):
        message = EmailMultiAlternatives(subject=SUBJECT, body=text_body, from_email=settings.DEFAULT_FROM_EMAIL, to=[recipient])
        message.attach_alternative(html_body, "text/html")
        try:
            sent += message.send()
        except Exception:
            logger.exception(f"Confirmation email for application {application.pk} could not be sent")
    return sent
