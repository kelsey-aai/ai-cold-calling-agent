"""
Compliance layer for the cold-calling agent.

THIS IS A STARTER. Production deployments must integrate real DNC scrubbing
(federal registry + state registries + your internal suppression list) and
consult legal counsel on TCPA / state consent / GDPR obligations before dialing.
"""

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

# ── Local suppression list (one phone number per line, E.164) ────────────────

SUPPRESSION_FILE = Path(__file__).parent / "suppression.txt"


def load_suppression() -> set[str]:
    if not SUPPRESSION_FILE.exists():
        return set()
    return {
        line.strip()
        for line in SUPPRESSION_FILE.read_text().splitlines()
        if line.strip() and not line.startswith("#")
    }


def add_to_suppression(phone: str) -> None:
    existing = load_suppression()
    if phone in existing:
        return
    with SUPPRESSION_FILE.open("a") as f:
        f.write(phone.strip() + "\n")


# ── DNC scrub (stub) ─────────────────────────────────────────────────────────

def is_on_federal_dnc(phone: str) -> bool:
    """
    Replace with a real DNC registry lookup (e.g. Contact Center Compliance,
    Gryphon, PossibleNOW, or the FTC DNC Registry API).
    """
    # Placeholder: always returns False. DO NOT ship like this.
    return False


def is_on_state_dnc(phone: str, state: str | None = None) -> bool:
    """Stub for state-level DNC lists. Several states maintain their own."""
    return False


# ── Calling-hour enforcement (TCPA) ──────────────────────────────────────────
# TCPA restricts B2C calls to 8am–9pm in the recipient's local time.
# Some states are stricter. This is a starter, not legal advice.

AREA_CODE_TZ = {
    # East
    "212": "America/New_York", "646": "America/New_York", "917": "America/New_York",
    "718": "America/New_York", "347": "America/New_York", "929": "America/New_York",
    "202": "America/New_York", "617": "America/New_York", "305": "America/New_York",
    # Central
    "312": "America/Chicago", "773": "America/Chicago", "214": "America/Chicago",
    "713": "America/Chicago", "512": "America/Chicago",
    # Mountain
    "303": "America/Denver", "720": "America/Denver", "602": "America/Phoenix",
    # Pacific
    "415": "America/Los_Angeles", "510": "America/Los_Angeles",
    "213": "America/Los_Angeles", "310": "America/Los_Angeles",
    "628": "America/Los_Angeles", "206": "America/Los_Angeles",
}


def recipient_local_time(phone: str) -> datetime:
    """Best-effort: resolve local time from the area code. Defaults to Eastern."""
    digits = "".join(c for c in phone if c.isdigit())
    # Strip country code '1' for US/CA
    if digits.startswith("1") and len(digits) == 11:
        digits = digits[1:]
    area = digits[:3] if len(digits) >= 3 else ""
    tz_name = AREA_CODE_TZ.get(area, "America/New_York")
    return datetime.now(ZoneInfo(tz_name))


def in_allowed_calling_window(phone: str) -> bool:
    """TCPA baseline: 8am–9pm local time. Tighten per state as needed."""
    local = recipient_local_time(phone)
    return 8 <= local.hour < 21


# ── Top-level gate ───────────────────────────────────────────────────────────

def compliance_gate(phone: str) -> tuple[bool, str]:
    """
    Returns (allowed, reason). If allowed is False, do not place the call.
    """
    phone = phone.strip()
    if not phone.startswith("+"):
        return False, "phone_not_e164"
    if phone in load_suppression():
        return False, "suppression_list"
    if is_on_federal_dnc(phone):
        return False, "federal_dnc"
    if is_on_state_dnc(phone):
        return False, "state_dnc"
    if not in_allowed_calling_window(phone):
        return False, "outside_calling_window"
    return True, "ok"
