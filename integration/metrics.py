"""Expose selected regional monitoring artifacts in Prometheus text format."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json

from .collectors import amount
from .evidence import utc


def sample(snapshot, plan, elapsed, *, billing=None, now=None):
    now = now or datetime.now(timezone.utc)
    demand = sum(sum(service.demand["normal"].milli_rps_by_origin.values()) for service in snapshot.services)
    rates = {"nt548_estimated_cost_usd": plan.cost.total_microusd / 1e6, "nt548_optimizer_seconds": float(amount(elapsed))}
    if demand:
        rates["nt548_predicted_latency_ms"] = plan.objective[1] / (demand * 10000)
    if billing is not None:
        # Cost Explorer can include credits. Preserve signed values within the configured billing period.
        from decimal import Decimal
        total = Decimal("0")
        for day in billing:
            for group in day["Groups"]:
                value = group["Metrics"]["UnblendedCost"]
                if value["Unit"] != "USD":
                    raise ValueError("expected USD billing")
                total += Decimal(value["Amount"])
        if not total.is_finite() or not billing:
            raise ValueError("billing dataset is missing or invalid")
        rates["nt548_actual_cost_usd"] = float(total)
    return {"at": now.isoformat(), "metrics": rates, "workers": plan.worker_counts}


def render(path):
    if not path:
        return ""
    try:
        record = json.loads(Path(path).read_text(encoding="utf-8"))
        stamp = utc(record["at"])
        now = datetime.now(timezone.utc)
        if not stamp <= now <= stamp + timedelta(minutes=15):
            return ""
        names = {"nt548_estimated_cost_usd", "nt548_actual_cost_usd", "nt548_optimizer_seconds", "nt548_predicted_latency_ms"}
        lines = [f"{name} {float(value)}" for name, value in record["metrics"].items()
                 if name in names and abs(float(value)) < float("inf")]
        lines.extend(f'nt548_desired_workers{{cluster="{cluster}"}} {int(count)}'
                     for cluster, count in record["workers"].items() if cluster in {"singapore", "mumbai", "tokyo"})
        return "\n".join(lines) + "\n"
    except (ValueError, KeyError, OSError, TypeError):
        return ""

