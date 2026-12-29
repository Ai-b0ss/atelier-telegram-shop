#!/usr/bin/env python3
"""Read-only Cloudflare demo smoke test. Never sends orders or uses credentials.

Checks publicly exposed routes only. Prints aggregate counts, never customer data.
Use with the existing demo deployment, not as proof of paid production readiness.
"""
from __future__ import annotations

from email.parser import BytesHeaderParser
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

BASE = os.environ.get("ATELIER_DEMO_URL", "").strip()
MAX_BYTES = 256 * 1024
_HOST_RE = re.compile(r"^[A-Za-z0-9.-]+$")


def _validated_base() -> str:
    raw = BASE.strip().rstrip("/")
    if not raw:
        print("LIVE READ-ONLY SMOKE: SKIPPED (ATELIER_DEMO_URL is not set)")
        sys.exit(0)
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    if host == "example.workers.dev" or host.endswith(".example.workers.dev") or "example.workers.dev" in raw.lower():
        print(f"LIVE READ-ONLY SMOKE: SKIPPED (placeholder ATELIER_DEMO_URL host: {host or raw})")
        sys.exit(0)
    if parsed.scheme != "https" or not host or not _HOST_RE.fullmatch(host) or parsed.path or parsed.query or parsed.fragment:
        raise ValueError("ATELIER_DEMO_URL must be an https:// origin without path or query")
    return f"https://{parsed.netloc}"


def _curl_get(base: str, path: str):
    """Use Windows Schannel (OS trust store) instead of Python's mismatched CA chain.

    No --insecure option. Never sends authentication, orders, or personal data.
    """
    with tempfile.TemporaryDirectory(prefix="atelier-health-") as folder:
        header_file = Path(folder) / "headers"
        body_file = Path(folder) / "body"
        command = [
            "curl.exe", "--silent", "--show-error", "--location", "--proto", "=https", "--proto-redir", "=https",
            "--max-time", "12", "--max-filesize", str(MAX_BYTES + 1),
            "--dump-header", str(header_file), "--output", str(body_file),
            "--write-out", "%{http_code}", "--", base + path,
        ]
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=15, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise AssertionError(f"{path}: Windows curl unavailable ({type(exc).__name__})") from exc
        if result.returncode:
            raise AssertionError(f"{path}: Windows HTTPS check failed (curl {result.returncode})")
        status = int(result.stdout.strip())
        raw = header_file.read_bytes()
        parts = [b for b in raw.replace(b"\r\n", b"\n").split(b"\n\n") if b.strip()]
        if not parts:
            raise AssertionError(f"{path}: missing HTTP headers")
        lines = parts[-1].splitlines()
        headers = BytesHeaderParser().parsebytes(b"\n".join(lines[1:]) + b"\n\n")
        data = body_file.read_bytes()
        if len(data) > MAX_BYTES:
            raise AssertionError(f"{path}: response exceeded {MAX_BYTES} bytes")
        return status, headers, data


def get(path: str, attempts: int = 3, base: str | None = None):
    if not path.startswith("/") or path.startswith("//"):
        raise ValueError("Unsafe request path")
    resolved_base = base if base is not None else _validated_base()
    if sys.platform == "win32":
        return _curl_get(resolved_base, path)
    for attempt in range(attempts):
        req = Request(resolved_base + path, headers={"User-Agent": "AtelierReadOnlyHealthCheck/1.0"})
        try:
            with urlopen(req, timeout=12) as response:
                data = response.read(MAX_BYTES + 1)
                if len(data) > MAX_BYTES:
                    raise AssertionError(f"{path}: response exceeded {MAX_BYTES} bytes")
                return response.status, response.headers, data
        except HTTPError as error:
            # Expected for unsigned admin routes; never print response bodies.
            return error.code, error.headers, b""
        except (URLError, TimeoutError) as error:
            if attempt + 1 >= attempts:
                raise AssertionError(f"{path}: unable to connect ({type(error).__name__})") from error
            time.sleep(attempt + 1)
    raise AssertionError("Unreachable")


def json_get(path: str, base: str | None = None):
    status, headers, body = get(path, base=base)
    assert status == 200, f"{path}: HTTP {status}"
    assert headers.get_content_type() == "application/json", f"{path}: not JSON"
    return json.loads(body)


def run():
    base = _validated_base()
    health = json_get("/health", base=base)
    assert health == {
        "ok": True, "bot": "atelier", "mode": "demo", "database": True
    }, "Unexpected health/mode/database state"
    print("Health: HTTP 200, database=true, demo mode preserved")

    catalog = json_get("/api/catalog", base=base)
    assert catalog.get("ok") is True and catalog.get("demo") is True, "Catalogue demo guard changed"
    products = catalog.get("products")
    variants = catalog.get("variants")
    assert isinstance(products, list) and len(products) >= 1, "No catalogue products"
    assert isinstance(variants, list) and len(variants) >= 1, "No catalogue variants"
    product_ids = {p.get("id") for p in products}
    assert len(product_ids) == len(products), "Duplicate product ID"
    assert all(isinstance(v.get("stock"), int)
               and v["stock"] >= 0
               and isinstance(v.get("price_cents"), int)
               and v["price_cents"] >= 0
               and v.get("product_id") in product_ids for v in variants), "Broken stock/prices"
    print(f"Catalogue: HTTP 200, {len(products)} products, {len(variants)} variants")

    status, headers, body = get("/app", base=base)
    assert status == 200 and headers.get_content_type() == "text/html", "Mini App unavailable"
    assert b"/app.js" in body and b"/style.css" in body, "Missing Mini App scripts/styles"
    csp = headers.get("Content-Security-Policy", "")
    assert "frame-ancestors 'none'" in csp, "CSP was weakened"
    print("Mini App: HTTP 200, expected assets and CSP")

    status, headers, body = get("/privacy", base=base)
    assert status == 200, f"/privacy: HTTP {status}"
    print("Privacy information: HTTP 200")

    # GET only. Do not send a Telegram token, submit any order or reveal admin data.
    for path in ("/api/me", "/api/cart", "/api/admin/dashboard"):
        status, _, _ = get(path, base=base)
        assert status in (401, 403), f"{path}: unexpected anonymous HTTP {status}"
    print("Unsigned personal/admin API: 3/3 denied")
    print("LIVE READ-ONLY SMOKE: PASSED")


if __name__ == "__main__":
    try:
        run()
    except (AssertionError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
        print(f"LIVE READ-ONLY SMOKE: FAILED: {exc}", file=sys.stderr)
        sys.exit(1)
