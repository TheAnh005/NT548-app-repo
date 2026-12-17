"""Authenticated, expiring records for out-of-process measurements and approvals."""
from datetime import datetime, timezone
from hashlib import sha256
import hmac
import json


def utc(value):
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError("timestamp needs a timezone")
    return stamp.astimezone(timezone.utc)


def canonical(payload):
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode()


def digest(payload):
    return sha256(canonical(payload)).hexdigest()


def sign(payload, *, kind, key, now, expires):
    if len(key) < 32 or now.tzinfo is None or expires.tzinfo is None or now >= expires:
        raise ValueError("invalid signing key or evidence window")
    envelope = {"version": 1, "kind": kind, "at": now.isoformat(), "expires": expires.isoformat(),
                "artifact_hash": digest(payload), "payload": payload}
    return {**envelope, "signature": hmac.new(key, canonical(envelope), sha256).hexdigest()}


def verify(envelope, *, kind, key, now, max_age):
    unsigned = {field: value for field, value in envelope.items() if field != "signature"}
    if (len(key) < 32 or unsigned.get("version") != 1 or unsigned.get("kind") != kind
            or not hmac.compare_digest(envelope.get("signature", ""), hmac.new(key, canonical(unsigned), sha256).hexdigest())
            or digest(unsigned["payload"]) != unsigned["artifact_hash"]):
        raise ValueError("untrusted evidence")
    start, end = utc(unsigned["at"]), utc(unsigned["expires"])
    if not start <= now < end or end - start > max_age or now - start >= max_age:
        raise ValueError("expired or future evidence")
    return unsigned["payload"]

