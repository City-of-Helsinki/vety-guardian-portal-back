from __future__ import annotations

import copy
from collections.abc import Sequence
from typing import Any

from django.core.mail import EmailMessage
from django.core.mail.backends.smtp import EmailBackend as SMTPEmailBackend


class RedirectingEmailBackend(SMTPEmailBackend):
    """
    SMTP backend that sends every message to `redirect_to` instead of its real recipients.
    For dev and test environments, whose applications have made-up guardian addresses. Never use in production.

    The original recipients are kept in the subject and in the X-Original-To header.
    """

    def __init__(self, *, redirect_to: Sequence[str], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        if not redirect_to:
            raise ValueError("redirect_to must contain at least one address.")
        self.redirect_to = list(redirect_to)

    def send_messages(self, email_messages: Sequence[EmailMessage]) -> int:
        return super().send_messages([self.redirect(message) for message in email_messages])

    def redirect(self, message: EmailMessage) -> EmailMessage:
        original = ", ".join([*message.to, *message.cc, *message.bcc])
        redirected = copy.copy(message)
        redirected.to = list(self.redirect_to)
        redirected.cc = []
        redirected.bcc = []
        redirected.extra_headers = {**message.extra_headers, "X-Original-To": original}
        redirected.subject = f"[{original}] {message.subject}"
        return redirected
