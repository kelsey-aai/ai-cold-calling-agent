"""
Outbound dialer for the cold-calling agent.

Reads leads.csv, runs each number through the compliance gate, then places an
outbound call via Twilio. The call connects to this server's /outbound-call
TwiML endpoint, which opens a Media Stream into the agent.

Usage:
  python dialer.py                 # dial every lead in leads.csv
  python dialer.py --limit 1       # dial the first lead only
  python dialer.py --dry-run       # run compliance gate only, don't dial
"""

import argparse
import csv
import os
import sys
import time
from pathlib import Path

from dotenv import load_dotenv
from twilio.rest import Client

from compliance import compliance_gate

load_dotenv()

LEADS_FILE = Path(__file__).parent / "leads.csv"
DISPOSITIONS_FILE = Path(__file__).parent / "dispositions.csv"


def load_leads() -> list[dict]:
    with LEADS_FILE.open() as f:
        return list(csv.DictReader(f))


def record_disposition(lead: dict, disposition: str, note: str = "") -> None:
    """Append an initial disposition when we skip or dial a lead."""
    new_file = not DISPOSITIONS_FILE.exists()
    with DISPOSITIONS_FILE.open("a", newline="") as f:
        writer = csv.writer(f)
        if new_file:
            writer.writerow(["timestamp", "phone", "disposition", "note"])
        writer.writerow([int(time.time()), lead["phone"], disposition, note])


def place_call(twilio: Client, lead: dict, base_url: str) -> str:
    """Trigger the outbound call. Returns the Twilio call SID."""
    from_number = os.environ["TWILIO_FROM_NUMBER"]
    max_seconds = int(os.environ.get("MAX_CALL_SECONDS", "600"))

    # lead_id encoded in TwiML URL so the media stream handler can personalize
    twiml_url = f"{base_url}/outbound-call?phone={lead['phone']}&name={lead['first_name']}"

    call = twilio.calls.create(
        to=lead["phone"],
        from_=from_number,
        url=twiml_url,
        method="POST",
        record=True,
        recording_status_callback=f"{base_url}/recording-complete",
        machine_detection="Enable",
        async_amd="true",
        async_amd_status_callback=f"{base_url}/amd-result?phone={lead['phone']}",
        status_callback=f"{base_url}/call-status?phone={lead['phone']}",
        status_callback_event=["completed"],
        time_limit=max_seconds,
    )
    return call.sid


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    base_url = os.environ["PUBLIC_BASE_URL"].rstrip("/")

    if not args.dry_run:
        twilio = Client(
            os.environ["TWILIO_ACCOUNT_SID"],
            os.environ["TWILIO_AUTH_TOKEN"],
        )

    leads = load_leads()
    if args.limit:
        leads = leads[: args.limit]

    dialed = skipped = 0
    for lead in leads:
        allowed, reason = compliance_gate(lead["phone"])
        if not allowed:
            skipped += 1
            record_disposition(lead, f"skipped:{reason}")
            print(f"[skip] {lead['phone']} — {reason}")
            continue

        if args.dry_run:
            print(f"[dry]  {lead['phone']} — would dial ({lead.get('first_name', '')})")
            continue

        try:
            sid = place_call(twilio, lead, base_url)
            dialed += 1
            record_disposition(lead, "dialed", sid)
            print(f"[dial] {lead['phone']} — sid={sid}")
        except Exception as e:
            record_disposition(lead, "error", str(e))
            print(f"[err]  {lead['phone']} — {e}")

        # Very basic pacing. Replace with a real rate-limited worker pool in prod.
        time.sleep(1.0)

    print(f"\nDone. dialed={dialed} skipped={skipped} total={len(leads)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
