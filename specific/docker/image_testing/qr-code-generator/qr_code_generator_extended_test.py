#requirements:
#docker==7.1.0
#wmill

import base64
import inspect
import io
import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from typing import Any

import docker
import wmill
try:
    from docker.errors import DockerException, NotFound
except ImportError:
    DockerException = getattr(getattr(docker, "errors", None), "DockerException", Exception)

    class NotFound(DockerException):
        pass


logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger(__name__)

SHARED_NETWORK_SIDECAR_IMAGE = "python:3.13-slim"

def openapi_version(data: bytes) -> str:
    match = re.search(rb'version:\s*"([^"\r\n]+)"', data)
    if match:
        value = match.group(1)
        return value.decode("utf-8", errors="replace").strip()
    match = re.search(rb'(?m)^\s*version:\s*([^\s#]+)\s*$', data)
    if not match:
        return ""
    value = match.group(1).strip(b'"\'')
    return value.decode("utf-8", errors="replace").strip()


def api_index_version(data: bytes) -> str:
    try:
        payload = json.loads(data)
    except json.JSONDecodeError:
        return ""
    value = payload.get("version") if isinstance(payload, dict) else None
    return value.strip() if isinstance(value, str) else ""


def make_test_png(size: int = 16) -> bytes:
    import struct
    import zlib

    def chunk(chunk_type: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(chunk_type)
        crc = zlib.crc32(data, crc) & 0xffffffff
        return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)

    signature = b"\x89PNG\r\n\x1a\n"
    header = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    row = b"\x00" + bytes((68, 136, 204)) * size
    image = row * size
    return signature + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(image)) + chunk(b"IEND", b"")


