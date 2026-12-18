"""Sign an explicitly reviewed artifact on the protected operator or observation runner."""
import argparse
from datetime import datetime, timedelta, timezone
import os

from .evidence import sign
from .operations import key, put, read
from .pilot_window import PilotWindow

SCOPES = {
    "bootstrap-approval": ("approver", 15), "terraform-approval": ("approver", 15),
    "promotion-approval": ("approver", 5), "release-approval": ("approver", 10),
    "routing-approval": ("approver", 5), "calibration": ("approver", 120),
    "regional-reconciliation": ("approver", 5), "drain": ("readiness", 5), "stage": ("stage", 20),
    "policy-approval": ("approver", 1440),
    "pilot-window": ("approver", 1440),
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=tuple(SCOPES))
    parser.add_argument("reviewed_payload")
    parser.add_argument("output")
    parser.add_argument("--minutes", type=int, required=True)
    args = parser.parse_args()
    role, ceiling = SCOPES[args.kind]
    if os.environ.get("NT548_ATTESTATION_REVIEWED") != "yes" or not 1 <= args.minutes <= ceiling:
        parser.exit(2, "Protected runner confirmation and bounded expiry are required\n")
    now = datetime.now(timezone.utc)
    try:
        payload = read(args.reviewed_payload)
        expires = now + timedelta(minutes=args.minutes)
        if args.kind == "pilot-window":
            window = PilotWindow.model_validate(payload)
            if not now < window.expires_utc <= expires:
                raise ValueError("signature must cover the approved pilot through cleanup")
            expires = window.expires_utc
        put(args.output, sign(payload, kind=args.kind, key=key(role), now=now, expires=expires))
    except (ValueError, KeyError, OSError, TypeError):
        parser.exit(2, "Attestation rejected\n")


if __name__ == "__main__":
    main()

