"""Download names that start with who the document is for.

A statement saved as "statement_ACC-060.pdf" is one of fifty such files
in somebody's Downloads or WhatsApp chat; "Zümrüt - statement_ACC-060.pdf"
says whose it is before it is opened. Every customer-facing document —
statement, order sheet, invoice, quote, purchase — names its file here.

Names keep their own letters: the header carries them in its UTF-8 form
(RFC 6266, Django's content_disposition_header), so "Şahin" arrives as
"Şahin", not as "Sahin" or as question marks.
"""
from __future__ import annotations

import re

from django.utils.http import content_disposition_header

# What a file system refuses in a name, and control characters.
_UNSAFE = re.compile(r'[\x00-\x1f\x7f/\\:*?"<>|]+')
# Long enough for a company's full name, short of a path limit.
_MAX_CLIENT = 60


def client_filename(client, name: str) -> str:
    """`name` with the client's name in front: "Zümrüt - order_ORD-1.pdf".

    `client` is a name, or anything whose str() is one; with no name
    the file keeps its own.
    """
    who = re.sub(r"\s+", " ", _UNSAFE.sub(" ", str(client or ""))).strip()
    who = who[:_MAX_CLIENT].strip()
    return f"{who} - {name}" if who else name


def dated_filename(name: str, when=None) -> str:
    """`name` with the moment it was made before its extension:
    "Zümrüt - statement_ACC-060 2026-12-10 11.48 AM.pdf".

    A document's figures are true when it is printed. Saved under a name
    it shares with every earlier copy, an old file opens in its place — a
    phone kept the first download and showed it again (Zümrüt's
    3 November statement passed for December's). The date and time tell
    copies apart, in Downloads and in a chat alike. The time is written
    with a dot, since a file name may not hold a colon. `when` defaults
    to now, local time.
    """
    from django.utils import timezone

    when = when or timezone.localtime()
    hour = when.hour % 12 or 12
    stamp = f"{when:%Y-%m-%d} {hour}.{when:%M} {'AM' if when.hour < 12 else 'PM'}"
    stem, dot, ext = name.rpartition(".")
    if not dot:
        return f"{name} {stamp}"
    return f"{stem} {stamp}.{ext}"


def disposition(filename: str, attachment: bool = False) -> str:
    """The Content-Disposition value for `filename`: opened in a tab, or
    saved when `attachment`."""
    return content_disposition_header(attachment, filename)
