"""Signed pilot deadlines shared by the protected runner and teardown gate."""
from datetime import timedelta
from typing import Literal

from pydantic import model_validator

from optimization.contracts import Contract, Count, Key, Positive, Timestamp
from .evidence import utc, verify


class PilotWindow(Contract):
    run_id: Key
    aws_account_id: str
    t0_utc: Timestamp
    provisioning_until: Timestamp
    calibration_until: Timestamp
    snapshot_until: Timestamp
    observation_until: Timestamp
    cleanup_start_by: Timestamp
    expires_utc: Timestamp
    budget_microusd: Positive
    max_additional_workers: Count
    expansion_region: Literal["ap-southeast-1"]

    @model_validator(mode="after")
    def deadlines(self):
        active = (self.provisioning_until, self.calibration_until, self.snapshot_until, self.observation_until)
        if (any(not self.t0_utc < deadline <= self.cleanup_start_by for deadline in active)
                or self.snapshot_until > self.observation_until
                or self.expires_utc - self.cleanup_start_by < timedelta(minutes=120)
                or self.budget_microusd > 10_000_000 or self.max_additional_workers > 1
                or not self.aws_account_id.isdecimal() or len(self.aws_account_id) != 12
                or not self.aws_account_id.endswith("0336")):
            raise ValueError("pilot deadlines, expansion scope, budget or cleanup reserve are invalid")
        return self

    def deadline(self, stage):
        return {"provisioning": self.provisioning_until, "calibration": self.calibration_until,
                "snapshot": self.snapshot_until, "observation": self.observation_until,
                "cleanup": self.expires_utc}[stage]

    def require_open(self, stage, now):
        if not self.t0_utc <= now < self.deadline(stage):
            raise ValueError(f"approved pilot {stage} window is closed")


def verified_window(envelope, *, key, now, stage, identity):
    window = PilotWindow.model_validate(verify(envelope, kind="pilot-window", key=key, now=now,
                                               max_age=timedelta(days=1)))
    if (window.run_id, window.aws_account_id) != (identity["run_id"], identity["aws_account_id"]):
        raise ValueError("pilot window does not identify this account and run")
    if identity.get("t0_utc") and window.t0_utc != utc(identity["t0_utc"]):
        raise ValueError("pilot T0 differs from the trusted run metadata")
    window.require_open(stage, now)
    return window
