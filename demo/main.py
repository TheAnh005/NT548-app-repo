"""Stateless bounded digest workload used for regional calibration."""
import hashlib
import json
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

REGIONS = {"ap-southeast-1", "ap-south-1", "ap-northeast-1"}
BUCKETS = (0.001, 0.005, 0.010, 0.025, 0.050, 0.100, 0.250, 0.500, 1, 2.5)


class Metrics:
    def __init__(self, region, cluster, mode):
        self.labels = f'aws_region="{region}",cluster_id="{cluster}",mode="{mode}"'
        self.lock = threading.Lock()
        self.counts = {"2xx": 0, "4xx": 0, "5xx": 0}
        self.buckets = [0] * len(BUCKETS)
        self.total = 0.0

    def record(self, status, seconds):
        with self.lock:
            self.counts[f"{status // 100}xx"] += 1
            self.total += seconds
            for index, upper in enumerate(BUCKETS):
                if seconds <= upper:
                    self.buckets[index] += 1

    def render(self):
        with self.lock:
            count = sum(self.counts.values())
            lines = ["# TYPE nt548_demo_requests_total counter"]
            for status, value in self.counts.items():
                lines.append(f'nt548_demo_requests_total{{{self.labels},status="{status}"}} {value}')
            lines.append("# TYPE nt548_demo_request_duration_seconds histogram")
            for upper, value in zip((*BUCKETS, "+Inf"), (*self.buckets, count)):
                lines.append(f'nt548_demo_request_duration_seconds_bucket{{{self.labels},le="{upper}"}} {value}')
            lines.append(f"nt548_demo_request_duration_seconds_sum{{{self.labels}}} {self.total}")
            lines.append(f"nt548_demo_request_duration_seconds_count{{{self.labels}}} {count}")
        return "\n".join(lines) + "\n"


class WorkloadServer(ThreadingHTTPServer):
    def __init__(self, address, region, cluster, mode):
        self.region = region
        self.cluster = cluster
        self.mode = mode
        self.ready = region in REGIONS and re.fullmatch(r"[a-z0-9-]{1,40}", cluster) is not None
        self.metrics = Metrics(region if region in REGIONS else "unconfigured",
                               cluster if self.ready else "unconfigured", mode)
        super().__init__(address, Handler)


class Handler(BaseHTTPRequestHandler):
    def send_body(self, status, body, content_type="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if self.server.ready:
            self.send_header("X-Served-Region", self.server.region)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlsplit(self.path)
        match parsed.path:
            case "/healthz":
                self.send_body(200, b"ok", "text/plain")
            case "/readyz":
                self.send_body(200 if self.server.ready else 503, b"ready" if self.server.ready else b"unconfigured",
                               "text/plain")
            case "/metrics":
                self.send_body(200, self.server.metrics.render().encode(), "text/plain; version=0.0.4")
            case "/work":
                started = time.perf_counter()
                status, body = self.work(parsed.query)
                self.server.metrics.record(status, time.perf_counter() - started)
                self.send_body(status, body)
            case _:
                self.send_body(404, b'{"error":"not found"}')

    def work(self, query):
        if not self.server.ready:
            return 503, b'{"error":"regional identity not configured"}'
        try:
            args = parse_qs(query, strict_parsing=True, max_num_fields=2, keep_blank_values=True)
            seed, work = args.get("seed", ["nt548"]), args.get("rounds", ["2048"])
            if set(args) - {"seed", "rounds"} or len(seed) != 1 or len(work) != 1 or len(seed[0].encode()) > 128:
                raise ValueError("invalid input")
            rounds = int(work[0])
            if not 128 <= rounds <= 4096:
                raise ValueError("rounds out of range")
        except ValueError:
            return 400, b'{"error":"expected seed <= 128 bytes and rounds in [128,4096]"}'
        checksum = hashlib.pbkdf2_hmac("sha256", seed[0].encode(), b"nt548-demo-work", rounds).hex()
        return 200, json.dumps({
            "checksum": checksum, "rounds": rounds, "served_region": self.server.region,
            "cluster_id": self.server.cluster, "mode": self.server.mode,
        }).encode()

    def log_message(self, fmt, *args):
        # The Prometheus counters capture traffic without retaining user input/address.
        return


def make_server(address=("0.0.0.0", 8080), *, region="", cluster="", mode="calibration"):
    if mode not in {"optimized", "calibration"}:
        raise ValueError("invalid deployment mode")
    return WorkloadServer(address, region, cluster, mode)


if __name__ == "__main__":
    with make_server(
        ("0.0.0.0", int(os.environ.get("PORT", "8080"))),
        region=os.environ.get("AWS_REGION", ""), cluster=os.environ.get("CLUSTER_ID", ""),
        mode=os.environ.get("DEPLOYMENT_MODE", "calibration"),
    ) as server:
        server.serve_forever()

