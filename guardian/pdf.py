"""
Renders the application as a PDF with WeasyPrint, looking like the frontend's Esikatselu step
(vety-guardian-portal-front/src/components/application-form/steps/Esikatselu.tsx).

The texts come from Locize (see translations.py), the styles and logo from guardian/static/guardian/pdf/.
The logo is inlined into the HTML and the styles are passed to WeasyPrint as a string, and WeasyPrint may only read data: URLs,
so it never touches files or the network.
"""

from __future__ import annotations

import base64
import re
import unicodedata
from pathlib import Path
from zoneinfo import ZoneInfo

from django.template.loader import render_to_string
from django.utils import timezone
from weasyprint import CSS, HTML
from weasyprint.urls import URLFetcher

from .models.application import PreschoolApplication
from .translations import Translator

ASSETS_DIR = Path(__file__).resolve().parent / "static" / "guardian" / "pdf"

# Same as the site header (vety-guardian-portal-front/src/App.tsx): Swedish logo for sv, Finnish otherwise.
# See guardian/static/guardian/pdf/README.md for where to download the latest logo files.
LOGOS = {"sv": "helsinki-sv-m-black.svg"}
DEFAULT_LOGO = "helsinki-fi-m-black.svg"

# The server runs in UTC; the date in the file name is the guardian's local date.
HELSINKI_TZ = ZoneInfo("Europe/Helsinki")
# Max length of the file name without ".pdf", in characters (Unicode code points).
FILENAME_MAX_LENGTH = 100
# Characters not allowed in Windows file names.
FILENAME_FORBIDDEN_CHARS = re.compile(r'[\\/:*?"<>|]')


def _filename_part(text: str) -> str:
    """Control characters (tab, newline...) count as spaces, invisible format characters (bidi overrides,
    zero-width characters...) and characters not allowed in file names are dropped, spaces become underscores."""
    chars = []
    for c in text:
        category = unicodedata.category(c)
        if category == "Cc":
            chars.append(" ")
        elif category != "Cf":
            chars.append(c)
    return "_".join(FILENAME_FORBIDDEN_CHARS.sub("", "".join(chars)).split())


def _logo_data_uri(lang: str) -> str:
    svg = (ASSETS_DIR / LOGOS.get(lang, DEFAULT_LOGO)).read_bytes()
    return f"data:image/svg+xml;base64,{base64.b64encode(svg).decode()}"


def render_application_html(application: PreschoolApplication, lang: str, viewer_ssn: str) -> str:
    t = Translator(lang)

    # Mirrors the `laajuus` list in Esikatselu.tsx.
    laajuus = (
        [t(f"vakaOptions.{value}") for value in (application.hoidon_tarve, application.palvelun_tarve) if value]
        if application.taydentava_varhaiskasvatus
        else []
    )
    arkipoissaolot = str(application.arkipoissaolot_lkm) if application.taydentava_varhaiskasvatus and application.arkipoissaolot_lkm is not None else None

    context = {
        "t": t,
        "lang": lang,
        "application": application,
        "current_guardian": application.guardian_slot(viewer_ssn),
        "laajuus": laajuus,
        "arkipoissaolot": arkipoissaolot,
        "logo": _logo_data_uri(lang),
    }
    return render_to_string("guardian/application_pdf.html", context)


def application_pdf_filename(application: PreschoolApplication) -> str:
    """
    E.g. "esiopetusilmoittautuminen_2026-10-20_Testi_Lapsi.pdf": the submission date in Helsinki time and the child's name,
    cut to FILENAME_MAX_LENGTH characters before ".pdf".
    Keep in sync with pdfFilename in vety-guardian-portal-front/src/components/pdf-download-button/PdfDownloadButton.tsx
    """
    parts = ["esiopetusilmoittautuminen"]
    if application.submitted_at:
        parts.append(timezone.localtime(application.submitted_at, HELSINKI_TZ).date().isoformat())
    name = _filename_part(application.nimi)
    if name:
        parts.append(name)
    return "_".join(parts)[:FILENAME_MAX_LENGTH].rstrip("_") + ".pdf"


def render_application_pdf(application: PreschoolApplication, lang: str, viewer_ssn: str) -> bytes:
    html = render_application_html(application, lang, viewer_ssn)
    url_fetcher = URLFetcher(allowed_protocols={"data"})
    # Passed to WeasyPrint instead of a <style> in the template, which would need autoescaping turned off.
    stylesheet = CSS(string=(ASSETS_DIR / "application_pdf.css").read_text(encoding="utf-8"), url_fetcher=url_fetcher)
    return HTML(string=html, url_fetcher=url_fetcher).write_pdf(stylesheets=[stylesheet])  # pyright: ignore[reportReturnType]