def run_extended_http_tests(base_url: str, api_key: str, timeout_seconds: int = 60) -> dict[str, Any]:
    import base64
    import io
    import json
    import time
    import urllib.error
    import urllib.request
    import zipfile

    checks: list[dict[str, str]] = []

    def request(method: str, path: str, body: bytes | None = None,
                headers: dict[str, str] | None = None, timeout: int = 15) -> tuple[int, dict[str, str], bytes]:
        req = urllib.request.Request(
            base_url + path,
            data=body,
            headers=headers or {},
            method=method,
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=timeout) as response:
                return response.status, dict(response.headers.items()), response.read()
        except urllib.error.HTTPError as error:
            return error.code, dict(error.headers.items()), error.read()

    def json_request(path: str, payload: Any, auth_mode: str = "x") -> tuple[int, dict[str, str], bytes]:
        headers = {"Content-Type": "application/json"}
        if auth_mode == "x":
            headers["X-API-Key"] = api_key
        elif auth_mode == "bearer":
            headers["Authorization"] = f"Bearer {api_key}"
        elif auth_mode == "wrong":
            headers["X-API-Key"] = "definitely-wrong-key"
        return request("POST", path, json.dumps(payload).encode("utf-8"), headers)

    def require(condition: bool, message: str) -> None:
        if not condition:
            raise ValueError(message)

    def check(name: str, action) -> None:
        try:
            action()
        except Exception as error:
            checks.append({"name": name, "status": "failed", "error": str(error)})
        else:
            checks.append({"name": name, "status": "passed"})

    def header_value(headers: dict[str, str], name: str) -> str:
        lowered = name.lower()
        for key, value in headers.items():
            if key.lower() == lowered:
                return value
        return ""

    deadline = time.monotonic() + max(timeout_seconds, 1)
    last_error = "no response"
    while time.monotonic() < deadline:
        try:
            status, _, data = request("GET", "/healthz", timeout=3)
            if status == 200 and json.loads(data).get("status") == "ok":
                break
            last_error = f"HTTP {status}: {data.decode('utf-8', errors='replace')}"
        except Exception as error:
            last_error = str(error)
        time.sleep(1)
    else:
        return {
            "finished_successful": "false",
            "error_message": f"Health check timed out: {last_error}",
            "checks": [{"name": "health", "status": "failed", "error": f"Health check timed out: {last_error}"}],
            "skipped": [],
        }

    def health_check() -> None:
        status, _, data = request("GET", "/healthz")
        require(status == 200 and json.loads(data).get("status") == "ok", "healthz did not return HTTP 200")
    check("health", health_check)

    def readiness_check() -> None:
        status, _, data = request("GET", "/readyz")
        require(status == 200 and json.loads(data).get("status") == "ready", "readyz did not return ready")
    check("readiness", readiness_check)

    openapi_spec_version = ""

    def openapi_check() -> None:
        nonlocal openapi_spec_version
        status, _, data = request("GET", "/openapi.yaml")
        openapi_spec_version = openapi_version(data)
        require(status == 200 and b"openapi: 3.1.0" in data and openapi_spec_version,
                "OpenAPI 3.1 specification is unavailable")
    check("openapi", openapi_check)

    def website_check() -> None:
        status, headers, data = request("GET", "/")
        require(status == 200 and b"Big QR Studio" in data, "Big QR Studio web interface is unavailable")
        csp = header_value(headers, "Content-Security-Policy")
        require("frame-ancestors *" in csp.lower() and "openstreetmap.org" in csp.lower()
                and not header_value(headers, "X-Frame-Options"),
                "hosted website iframe security headers are incorrect")
    check("website", website_check)

    def security_headers_check() -> None:
        status, headers, _ = request("GET", "/")
        require(status == 200
                and header_value(headers, "X-Content-Type-Options").lower() == "nosniff"
                and "frame-ancestors *" in header_value(headers, "Content-Security-Policy").lower()
                and not header_value(headers, "X-Frame-Options"),
                "hosted website iframe security headers are incorrect")
    check("security_headers", security_headers_check)

    def embed_check() -> None:
        status, _, data = request("GET", "/embed")
        require(status == 200 and b'data-embed="true"' in data, "embeddable QR Studio route is unavailable")
    check("embed_route", embed_check)

    def embed_query_check() -> None:
        status, _, data = request("GET", "/?embed=1")
        require(status == 200 and b'data-embed="true"' in data, "compact embed query mode is unavailable")
    check("embed_query", embed_query_check)

    def nonwebsite_headers_check() -> None:
        status, headers, _ = request("GET", "/api/v1/")
        require(status == 401
                and header_value(headers, "X-Frame-Options").lower() == "deny"
                and "frame-ancestors 'none'" in header_value(headers, "Content-Security-Policy").lower(),
                "API routes do not remain framed-denied")
    check("nonwebsite_security_headers", nonwebsite_headers_check)

    def missing_key() -> None:
        status, _, _ = request("GET", "/api/v1/")
        require(status == 401, f"missing API key returned HTTP {status}")
    check("missing_api_key", missing_key)

    def wrong_key() -> None:
        status, _, _ = request("GET", "/api/v1/", headers={"X-API-Key": "definitely-wrong-key"})
        require(status == 401, f"wrong API key returned HTTP {status}")
    check("wrong_api_key", wrong_key)

    def bearer_auth() -> None:
        status, _, _ = request("GET", "/api/v1/", headers={"Authorization": f"Bearer {api_key}"})
        require(status == 200, f"Bearer authentication returned HTTP {status}")
    check("bearer_auth", bearer_auth)

    def api_index() -> None:
        status, headers, data = request("GET", "/api/v1/", headers={"X-API-Key": api_key})
        index_version = api_index_version(data)
        require(status == 200 and index_version
                and index_version == openapi_spec_version
                and b"POST /api/v1/qr/geolocation" in data
                and b"POST /api/v1/batch/{type}" in data
                and b'"endpoints"' in data,
                "X-API-Key API index did not report a valid version or batch endpoint")
        require(header_value(headers, "X-RateLimit-Limit")
                and header_value(headers, "X-RateLimit-Remaining")
                and header_value(headers, "X-RateLimit-Reset"),
                "rate-limit response headers are missing")
    check("api_index", api_index)
    check("rate_limit_headers", lambda: api_index())

    def geolocation_headers() -> None:
        status, headers, _ = request("GET", "/embed")
        require(status == 200
                and "geolocation=(self)" in header_value(headers, "Permissions-Policy").lower()
                and "openstreetmap.org" in header_value(headers, "Content-Security-Policy").lower(),
                "geolocation/map preview security headers are missing")
    check("geolocation_map_security", geolocation_headers)

    def valid_batch(payload: Any) -> bytes:
        status, _, data = json_request("/api/v1/batch/url", payload)
        require(status == 200 and data.startswith(b"PK\x03\x04"), "batch URL request did not return a ZIP")
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                names = set(archive.namelist())
            require({"qr-001.png", "qr-002.png", "manifest.csv"} <= names,
                    "batch ZIP contents are incomplete")
        except zipfile.BadZipFile:
            raise ValueError("batch response is not a valid ZIP")
        return data

    def batch_url() -> None:
        valid_batch({
            "items": [{"url": "https://example.org/one"}, {"url": "https://example.org/two"}],
            "size": 256,
            "recovery": "medium",
        })
    check("batch_url", batch_url)
    check("batch_items", batch_url)

    def batch_limit() -> None:
        items = [{"url": f"https://example.org/{i}"} for i in range(1, 102)]
        status, _, _ = json_request("/api/v1/batch/url", {
            "items": items,
            "size": 256,
            "recovery": "medium",
        })
        require(status == 400, f"101-item batch did not enforce BATCH_MAX_ITEMS: HTTP {status}")
    check("batch_limit", batch_limit)

    def multipart_request(path: str, fields: dict[str, str],
                          files: dict[str, tuple[str, bytes, str]]) -> tuple[int, dict[str, str], bytes]:
        boundary = "----windmill-qr-code-test"
        chunks = []
        for name, value in fields.items():
            chunks.extend([
                f"--{boundary}\r\n".encode(),
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode(),
                value.encode("utf-8"),
                b"\r\n",
            ])
        for name, (filename, content, content_type) in files.items():
            chunks.extend([
                f"--{boundary}\r\n".encode(),
                f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'.encode(),
                f"Content-Type: {content_type}\r\n\r\n".encode(),
                content,
                b"\r\n",
            ])
        chunks.append(f"--{boundary}--\r\n".encode())
        body = b"".join(chunks)
        return request("POST", path, body, {
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "X-API-Key": api_key,
        })

    def batch_multipart() -> None:
        csv_data = b"url\nhttps://example.org/csv-one\nhttps://example.org/csv-two\n"
        status, _, data = multipart_request(
            "/api/v1/batch/url",
            {"size": "256", "recovery": "medium"},
            {"batch_file": ("batch.csv", csv_data, "text/csv")},
        )
        require(status == 200 and data.startswith(b"PK\x03\x04"),
                "CSV multipart batch did not return a ZIP")
    check("batch_multipart", batch_multipart)

    qr_endpoints = (
        ("url_qr", "/api/v1/qr/url", {"url": "https://example.org", "size": 256, "recovery": "medium"}, "url"),
        ("vcard_qr", "/api/v1/qr/vcard", {"first_name": "Ada", "last_name": "Lovelace", "organization": "Analytical Engines", "email": "ada@example.org", "size": 256, "recovery": "medium"}, "vcard"),
        ("wifi_qr", "/api/v1/qr/wifi", {"ssid": "Office-Guest", "password": "a-strong-password", "security": "WPA", "hidden": False, "size": 256, "recovery": "medium"}, "wifi"),
        ("calendar_qr", "/api/v1/qr/calendar", {"title": "Project review", "description": "Release review", "location": "Conference Room", "start": "2026-12-01T09:30:00Z", "end": "2026-12-01T10:30:00Z", "timezone": "Europe/London", "size": 256, "recovery": "medium"}, "calendar"),
        ("text_qr", "/api/v1/qr/text", {"text": "Extended QR test", "size": 256, "recovery": "medium"}, "text"),
        ("file_qr", "/api/v1/qr/file", {"filename": "hello.txt", "mime_type": "text/plain", "base64_content": "SGVsbG8=", "size": 256, "recovery": "medium"}, "file"),
        ("number_qr", "/api/v1/qr/number", {"number": "+1 555 0100", "size": 256, "recovery": "medium"}, "number"),
        ("email_qr", "/api/v1/qr/email", {"email": "ada@example.org", "subject": "QR test", "body": "Hello", "size": 256, "recovery": "medium"}, "email"),
        ("sms_qr", "/api/v1/qr/sms", {"phone": "+15550100", "body": "Hello", "size": 256, "recovery": "medium"}, "sms"),
        ("geolocation_qr", "/api/v1/qr/geolocation", {"latitude": 51.5074, "longitude": -0.1278, "label": "London", "size": 256, "recovery": "medium"}, "geolocation"),
    )
    for name, path, payload, expected_type in qr_endpoints:
        def qr_check(path=path, payload=payload, expected_type=expected_type) -> None:
            status, _, data = json_request(path, payload)
            require(status == 200, f"{path} returned HTTP {status}")
            qr_code = json.loads(data).get("qr_code", {})
            require(qr_code.get("type") == expected_type
                    and qr_code.get("format") == "png"
                    and isinstance(qr_code.get("png_base64"), str)
                    and str(qr_code.get("data_uri", "")).startswith("data:image/png;base64,"),
                    "invalid QR response")
        check(name, qr_check)

    def image_options() -> None:
        status, _, data = json_request("/api/v1/qr/text",
                                       {"text": "Image options test", "size": 512, "recovery": "high"})
        qr_code = json.loads(data).get("qr_code", {}) if status == 200 else {}
        require(status == 200 and qr_code.get("size") == 512 and qr_code.get("recovery") == "high",
                "size or recovery options were not honored")
    check("image_options", image_options)

    def invalid_image_options() -> None:
        status1, _, _ = json_request("/api/v1/qr/text",
                                     {"text": "Invalid size", "size": 127, "recovery": "medium"})
        status2, _, _ = json_request("/api/v1/qr/text",
                                     {"text": "Invalid recovery", "size": 256, "recovery": "invalid"})
        require(status1 == 400 and status2 == 400,
                "invalid size or recovery did not return HTTP 400")
    check("invalid_image_options", invalid_image_options)

    tiny_png = make_test_png(16)

    def custom_logo() -> None:
        status, _, data = json_request("/api/v1/qr/text", {
            "text": "Custom logo test", "size": 256, "recovery": "medium",
            "show_logo": True, "logo_png_base64": base64.b64encode(tiny_png).decode("ascii"),
        })
        qr_code = json.loads(data).get("qr_code", {}) if status == 200 else {}
        require(status == 200 and qr_code.get("logo_included") is True
                and qr_code.get("logo_source") == "custom"
                and qr_code.get("recovery") == "highest",
                "custom PNG logo was not accepted")
    check("custom_logo", custom_logo)

    def fallback_logo() -> None:
        status, _, data = json_request("/api/v1/qr/text", {
            "text": "Fallback logo test", "size": 256, "recovery": "medium", "show_logo": True,
        })
        qr_code = json.loads(data).get("qr_code", {}) if status == 200 else {}
        require(status == 200 and qr_code.get("logo_included") is True
                and qr_code.get("logo_source") == "fallback"
                and qr_code.get("recovery") == "highest",
                "fallback logo was not used")
    check("fallback_logo", fallback_logo)

    def multipart_logo() -> None:
        status, _, data = multipart_request(
            "/api/v1/qr/url",
            {"url": "https://example.org/multipart", "size": "256", "recovery": "high", "show_logo": "true"},
            {"logo": ("logo.png", tiny_png, "image/png")},
        )
        qr_code = json.loads(data).get("qr_code", {}) if status == 200 else {}
        require(status == 200 and qr_code.get("type") == "url"
                and qr_code.get("logo_source") == "custom"
                and qr_code.get("recovery") == "highest",
                "multipart logo request failed")
    check("multipart_logo", multipart_logo)

    def multipart_logo_file() -> None:
        status, _, data = multipart_request(
            "/api/v1/qr/url",
            {"url": "https://example.org/multipart-file", "size": "256", "recovery": "medium", "show_logo": "true"},
            {"logo_file": ("logo.png", tiny_png, "image/png")},
        )
        qr_code = json.loads(data).get("qr_code", {}) if status == 200 else {}
        require(status == 200 and qr_code.get("logo_source") == "custom"
                and qr_code.get("recovery") == "highest",
                "logo_file multipart upload failed")
    check("multipart_logo_file", multipart_logo_file)

    def invalid_logo() -> None:
        status, _, _ = json_request("/api/v1/qr/text", {
            "text": "Invalid logo test", "show_logo": True,
            "logo_png_base64": "bm90LXBuZw==", "size": 256, "recovery": "medium",
        })
        require(status == 400, "invalid Base64 PNG logo did not return HTTP 400")
    check("invalid_logo", invalid_logo)

    invalid_payloads = (
        ("url_qr", "/api/v1/qr/url", {"url": "not-a-url", "size": 256, "recovery": "medium"}),
        ("vcard_qr", "/api/v1/qr/vcard", {"first_name": "", "last_name": "", "size": 256, "recovery": "medium"}),
        ("wifi_qr", "/api/v1/qr/wifi", {"ssid": "Office", "password": "", "security": "WPA", "size": 256, "recovery": "medium"}),
        ("calendar_qr", "/api/v1/qr/calendar", {"title": "Bad date", "start": "not-a-date", "all_day": False, "size": 256, "recovery": "medium"}),
        ("text_qr", "/api/v1/qr/text", {"text": "", "size": 256, "recovery": "medium"}),
        ("number_qr", "/api/v1/qr/number", {"number": "abc", "size": 256, "recovery": "medium"}),
        ("email_qr", "/api/v1/qr/email", {"email": "not-an-email", "size": 256, "recovery": "medium"}),
        ("file_qr", "/api/v1/qr/file", {"filename": "", "mime_type": "text/plain", "base64_content": "SGVsbG8=", "size": 256, "recovery": "medium"}),
        ("sms_qr", "/api/v1/qr/sms", {"phone": "", "body": "Hello", "size": 256, "recovery": "medium"}),
        ("geolocation_qr", "/api/v1/qr/geolocation", {"latitude": 91, "longitude": 0, "size": 256, "recovery": "medium"}),
    )

    def payload_validation() -> None:
        for name, path, payload in invalid_payloads:
            status, _, _ = json_request(path, payload)
            require(status == 400, f"{path} invalid payload returned HTTP {status}")
    check("payload_validation", payload_validation)

    def malformed_json() -> None:
        status, _, _ = request(
            "POST", "/api/v1/qr/text", b"{",
            {"Content-Type": "application/json", "X-API-Key": api_key},
        )
        require(status == 400, f"malformed JSON returned HTTP {status}")
    check("malformed_json", malformed_json)

    def unknown_fields() -> None:
        status, _, _ = json_request(
            "/api/v1/qr/text",
            {"text": "Unknown field", "unexpected": "value", "size": 256, "recovery": "medium"},
        )
        require(status == 400, f"unknown JSON field returned HTTP {status}")
    check("unknown_fields", unknown_fields)

    def png_integrity() -> None:
        status, _, data = json_request(
            "/api/v1/qr/text",
            {"text": "PNG validation test", "size": 256, "recovery": "medium"},
        )
        require(status == 200, f"PNG validation request returned HTTP {status}")
        png_base64 = json.loads(data).get("qr_code", {}).get("png_base64")
        require(isinstance(png_base64, str), "png_base64 is missing")
        png = base64.b64decode(png_base64, validate=True)
        require(png.startswith(b"\x89PNG\r\n\x1a\n"), "png_base64 did not contain a valid PNG")
    check("png_integrity", png_integrity)

    failed = sum(1 for check_result in checks if check_result["status"] != "passed")
    return {
        "finished_successful": "true" if failed == 0 else "false",
        "error_message": f"{failed} check(s) failed" if failed else "",
        "checks": checks,
        "skipped": [{"name": "qr_payload_decoding", "reason": "No QR decoder is assumed available in the container"}],
    }


