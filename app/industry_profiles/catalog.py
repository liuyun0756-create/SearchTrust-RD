"""Immutable edition pinned by the v26 report schema; no remote profile lookup."""
import json
import re
from pathlib import Path

CATALOG = json.loads(Path(__file__).with_name("edition1.json").read_text())


def profile_id(country, terms):
    profile = CATALOG["plumbing_hvac"]
    words = " ".join(terms).casefold()
    if country in profile["countries"] and any(
        re.search(r"\b" + re.escape(term) + r"\b", words)
        for line in profile["lines"] for term in line["signals"]
    ):
        return "plumbing_hvac"
    return "generic"
