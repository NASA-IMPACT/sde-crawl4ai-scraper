"""Challenge-page detection (log only)."""

from __future__ import annotations

import re

BLOCK_TITLE = re.compile(
    r"(attention required|just a moment|access denied|captcha|"
    r"verify you are human|security check|bot detection|are you a robot)",
    re.I,
)

CHALLENGE_MARKERS = (
    "cf-browser-verification",
    "challenge-platform",
    "turnstile",
    "g-recaptcha",
    "hcaptcha",
    "data-sitekey",
)


def _visible_len(html: str) -> int:
    text = re.sub(r"<script[\s\S]*?</script>", " ", html or "", flags=re.I)
    text = re.sub(r"<style[\s\S]*?</style>", " ", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    return len(re.sub(r"\s+", " ", text).strip())


def is_challenge_page(title: str, html: str) -> tuple[bool, str]:
    if title and BLOCK_TITLE.search(title):
        return True, "challenge_title"

    lower = (html or "").lower()
    visible = _visible_len(lower)
    for marker in CHALLENGE_MARKERS:
        if marker not in lower:
            continue
        # CF widgets appear on real SPAs (Cosmic DS Artemis). An interstitial
        # has the marker, almost no visible text, and no real document title.
        if visible < 800 and (not title or BLOCK_TITLE.search(title)):
            return True, f"challenge_marker:{marker}"
    return False, ""