def has_published_port(attrs: Any) -> bool:
    if not isinstance(attrs, dict):
        return False
    port = listen_port(attrs)
    ports = attrs.get("NetworkSettings", {}).get("Ports", {}) or {}
    bindings = ports.get(f"{port}/tcp") or ports.get("8080/tcp")
    return isinstance(bindings, list) and any(
        isinstance(binding, dict) and binding.get("HostPort")
        for binding in bindings
    )


def http_request(url: str, method: str = "GET", body: bytes | None = None,
                 headers: dict[str, str] | None = None, timeout: int = 15) -> tuple[int, dict[str, str], bytes]:
    request = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.status, dict(response.headers.items()), response.read()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers.items()), error.read()


def json_request(base_url: str, path: str, api_key: str, payload: Any,
                 auth_mode: str = "x") -> tuple[int, dict[str, str], bytes]:
    headers = {"Content-Type": "application/json"}
    if auth_mode == "x":
        headers["X-API-Key"] = api_key
    elif auth_mode == "bearer":
        headers["Authorization"] = f"Bearer {api_key}"
    elif auth_mode == "wrong":
        headers["X-API-Key"] = "definitely-wrong-key"
    body = json.dumps(payload).encode("utf-8")
    return http_request(base_url + path, "POST", body, headers)


