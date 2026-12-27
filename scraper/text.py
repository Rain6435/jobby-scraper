"""HTML-to-plain-text conversion for job descriptions."""

from __future__ import annotations

from scraper.posting_clean import clean_posting_text


def html_to_text(html: str, max_chars: int | None = None) -> str:
    """Clean plain text from HTML, encoded HTML or plain text, optionally truncated.

    The cleaning itself is in scraper/posting_clean.py (standard library only).

    max_chars defaults to None (no truncation). It used to default to 1500,
    which silently capped essentially every description on the boards that
    matter — downstream consumers parse these descriptions for skills and
    requirements, and the requirements section is routinely past the 1500th
    character, so the cap was discarding exactly the text that makes a
    posting useful. Callers that genuinely want a bounded string (a preview,
    a prompt with a token budget) pass max_chars explicitly; storage keeps
    the full text.
    """
    text = clean_posting_text(html)
    if max_chars is not None and len(text) > max_chars:
        text = text[:max_chars].rsplit(" ", 1)[0] + "…"
    return text
