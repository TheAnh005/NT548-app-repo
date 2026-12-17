"""Convert probe and k6 evidence to bounded placement inputs."""
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal
from math import ceil
from statistics import mean
from time import monotonic

from .clients import APIError
from .collectors import amount


def http_samples(client, path, *, origin, expected, count):
    if not 1 <= count <= 100 or not expected:
        raise ValueError("bounded regional sampling requires expected endpoints")
    rows = []
    for _ in range(count):
        start = monotonic()
        try:
            code, headers = client.request(path, json_response=False)
        except APIError:
            if len(expected) != 1:
                raise ValueError("cannot attribute failed weighted request to a region") from None
            code, headers = 599, {"X-Served-Region": next(iter(expected))}
        served = {k.lower(): v for k, v in headers.items()}.get("x-served-region")
        if served not in expected:
            raise ValueError("unexpected served-region response identity")
        rows.append({"origin": origin, "region": served, "status": code,
                     "elapsed_ms": round((monotonic() - start) * 1000, 3),
                     "observed_at": datetime.now(timezone.utc).isoformat()})
    return rows


def distribution(rows, known_regions, *, minimum):
    if minimum < 1 or len(rows) < minimum:
        raise ValueError("insufficient measured HTTP requests")
    counts = Counter()
    for row in rows:
        region = row["region"]
        if region not in known_regions or not 200 <= row["status"] < 300:
            raise ValueError("non-healthy or unexpected routing sample")
        counts[region] += 1
    return {key: counts[key] / len(rows) for key in sorted(known_regions)}


def k6_summary(summary):
    metrics = summary["metrics"]
    def values(metric):
        return metrics[metric].get("values", metrics[metric])

    def passed(metric, threshold):
        result = metrics[metric].get("thresholds", {}).get(threshold)
        # k6 summary-export reports a failed flag. The handleSummary envelope uses ok.
        return result is False if isinstance(result, bool) else isinstance(result, dict) and result.get("ok") is True

    if not passed("checks", "rate==1") or not passed("dropped_iterations", "count==0"):
        raise ValueError("required k6 checks are missing or failed")
    error = values("http_req_failed")
    requests = values("http_reqs")
    return {"p95_ms": amount(values("http_req_duration")["p(95)"]),
            "error_rate": amount(error["rate"] if "rate" in error else error["value"]),
            "rate": amount(requests["rate"]), "total": amount(requests["count"]),
            "dropped": amount(values("dropped_iterations")["count"])}


def k6_profile(summary, identity, *, evidence, slo_ms, minimum_seconds, min_requests, max_error_bp,
               monitoring, cpu_ceiling_pct=85, memory_ceiling_pct=85):
    stats = k6_summary(summary)
    rate, total, errors = stats["rate"], stats["total"], stats["error_rate"]
    if (rate <= 0 or total < min_requests or total / rate < minimum_seconds
            or errors * 10_000 > max_error_bp or stats["p95_ms"] > slo_ms
            or stats["dropped"] != 0 or amount(monitoring["cpu_pct"]) > cpu_ceiling_pct
            or amount(monitoring["memory_pct"]) > memory_ceiling_pct):
        raise ValueError("k6 window did not demonstrate sustainable capacity")
    # Measured goodput with a conservative headroom margin.
    safe = int(rate * (1 - errors) * Decimal("0.80") * 1000)
    if safe < 1:
        raise ValueError("k6 profile has zero sustainable capacity")
    return {**identity, "sustainable_milli_rps": safe, "evidence": evidence}


def route_paths(rows, destinations, *, threshold_ms, min_samples, uncertainty_bp):
    if not destinations or not 0 <= uncertainty_bp <= 10000 or min_samples < 1:
        raise ValueError("invalid route profile sampling envelope")
    counts = Counter(row["region"] for row in rows)
    if set(counts) != set(destinations) or any(counts[key] < min_samples for key in destinations):
        raise ValueError("missing destination samples")
    fractions = {key: Decimal(counts[key]) * 10000 / len(rows) for key in destinations}
    shares = {key: int(value) for key, value in fractions.items()}
    for key in sorted(shares, key=lambda key: (shares[key] - fractions[key], key))[:10000 - sum(shares.values())]:
        shares[key] += 1
    aggregate = {}
    for key, cluster in destinations.items():
        samples = [row for row in rows if row["region"] == key]
        elapsed = [float(amount(row["elapsed_ms"])) for row in samples]
        errors = sum(not 200 <= row["status"] < 300 for row in samples)
        aggregate[cluster] = {
            "share_bp": shares[key], "upper_share_bp": min(10000, ceil(fractions[key]) + uncertainty_bp),
            "mean_latency_ms": ceil(mean(elapsed)),
            "tail_bp": ceil(sum(sample > threshold_ms for sample in elapsed) * 10000 / len(samples)),
            "error_bp": ceil(errors * 10000 / len(samples)),
        }
    return aggregate