def shared_network_extended(client: Any, container_id: str, container_name: str,
                            attrs: Any, api_key: str, timeout_seconds: int) -> dict[str, Any]:
    port = listen_port(attrs)
    source = "\n".join([
        inspect.getsource(openapi_version),
        inspect.getsource(api_index_version),
        inspect.getsource(make_test_png),
        inspect.getsource(run_extended_http_tests),
        f"import json\nprint(json.dumps(run_extended_http_tests('http://127.0.0.1:{port}', {api_key!r}, {timeout_seconds})))",
    ])
    sidecar = None
    try:
        client.images.pull(SHARED_NETWORK_SIDECAR_IMAGE)
        source = "\n".join([
            "import json",
            "import re",
            "from typing import Any",
            source,
        ])
        sidecar = client.containers.run(
            image=SHARED_NETWORK_SIDECAR_IMAGE,
            command=["python", "-c", source],
            network_mode=f"container:{container_id}",
            detach=True,
            remove=False,
        )
        result = sidecar.wait(timeout=max(timeout_seconds, 1) + 30)
        output = sidecar.logs(stdout=True, stderr=True)
        if isinstance(output, tuple):
            output = b"".join(part for part in output if isinstance(part, bytes))
        elif not isinstance(output, bytes):
            output = str(output).encode("utf-8", errors="replace")
        text = output.decode("utf-8", errors="replace")
        report = None
        for line in reversed(text.splitlines()):
            try:
                candidate = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(candidate, dict):
                report = candidate
                break
        if result.get("StatusCode") != 0 or report is None:
            details = text.strip().splitlines()
            error_detail = details[-1][:500] if details else "Shared-network extended test failed"
            return {
                "finished_successful": "false",
                "container_id": container_id,
                "container_name": container_name,
                "error_message": f"Shared-network extended test failed: {error_detail}",
                "checks": [],
                "skipped": [],
            }
        report["container_id"] = container_id
        report["container_name"] = container_name
        return report
    except Exception as error:
        return {
            "finished_successful": "false",
            "container_id": container_id,
            "container_name": container_name,
            "error_message": f"Shared-network extended test could not start: {error}",
            "checks": [],
            "skipped": [],
        }
    finally:
        if sidecar is not None:
            try:
                sidecar.remove(force=True)
            except Exception:
                pass


