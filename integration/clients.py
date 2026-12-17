"""Bounded HTTPS request transport for configured service endpoints."""
from base64 import b64encode
import ipaddress
import json
import ssl
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def https_origin(url, *, private=False):
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or parsed.path not in {"", "/"}):
        raise ValueError("configured HTTPS origin required")
    if private:
        ip = ipaddress.ip_address(parsed.hostname)
        if not any(ip in ipaddress.ip_network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
            raise ValueError("a private IPv4 API endpoint is required")
    return url.rstrip("/")


class HTTPS:
    def __init__(self, origin, *, ca_file=None, token=None, basic=None, timeout=8):
        self.origin = https_origin(origin)
        auth = f"Bearer {token}" if token else None
        if basic:
            auth = "Basic " + b64encode(f"{basic[0]}:{basic[1]}".encode()).decode()
        self.headers = {"Accept": "application/json"}
        if auth:
            self.headers["Authorization"] = auth
        self.timeout = timeout
        self.opener = build_opener(NoRedirect(), HTTPSHandler(context=ssl.create_default_context(cafile=ca_file)))

    def request(self, path, *, query=None, method="GET", payload=None, json_response=True):
        if not path.startswith("/") or path.startswith("//") or "?" in path or "#" in path:
            raise ValueError("unexpected API path")
        url = self.origin + path + ("?" + urlencode(query) if query else "")
        body = json.dumps(payload).encode() if payload is not None else None
        request = Request(url, data=body, method=method, headers={
            **self.headers, "Content-Type": "application/json",
        })
        for attempt in range(3 if method == "GET" else 1):
            try:
                with self.opener.open(request, timeout=self.timeout) as reply:
                    raw = reply.read(8_000_001)
                    if len(raw) > 8_000_000:
                        raise ValueError("oversized API response")
                    return json.loads(raw) if json_response else (reply.status, dict(reply.headers))
            except HTTPError as error:
                if error.code not in {429, 500, 502, 503, 504} or method != "GET" or attempt == 2:
                    raise APIError(error.code) from None
            except (URLError, TimeoutError):
                if method != "GET" or attempt == 2:
                    raise APIError("transport") from None
            sleep(0.2 * 2 ** attempt)


class APIError(RuntimeError):
    def __init__(self, status):
        super().__init__(f"API request failed ({status})")
        self.status = status

