#requirements:
#docker==7.1.0
#wmill

import io
import json
import logging
import os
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

RELEASE_VERSION = "v2.5.0-hardened-rc"


def http_request(url: str, method: str = "GET", body: bytes | None = None,
                 headers: dict[str, str] | None = None, timeout: int = 15) -> tuple[int, dict[str, str], bytes]:
    request = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.status, dict(response.headers.items()), response.read()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers.items()), error.read()


def main(container_id: str, timeout_seconds: int = 60) -> dict[str, Any]:
    """Smoke-test the hardened QR Code API container."""
    if not container_id or not container_id.strip():
        return {"finished_successful": "false", "error_message": "container_id is required"}

    try:
        api_key = wmill.get_variable("f/Image_Testing/qr_code_api_key")
    except Exception:
        logger.error("Failed to retrieve the QR Code API key from Windmill")
        return {"finished_successful": "false", "error_message": "Could not retrieve QR Code API key"}

    if not isinstance(api_key, str) or not api_key:
        return {"finished_successful": "false", "error_message": "QR Code API key is missing"}
    if len(api_key) < 32:
        return {
            "finished_successful": "false",
            "error_message": "QR Code API key must contain at least 32 characters",
        }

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
            return {
                "finished_successful": "false",
                "container_id": container_id,
                "container_name": container_name,
                "error_message": f"Container is not running: {container.status}",
            }

        base_urls = container_base_urls(container.attrs)
        if not base_urls:
            return {
                "finished_successful": "false",
                "container_id": container_id,
                "container_name": container_name,
                "error_message": "Unable to determine a reachable container address",
            }
        deadline = time.monotonic() + max(timeout_seconds, 1)
        last_error = "No health response"
        health: dict[str, Any] | None = None
        base_url = ""
        while time.monotonic() < deadline:
            container.reload()
            if container.status != "running":
                return {
                    "finished_successful": "false",
                    "container_id": container_id,
                    "container_name": container_name,
                    "error_message": f"Container stopped before it became healthy: {container.status}",
                }
            for candidate in base_urls:
                try:
                    status, _, data = http_request(f"{candidate}/healthz", timeout=3)
                    payload = json.loads(data)
                    if status == 200 and payload.get("status") == "ok":
                        health = {"status": "ok", "http_status": 200}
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
        if health is None:
            return {
                "finished_successful": "false",
                "container_id": container_id,
                "container_name": container_name,
                "error_message": f"Timed out waiting for /healthz: {last_error}",
            }

        status, headers, data = http_request(f"{base_url}/readyz")
        if status != 200 or json.loads(data).get("status") != "ready":
            return smoke_failure(container_id, container_name, health, "Readiness probe is not ready")
        readiness = {"status": "ready", "http_status": 200}

        status, headers, data = http_request(f"{base_url}/")
        website = {"http_status": status, "embed_allowed": True}
        if status != 200 or b"Big QR Studio" not in data:
            return smoke_failure(container_id, container_name, health, "Big QR Studio web interface is unavailable")
        if not header_allows_hosted_embed(headers):
            return smoke_failure(container_id, container_name, health, "Hosted website framing security headers are not embeddable")
        website["embed_allowed"] = True

        status, _, data = http_request(f"{base_url}/embed")
        if status != 200 or b'data-embed="true"' not in data:
            return smoke_failure(container_id, container_name, health, "Embeddable QR Studio route is unavailable")
        embed = {"http_status": 200, "compact": False}

        status, _, data = http_request(f"{base_url}/?embed=1")
        if status != 200 or b'data-embed="true"' not in data:
            return smoke_failure(container_id, container_name, health, "Compact embed query mode is unavailable")
        compact_embed = {"http_status": 200, "compact": True}

        status, _, data = http_request(f"{base_url}/openapi.yaml")
        if status != 200 or b"openapi: 3.1.0" not in data or RELEASE_VERSION.encode() not in data:
            return smoke_failure(container_id, container_name, health, "Public OpenAPI specification is unavailable")
        openapi = {"http_status": 200, "version": RELEASE_VERSION}

        unauthenticated_status, _, _ = http_request(f"{base_url}/api/v1/")
        if unauthenticated_status != 401:
            return smoke_failure(container_id, container_name, health, f"Unauthenticated API request returned HTTP {unauthenticated_status}")

        wrong_status, _, _ = http_request(
            f"{base_url}/api/v1/",
            headers={"X-API-Key": "definitely-wrong-key"},
        )
        if wrong_status != 401:
            return smoke_failure(container_id, container_name, health, f"Wrong API key returned HTTP {wrong_status}")

        bearer_status, bearer_headers, bearer_data = http_request(
            f"{base_url}/api/v1/",
            headers={"Authorization": f"Bearer {api_key}"},
        )
        if (bearer_status != 200 or RELEASE_VERSION.encode() not in bearer_data
                or b"POST /api/v1/batch/{type}" not in bearer_data):
            return smoke_failure(container_id, container_name, health, "Bearer index validation failed")
        if not header_present(bearer_headers, "X-RateLimit-Limit"):
            return smoke_failure(container_id, container_name, health, "Rate-limit response headers are missing")
        api_index = {"http_status": 200, "version": RELEASE_VERSION}

        text_body = json.dumps({
            "text": "Windmill smoke test",
            "size": 256,
            "recovery": "medium",
        }).encode("utf-8")
        qr_status, _, qr_data = http_request(
            f"{base_url}/api/v1/qr/text",
            method="POST",
            body=text_body,
            headers={"Content-Type": "application/json", "X-API-Key": api_key},
        )
        if qr_status != 200:
            return smoke_failure(container_id, container_name, health, f"Authenticated /qr/text request returned HTTP {qr_status}")
        qr_payload = json.loads(qr_data)
        qr_code = qr_payload.get("qr_code")
        if not isinstance(qr_code, dict):
            return smoke_failure(container_id, container_name, health, "QR response is missing qr_code")

        app_status, _, app_data = http_request(f"{base_url}/app.js")
        geolocation = {
            "http_status": app_status,
            "has_location_shortcut": b"Use my current location" in app_data,
            "has_map_preview": b"openstreetmap.org/export/embed.html" in app_data,
        }
        if (app_status != 200 or not geolocation["has_location_shortcut"]
                or not geolocation["has_map_preview"]):
            return smoke_failure(container_id, container_name, health, "Geolocation shortcut or OpenStreetMap preview is unavailable")

        batch_body = json.dumps({
            "items": [
                {"url": "https://example.org/one"},
                {"url": "https://example.org/two"},
            ],
            "size": 256,
            "recovery": "medium",
        }).encode("utf-8")
        batch_status, _, batch_data = http_request(
            f"{base_url}/api/v1/batch/url",
            method="POST",
            body=batch_body,
            headers={"Content-Type": "application/json", "X-API-Key": api_key},
        )
        if batch_status != 200:
            return smoke_failure(container_id, container_name, health, f"Batch URL request returned HTTP {batch_status}")
        if not batch_data.startswith(b"PK\x03\x04"):
            return smoke_failure(container_id, container_name, health, "Batch response is not a valid ZIP archive")
        with zipfile.ZipFile(io.BytesIO(batch_data)) as archive:
            names = set(archive.namelist())
        if {"qr-001.png", "qr-002.png", "manifest.csv"} - names:
            return smoke_failure(container_id, container_name, health, "Batch ZIP contents are incomplete")
        batch = {
            "http_status": 200,
            "is_zip": True,
            "has_qr_images": True,
            "has_manifest": True,
        }

        png_base64 = qr_code.get("png_base64")
        if not isinstance(png_base64, str) or not png_base64:
            return smoke_failure(container_id, container_name, health, "QR response has no png_base64 field")
        try:
            png = __import__("base64").b64decode(png_base64, validate=True)
        except Exception:
            return smoke_failure(container_id, container_name, health, "png_base64 is not valid base64")
        if not png.startswith(b"\x89PNG\r\n\x1a\n"):
            return smoke_failure(container_id, container_name, health, "Decoded QR image is not a PNG")

        qr_report = {
            "http_status": 200,
            "content_type": "application/json",
            "size_bytes": len(png),
            "is_png": True,
            "has_png_base64": True,
            "has_data_uri": isinstance(qr_code.get("data_uri"), str)
            and qr_code["data_uri"].startswith("data:image/png;base64,"),
            "type": qr_code.get("type"),
            "format": qr_code.get("format"),
            "size": qr_code.get("size"),
            "recovery": qr_code.get("recovery"),
            "logo_included": qr_code.get("logo_included"),
        }

        return {
            "finished_successful": "true",
            "container_id": container_id,
            "container_name": container_name,
            "health": health,
            "readiness": readiness,
            "website": website,
            "embed": embed,
            "compact_embed": compact_embed,
            "geolocation": geolocation,
            "openapi": openapi,
            "unauthenticated_status": unauthenticated_status,
            "wrong_api_key_status": wrong_status,
            "bearer_status": bearer_status,
            "api_index": api_index,
            "batch": batch,
            "qr_code": qr_report,
        }
    except (DockerException, NotFound, OSError, urllib.error.URLError, json.JSONDecodeError) as error:
        logger.error("QR Code smoke test failed: %s", type(error).__name__)
        return {"finished_successful": "false", "error_message": f"QR Code smoke test failed: {error}"}
    finally:
        if client is not None:
            client.close()


def smoke_failure(container_id: str, container_name: str, health: dict[str, Any],
                  message: str) -> dict[str, Any]:
    return {
        "finished_successful": "false",
        "container_id": container_id,
        "container_name": container_name,
        "health": health,
        "error_message": message,
    }


def header_present(headers: dict[str, str], name: str) -> bool:
    lowered = name.lower()
    return any(key.lower() == lowered for key in headers)


def header_allows_hosted_embed(headers: dict[str, str]) -> bool:
    csp = next((value for key, value in headers.items()
                if key.lower() == "content-security-policy"), "")
    permissions = next((value for key, value in headers.items()
                        if key.lower() == "permissions-policy"), "")
    no_x_frame = not header_present(headers, "X-Frame-Options")
    return "frame-ancestors *" in csp.lower() and no_x_frame and "openstreetmap.org" in csp.lower() and "geolocation=(self)" in permissions.lower()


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