def main(container_id: str, timeout_seconds: int = 60) -> dict[str, Any]:
    if not container_id or not container_id.strip():
        return {"finished_successful": "false", "error_message": "container_id is required"}
    if timeout_seconds < 1:
        return {"finished_successful": "false", "error_message": "timeout_seconds must be at least 1"}

    try:
        api_key = wmill.get_variable("f/Image_Testing/qr_code_api_key")
    except Exception:
        logger.error("Failed to retrieve the QR Code API key from Windmill")
        return {"finished_successful": "false", "error_message": "Could not retrieve QR Code API key"}
    if not isinstance(api_key, str) or not api_key:
        return {"finished_successful": "false", "error_message": "QR Code API key is missing"}
    if len(api_key) < 32:
        return {"finished_successful": "false", "error_message": "QR Code API key must contain at least 32 characters"}

    client = None
    try:
        client = docker.DockerClient(
            base_url=os.environ.get("DOCKER_HOST") or "tcp://docker-test-daemon:2375",
            tls=False,
            timeout=max(30, timeout_seconds + 300),
        )
        client.ping()
        container = client.containers.get(container_id)
        container.reload()
        container_name = container.name or container_id
        if container.status != "running":
            return {"finished_successful": "false", "error_message": f"Container is not running: {container.status}"}

        if not has_published_port(container.attrs):
            shared_result = shared_network_extended(
                client, container_id, container_name, container.attrs, api_key, timeout_seconds
            )
            if shared_result.get("finished_successful") == "true":
                return shared_result
            if shared_result.get("error_message"):
                return shared_result

        base_urls = container_base_urls(container.attrs)
        if not base_urls:
            return {
                "finished_successful": "false",
                "container_id": container_id,
                "container_name": container_name,
                "error_message": "Unable to determine a reachable container address",
            }
        deadline = time.monotonic() + max(timeout_seconds, 1)
        last_error = "no response"
        base_url = ""
        while time.monotonic() < deadline:
            for candidate in base_urls:
                try:
                    status, _, data = http_request(candidate + "/healthz", timeout=3)
                    if status == 200 and json.loads(data).get("status") == "ok":
                        base_url = candidate
                        break
                    last_error = f"{candidate}: " + (
                        data.decode("utf-8", errors="replace").strip() or f"HTTP {status}"
                    )
                except (OSError, json.JSONDecodeError, urllib.error.URLError) as error:
                    last_error = f"{candidate}: {error}"
            if base_url:
                break
            time.sleep(1)
        else:
            return {
                "finished_successful": "false",
                "container_id": container_id,
                "container_name": container_name,
                "error_message": f"Health check timed out: {last_error}",
            }

        checks: list[dict[str, str]] = []

        def check(name: str, action) -> None:
            try:
                action()
            except Exception as error:
                checks.append({"name": name, "status": "failed", "error": str(error)})
            else:
                checks.append({"name": name, "status": "passed"})

        def require(condition: bool, message: str) -> None:
            if not condition:
                raise ValueError(message)

        def plain_request(path: str, headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
            return http_request(base_url + path, headers=headers)

        def health_check() -> None:
            status, _, data = plain_request("/healthz")
            require(status == 200 and json.loads(data).get("status") == "ok",
                    "healthz did not return HTTP 200")
        check("health", health_check)

        def readiness_check() -> None:
            status, _, data = plain_request("/readyz")
            require(status == 200 and json.loads(data).get("status") == "ready", "readyz did not return ready")
        check("readiness", readiness_check)

        openapi_spec_version = ""

        def openapi_check() -> None:
            nonlocal openapi_spec_version
            status, _, data = plain_request("/openapi.yaml")
            openapi_spec_version = openapi_version(data)
            require(status == 200 and b"openapi: 3.1.0" in data and openapi_spec_version,
                    "OpenAPI 3.1 specification is unavailable")
        check("openapi", openapi_check)

        def website_check() -> None:
            status, headers, data = plain_request("/")
            require(status == 200 and b"Big QR Studio" in data, "Big QR Studio web interface is unavailable")
            csp = header_value(headers, "Content-Security-Policy")
            require("frame-ancestors *" in csp.lower() and "openstreetmap.org" in csp.lower()
                    and "X-Frame-Options" not in {key.title(): key for key in headers},
                    "hosted website iframe security headers are incorrect")
        check("website", website_check)

        def security_headers_check() -> None:
            status, headers, _ = plain_request("/")
            require(status == 200
                    and header_value(headers, "X-Content-Type-Options").lower() == "nosniff"
                    and "frame-ancestors *" in header_value(headers, "Content-Security-Policy").lower()
                    and not header_value(headers, "X-Frame-Options"),
                    "hosted website iframe security headers are incorrect")
        check("security_headers", security_headers_check)

        def embed_check() -> None:
            status, _, data = plain_request("/embed")
            require(status == 200 and b'data-embed="true"' in data, "embeddable QR Studio route is unavailable")
        check("embed_route", embed_check)

        def embed_query_check() -> None:
            status, _, data = plain_request("/?embed=1")
            require(status == 200 and b'data-embed="true"' in data, "compact embed query mode is unavailable")
        check("embed_query", embed_query_check)

        def nonwebsite_headers_check() -> None:
            status, headers, _ = plain_request("/api/v1/")
            require(status == 401
                    and header_value(headers, "X-Frame-Options").lower() == "deny"
                    and "frame-ancestors 'none'" in header_value(headers, "Content-Security-Policy").lower(),
                    "API routes do not remain framed-denied")
        check("nonwebsite_security_headers", nonwebsite_headers_check)

        def missing_key() -> None:
            status, _, _ = plain_request("/api/v1/")
            require(status == 401, f"missing API key returned HTTP {status}")
        check("missing_api_key", missing_key)

        def wrong_key() -> None:
            status, _, _ = plain_request("/api/v1/", {"X-API-Key": "definitely-wrong-key"})
            require(status == 401, f"wrong API key returned HTTP {status}")
        check("wrong_api_key", wrong_key)

        def bearer_auth() -> None:
            status, _, _ = plain_request("/api/v1/", {"Authorization": f"Bearer {api_key}"})
            require(status == 200, f"Bearer authentication returned HTTP {status}")
        check("bearer_auth", bearer_auth)

        def api_index() -> None:
            status, headers, data = plain_request("/api/v1/", {"X-API-Key": api_key})
            index_version = api_index_version(data)
            require(status == 200 and index_version
                    and index_version == openapi_spec_version
                    and b"POST /api/v1/qr/geolocation" in data
                    and b"POST /api/v1/batch/{type}" in data
                    and b'"endpoints"' in data,
                    "X-API-Key API index did not report a valid version or batch endpoint")
            require(header_value(headers, "X-RateLimit-Limit")
                    and header_value(headers, "X-RateLimit-Remaining")
                    and header_value(headers, "X-RateLimit-Reset"),
                    "rate-limit response headers are missing")
        check("api_index", api_index)
        check("rate_limit_headers", lambda: api_index())

        def geolocation_headers() -> None:
            status, headers, data = plain_request("/embed")
            require(status == 200
                    and "geolocation=(self)" in header_value(headers, "Permissions-Policy").lower()
                    and "openstreetmap.org" in header_value(headers, "Content-Security-Policy").lower(),
                    "geolocation/map preview security headers are missing")
        check("geolocation_map_security", geolocation_headers)

        def batch_request(payload: Any) -> bytes:
            status, _, data = json_request(base_url, "/api/v1/batch/url", api_key, payload)
            require(status == 200 and data.startswith(b"PK\x03\x04"), "batch URL request did not return a ZIP")
            require(batch_archive_is_valid(data), "batch ZIP contents are incomplete")
            return data

        def batch_url() -> None:
            batch_request({
                "items": [{"url": "https://example.org/one"}, {"url": "https://example.org/two"}],
                "size": 256,
                "recovery": "medium",
            })
        check("batch_url", batch_url)
        check("batch_items", batch_url)

        def batch_limit() -> None:
            items = [{"url": f"https://example.org/{i}"} for i in range(1, 102)]
            status, _, _ = json_request(base_url, "/api/v1/batch/url", api_key, {
                "items": items,
                "size": 256,
                "recovery": "medium",
            })
            require(status == 400, f"101-item batch did not enforce BATCH_MAX_ITEMS: HTTP {status}")
        check("batch_limit", batch_limit)

        def batch_multipart() -> None:
            csv_data = b"url\nhttps://example.org/csv-one\nhttps://example.org/csv-two\n"
            status, _, data = multipart_request(
                base_url + "/api/v1/batch/url",
                api_key,
                fields={"size": "256", "recovery": "medium"},
                files={"batch_file": ("batch.csv", csv_data, "text/csv")},
            )
            require(status == 200 and data.startswith(b"PK\x03\x04"), "CSV multipart batch did not return a ZIP")
        check("batch_multipart", batch_multipart)

        qr_endpoints = (
            ("url_qr", "/api/v1/qr/url", {"url": "https://example.org", "size": 256, "recovery": "medium"}, "url"),
            ("vcard_qr", "/api/v1/qr/vcard", {"first_name": "Ada", "last_name": "Lovelace", "organization": "Analytical Engines", "email": "ada@example.org", "size": 256, "recovery": "medium"}, "vcard"),
            ("wifi_qr", "/api/v1/qr/wifi", {"ssid": "Office-Guest", "password": "a-strong-password", "security": "WPA", "hidden": False, "size": 256, "recovery": "medium"}, "wifi"),
            ("calendar_qr", "/api/v1/qr/calendar", {"title": "Project review", "description": "Release review", "location": "Conference Room", "start": "2026-12-01T09:30:00Z", "end": "2026-12-01T10:30:00Z", "timezone": "Europe/London", "size": 256, "recovery": "medium"}, "calendar"),
            ("text_qr", "/api/v1/qr/text", {"text": "Extended QR test", "size": 256, "recovery": "medium"}, "text"),
            ("file_qr", "/api/v1/qr/file", {"filename": "hello.txt", "mime_type": "text/plain", "base64_content": "SGVsbG8=", "size": 256, "recovery": "medium"}, "file"),
            ("number_qr", "/api/v1/qr/number", {"number": "+1 555 0100", "size": 256, "recovery": "medium"}, "number"),
            ("email_qr", "/api/v1/qr/email", {"email": "ada@example.org", "subject": "QR test", "body": "Hello", "size": 256, "recovery": "medium"}, "email"),
            ("sms_qr", "/api/v1/qr/sms", {"phone": "+15550100", "body": "Hello", "size": 256, "recovery": "medium"}, "sms"),
            ("geolocation_qr", "/api/v1/qr/geolocation", {"latitude": 51.5074, "longitude": -0.1278, "label": "London", "size": 256, "recovery": "medium"}, "geolocation"),
        )
        for name, path, payload, expected_type in qr_endpoints:
            def qr_check(path=path, payload=payload, expected_type=expected_type) -> None:
                status, _, data = json_request(base_url, path, api_key, payload)
                require(status == 200, f"endpoint returned HTTP {status}")
                qr_code = json.loads(data).get("qr_code", {})
                require(qr_code.get("type") == expected_type
                        and qr_code.get("format") == "png"
                        and isinstance(qr_code.get("png_base64"), str)
                        and str(qr_code.get("data_uri", "")).startswith("data:image/png;base64,"),
                        "invalid QR response")
            check(name, qr_check)

        def image_options() -> None:
            status, _, data = json_request(base_url, "/api/v1/qr/text", api_key,
                                           {"text": "Image options test", "size": 512, "recovery": "high"})
            qr_code = json.loads(data).get("qr_code", {}) if status == 200 else {}
            require(status == 200 and qr_code.get("size") == 512 and qr_code.get("recovery") == "high",
                    "size or recovery options were not honored")
        check("image_options", image_options)

        def invalid_image_options() -> None:
            status1, _, _ = json_request(base_url, "/api/v1/qr/text", api_key,
                                         {"text": "Invalid size", "size": 127, "recovery": "medium"})
            status2, _, _ = json_request(base_url, "/api/v1/qr/text", api_key,
                                         {"text": "Invalid recovery", "size": 256, "recovery": "invalid"})
            require(status1 == 400 and status2 == 400, "invalid size or recovery did not return HTTP 400")
        check("invalid_image_options", invalid_image_options)

        tiny_png = make_test_png(16)

        def custom_logo() -> None:
            status, _, data = json_request(base_url, "/api/v1/qr/text", api_key, {
                "text": "Custom logo test", "size": 256, "recovery": "medium",
                "show_logo": True, "logo_png_base64": base64.b64encode(tiny_png).decode("ascii"),
            })
            qr_code = json.loads(data).get("qr_code", {}) if status == 200 else {}
            require(status == 200 and qr_code.get("logo_included") is True
                    and qr_code.get("logo_source") == "custom"
                    and qr_code.get("recovery") == "highest",
                    "custom PNG logo was not accepted")
        check("custom_logo", custom_logo)

        def fallback_logo() -> None:
            status, _, data = json_request(base_url, "/api/v1/qr/text", api_key, {
                "text": "Fallback logo test", "size": 256, "recovery": "medium", "show_logo": True,
            })
            qr_code = json.loads(data).get("qr_code", {}) if status == 200 else {}
            require(status == 200 and qr_code.get("logo_included") is True
                    and qr_code.get("logo_source") == "fallback"
                    and qr_code.get("recovery") == "highest",
                    "fallback logo was not used")
        check("fallback_logo", fallback_logo)

        def multipart_logo() -> None:
            status, _, data = multipart_request(
                base_url + "/api/v1/qr/url", api_key,
                fields={"url": "https://example.org/multipart", "size": "256", "recovery": "high", "show_logo": "true"},
                files={"logo": ("logo.png", tiny_png, "image/png")},
            )
            qr_code = json.loads(data).get("qr_code", {}) if status == 200 else {}
            require(status == 200 and qr_code.get("type") == "url"
                    and qr_code.get("logo_source") == "custom"
                    and qr_code.get("recovery") == "highest",
                    "multipart logo request failed")
        check("multipart_logo", multipart_logo)

        def multipart_logo_file() -> None:
            status, _, data = multipart_request(
                base_url + "/api/v1/qr/url", api_key,
                fields={"url": "https://example.org/multipart-file", "size": "256", "recovery": "medium", "show_logo": "true"},
                files={"logo_file": ("logo.png", tiny_png, "image/png")},
            )
            qr_code = json.loads(data).get("qr_code", {}) if status == 200 else {}
            require(status == 200 and qr_code.get("logo_source") == "custom"
                    and qr_code.get("recovery") == "highest",
                    "logo_file multipart upload failed")
        check("multipart_logo_file", multipart_logo_file)

        def invalid_logo() -> None:
            status, _, _ = json_request(base_url, "/api/v1/qr/text", api_key, {
                "text": "Invalid logo test", "show_logo": True,
                "logo_png_base64": "bm90LXBuZw==", "size": 256, "recovery": "medium",
            })
            require(status == 400, f"invalid Base64 PNG logo did not return HTTP 400: HTTP {status}")
        check("invalid_logo", invalid_logo)

        invalid_payloads = (
            ("/api/v1/qr/url", {"url": "not-a-url", "size": 256, "recovery": "medium"}),
            ("/api/v1/qr/vcard", {"first_name": "", "last_name": "", "size": 256, "recovery": "medium"}),
            ("/api/v1/qr/wifi", {"ssid": "Office", "password": "", "security": "WPA", "size": 256, "recovery": "medium"}),
            ("/api/v1/qr/calendar", {"title": "Bad date", "start": "not-a-date", "all_day": False, "size": 256, "recovery": "medium"}),
            ("/api/v1/qr/text", {"text": "", "size": 256, "recovery": "medium"}),
            ("/api/v1/qr/number", {"number": "abc", "size": 256, "recovery": "medium"}),
            ("/api/v1/qr/email", {"email": "not-an-email", "size": 256, "recovery": "medium"}),
            ("/api/v1/qr/file", {"filename": "", "mime_type": "text/plain", "base64_content": "SGVsbG8=", "size": 256, "recovery": "medium"}),
            ("/api/v1/qr/sms", {"phone": "", "body": "Hello", "size": 256, "recovery": "medium"}),
            ("/api/v1/qr/geolocation", {"latitude": 91, "longitude": 0, "size": 256, "recovery": "medium"}),
        )

        def payload_validation() -> None:
            for path, payload in invalid_payloads:
                status, _, _ = json_request(base_url, path, api_key, payload)
                require(status == 400, f"{path} invalid payload returned HTTP {status}")
        check("payload_validation", payload_validation)

        def malformed_json() -> None:
            status, _, _ = http_request(
                base_url + "/api/v1/qr/text", "POST", b"{",
                {"Content-Type": "application/json", "X-API-Key": api_key},
            )
            require(status == 400, f"malformed JSON returned HTTP {status}")
        check("malformed_json", malformed_json)

        def unknown_fields() -> None:
            status, _, _ = json_request(base_url, "/api/v1/qr/text", api_key,
                                        {"text": "Unknown field", "unexpected": "value", "size": 256, "recovery": "medium"})
            require(status == 400, f"unknown JSON field returned HTTP {status}")
        check("unknown_fields", unknown_fields)

        def png_integrity() -> None:
            status, _, data = json_request(base_url, "/api/v1/qr/text", api_key,
                                           {"text": "PNG validation test", "size": 256, "recovery": "medium"})
            require(status == 200, f"PNG validation request returned HTTP {status}")
            png_base64 = json.loads(data).get("qr_code", {}).get("png_base64")
            require(isinstance(png_base64, str), "png_base64 is missing")
            png = base64.b64decode(png_base64, validate=True)
            require(png.startswith(b"\x89PNG\r\n\x1a\n"), "png_base64 did not contain a valid PNG")
        check("png_integrity", png_integrity)

        failed = sum(1 for check_result in checks if check_result["status"] != "passed")
        return {
            "finished_successful": "true" if failed == 0 else "false",
            "error_message": f"{failed} check(s) failed" if failed else "",
            "container_id": container_id,
            "container_name": container_name,
            "checks": checks,
            "skipped": [{"name": "qr_payload_decoding", "reason": "No QR decoder is assumed available in the container"}],
        }
    except (DockerException, NotFound, OSError, urllib.error.URLError, json.JSONDecodeError) as error:
        logger.error("Docker operation failed during QR Code test (%s)", type(error).__name__)
        return {"finished_successful": "false", "error_message": f"Docker operation failed: {error}"}
    finally:
        if client is not None:
            client.close()


def header_value(headers: dict[str, str], name: str) -> str:
    lowered = name.lower()
    for key, value in headers.items():
        if key.lower() == lowered:
            return value
    return ""


def batch_archive_is_valid(data: bytes) -> bool:
    if not data.startswith(b"PK\x03\x04"):
        return False
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = set(archive.namelist())
        return {"qr-001.png", "qr-002.png", "manifest.csv"} <= names
    except zipfile.BadZipFile:
        return False


def multipart_request(url: str, api_key: str, fields: dict[str, str],
                      files: dict[str, tuple[str, bytes, str]]) -> tuple[int, dict[str, str], bytes]:
    boundary = "----windmill-qr-code-test"
    chunks = []
    for name, value in fields.items():
        chunks.extend([
            f"--{boundary}\r\n".encode(),
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode(),
            value.encode("utf-8"),
            b"\r\n",
        ])
    for name, (filename, content, content_type) in files.items():
        chunks.extend([
            f"--{boundary}\r\n".encode(),
            f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'.encode(),
            f"Content-Type: {content_type}\r\n\r\n".encode(),
            content,
            b"\r\n",
        ])
    chunks.append(f"--{boundary}--\r\n".encode())
    body = b"".join(chunks)
    return http_request(url, "POST", body, {
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "X-API-Key": api_key,
    })


def listen_port(attrs: Any) -> int:
    if not isinstance(attrs, dict):
        return 8080
    env_entries = attrs.get("Config", {}).get("Env", []) or []
    for entry in env_entries:
        name, separator, value = entry.partition("=")
        if separator and name == "LISTEN_ADDRESS":
            port = value.rsplit(":", 1)[-1]
            try:
                parsed = int(port)
                if 1 <= parsed <= 65535:
                    return parsed
            except ValueError:
                pass
    return 8080


def container_base_urls(attrs: Any) -> list[str]:
    port = listen_port(attrs)
    if not isinstance(attrs, dict):
        return [f"http://127.0.0.1:{port}"]

    candidates: list[str] = []
    ports = attrs.get("NetworkSettings", {}).get("Ports", {}) or {}
    bindings = ports.get(f"{port}/tcp") or ports.get("8080/tcp")
    if bindings:
        host_port = bindings[0].get("HostPort")
        if host_port:
            docker_host = os.environ.get("DOCKER_HOST") or "tcp://docker-test-daemon:2375"
            parsed = urllib.parse.urlparse(docker_host)
            host = parsed.hostname or "127.0.0.1"
            if docker_host.startswith("unix://"):
                host = "127.0.0.1"
            candidates.append(f"http://{host}:{host_port}")

    candidates.append(f"http://127.0.0.1:{port}")
    for network in (attrs.get("NetworkSettings", {}).get("Networks", {}) or {}).values():
        ip_address = network.get("IPAddress")
        if ip_address:
            candidates.append(f"http://{ip_address}:{port}")

    ip_address = attrs.get("NetworkSettings", {}).get("IPAddress")
    if ip_address:
        candidates.append(f"http://{ip_address}:{port}")

    unique: list[str] = []
    for candidate in candidates:
        if candidate not in unique:
            unique.append(candidate)
    return unique


def container_base_url(attrs: Any) -> str:
    urls = container_base_urls(attrs)
    return urls[0] if urls else f"http://127.0.0.1:{listen_port(attrs)}"
