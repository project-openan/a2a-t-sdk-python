"""Region-profile rendering of the demonstration request.

The example request and the Task-T must name the same vendor values. This helper renders the
example text once; the client then sends that exact text, so the page and the wire agree. Request
sites are the operator's text and are never rewritten from configuration.
"""

from __future__ import annotations


def apply_region_profile_text(
    text: str,
    *,
    old_region: str,
    region: str,
) -> str:
    """Replace the neutral demo region with the configured vendor region."""
    if not text:
        return text
    if old_region and region and old_region != region:
        return text.replace(old_region, region)
    return text


__all__ = ["apply_region_profile_text"]
