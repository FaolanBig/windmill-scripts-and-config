import importlib.util
import json
import io
import struct
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import MagicMock, patch


class DockerException(Exception):
    pass


class NotFound(DockerException):
    pass


docker = types.ModuleType("docker")
docker.DockerClient = MagicMock()
docker_errors = types.ModuleType("docker.errors")
docker_errors.DockerException = DockerException
docker_errors.NotFound = NotFound
wmill = types.ModuleType("wmill")
TEST_API_KEY = "test-api-key-at-least-32-characters"
wmill.get_variable = MagicMock(return_value=TEST_API_KEY)

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {"docker": docker, "docker.errors": docker_errors, "wmill": wmill}):
        spec.loader.exec_module(module)
    return module


smoke = load(
    "qr_code_generator_smoke_test",
    ROOT / "specific/docker/image_testing/qr-code-generator/qr_code_generator_smoke_test.py",
)
extended = load(
    "qr_code_generator_extended_test",
    ROOT / "specific/docker/image_testing/qr-code-generator/qr_code_generator_extended_test.py",
)


class QRCodeTestScripts(unittest.TestCase):
    def setUp(self):
        docker.DockerClient.reset_mock()
        wmill.get_variable.reset_mock()
        wmill.get_variable.return_value = TEST_API_KEY
        wmill.get_variable.side_effect = None

    def test_custom_logo_fixture_is_valid_png_dimension(self):
        png = extended.make_test_png(16)
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        width, height, bit_depth, color_type = struct.unpack(">IIBB", png[16:26])
        self.assertEqual((width, height), (16, 16))
        self.assertEqual((bit_depth, color_type), (8, 2))

    def test_smoke_success_and_key_handling(self):
        client = MagicMock()
        docker.DockerClient.return_value = client
        container = client.containers.get.return_value
        container.status = "running"
        container.name = "qr-container"
        container.attrs = {
            "Config": {"Env": ["LISTEN_ADDRESS=:8080", f"API_KEY={TEST_API_KEY}"]},
            "NetworkSettings": {"Ports": {"8080/tcp": [{"HostPort": "18080"}]}, "Networks": {}},
        }

        def fake_http_request(url, method="GET", body=None, headers=None, timeout=15):
            if url.endswith("/healthz"):
                return 200, {}, b'{"status":"ok"}'
            if url.endswith("/readyz"):
                return 200, {}, b'{"status":"ready"}'
            if url.endswith("/api/v1/"):
                if headers and headers.get("X-API-Key") == TEST_API_KEY:
                    return 200, {"X-RateLimit-Limit": "60", "X-RateLimit-Remaining": "59", "X-RateLimit-Reset": "123"}, (
                        b'{"name":"QR Code API","version":"v2.5.0-hardened-rc","endpoints":["POST /api/v1/batch/{type}"]}'
                    )
                if headers and headers.get("Authorization") == f"Bearer {TEST_API_KEY}":
                    return 200, {"X-RateLimit-Limit": "60", "X-RateLimit-Remaining": "59", "X-RateLimit-Reset": "123"}, (
                        b'{"name":"QR Code API","version":"v2.5.0-hardened-rc","endpoints":["POST /api/v1/batch/{type}"]}'
                    )
                return 401, {}, b'{"error":{"code":"Unauthorized"}}'
            if url.endswith("/") and "/api/v1/" not in url:
                return 200, {
                    "Content-Security-Policy": "frame-ancestors *; frame-src https://openstreetmap.org",
                    "Permissions-Policy": "geolocation=(self)",
                }, b"<title>Big QR Studio</title>"
            if url.endswith("/embed"):
                return 200, {}, b'<main data-embed="true"></main>'
            if url.endswith("/?embed=1"):
                return 200, {}, b'<main data-embed="true"></main>'
            if url.endswith("/openapi.yaml"):
                return 200, {}, b"openapi: 3.1.0\ninfo:\n  version: v2.5.0-hardened-rc"
            if url.endswith("/app.js"):
                return 200, {}, b"Use my current location openstreetmap.org/export/embed.html"
            if "/qr/text" in url:
                qr = {
                    "qr_code": {
                        "type": "text", "format": "png", "size": 256, "recovery": "medium",
                        "logo_included": False,
                        "png_base64": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
                        "data_uri": "data:image/png;base64,AAAA",
                    }
                }
                return 200, {"Content-Type": "application/json"}, json.dumps(qr).encode()
            if "/batch/" in url:
                archive = io.BytesIO()
                import zipfile
                with zipfile.ZipFile(archive, "w") as output:
                    output.writestr("qr-001.png", b"\x89PNG\r\n\x1a\n")
                    output.writestr("qr-002.png", b"\x89PNG\r\n\x1a\n")
                    output.writestr("manifest.csv", b"url\n")
                return 200, {}, archive.getvalue()
            return 404, {}, b"{}"

        with patch.object(smoke, "http_request", side_effect=fake_http_request):
            result = smoke.main("container")
        self.assertEqual(result["finished_successful"], "true")
        self.assertEqual(result["container_name"], "qr-container")
        self.assertEqual(result["readiness"]["status"], "ready")
        self.assertEqual(result["embed"]["compact"], False)
        self.assertEqual(result["compact_embed"]["compact"], True)
        self.assertEqual(result["geolocation"]["has_map_preview"], True)
        self.assertEqual(result["batch"]["is_zip"], True)
        self.assertEqual(result["api_index"]["version"], "v2.5.0-hardened-rc")
        container.exec_run.assert_not_called()

    def test_extended_exec_report(self):
        client = MagicMock()
        docker.DockerClient.return_value = client
        container = client.containers.get.return_value
        container.status = "running"
        container.name = "qr-container"
        container.attrs = {
            "Config": {"Env": ["LISTEN_ADDRESS=:8080"]},
            "NetworkSettings": {"Ports": {"8080/tcp": [{"HostPort": "18080"}]}, "Networks": {}},
        }

        def fake_http_request(url, method="GET", body=None, headers=None, timeout=15):
            if url.endswith("/healthz"):
                return 200, {}, b'{"status":"ok"}'
            if url.endswith("/readyz"):
                return 200, {}, b'{"status":"ready"}'
            if url.endswith("/openapi.yaml"):
                return 200, {}, b"openapi: 3.1.0\ninfo:\n  version: v2.5.0-hardened-rc"
            if url.endswith("/") and "/api/v1/" not in url:
                return 200, {
                    "X-Content-Type-Options": "nosniff",
                    "Content-Security-Policy": "frame-ancestors *; frame-src https://openstreetmap.org",
                    "Permissions-Policy": "geolocation=(self)",
                }, b"<main data-embed=\"true\">Big QR Studio</main>"
            if url.endswith("/embed"):
                return 200, {
                    "X-Content-Type-Options": "nosniff",
                    "Content-Security-Policy": "frame-ancestors *; frame-src https://openstreetmap.org",
                    "Permissions-Policy": "geolocation=(self)",
                }, b"<main data-embed=\"true\"></main>"
            if url.endswith("/?embed=1"):
                return 200, {}, b"<main data-embed=\"true\"></main>"
            if url.endswith("/api/v1/") or "/api/v1/" in url:
                if url.endswith("/api/v1/"):
                    auth = headers or {}
                    if auth.get("X-API-Key") == TEST_API_KEY or auth.get("Authorization") == f"Bearer {TEST_API_KEY}":
                        return 200, {
                            "X-RateLimit-Limit": "60",
                            "X-RateLimit-Remaining": "59",
                            "X-RateLimit-Reset": "123",
                            "X-Frame-Options": "DENY",
                            "Content-Security-Policy": "frame-ancestors 'none'",
                        }, b'{"version":"v2.5.0-hardened-rc","endpoints":["POST /api/v1/qr/geolocation","POST /api/v1/batch/{type}"]}'
                    return 401, {
                        "X-Frame-Options": "DENY",
                        "Content-Security-Policy": "frame-ancestors 'none'",
                    }, b'{"error":{"code":"Unauthorized"}}'

            if "/batch/" in url:
                if body:
                    try:
                        batch_payload = json.loads(body)
                        if len(batch_payload.get("items", [])) > 100:
                            return 400, {}, b'{"error":{"code":"Bad Request"}}'
                    except json.JSONDecodeError:
                        pass
                archive = io.BytesIO()
                import zipfile
                with zipfile.ZipFile(archive, "w") as output:
                    output.writestr("qr-001.png", b"\x89PNG\r\n\x1a\n")
                    output.writestr("qr-002.png", b"\x89PNG\r\n\x1a\n")
                    output.writestr("manifest.csv", b"url\n")
                return 200, {}, archive.getvalue()

            if method == "POST" and "/api/v1/qr/" in url:
                if body == b"{":
                    return 400, {}, b'{"error":{"code":"Bad Request"}}'
                content_type = (headers or {}).get("Content-Type", "")
                if "multipart/form-data" in content_type:
                    qr_type = url.rsplit("/", 1)[-1]
                    qr = {
                        "qr_code": {
                            "type": qr_type,
                            "format": "png",
                            "size": 256,
                            "recovery": "highest",
                            "logo_included": True,
                            "logo_source": "custom",
                            "png_base64": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
                            "data_uri": "data:image/png;base64,AAAA",
                        }
                    }
                    return 200, {"Content-Type": "application/json"}, json.dumps(qr).encode()
                data = json.loads(body) if body and content_type == "application/json" else {}
                multipart_logo = body and b"multipart/form-data" in (headers or {}).get("Content-Type", "").encode()
                multipart_logo = bool(multipart_logo)
                if "unexpected" in data or data.get("text") == "" or data.get("size") == 127 or data.get("recovery") == "invalid":
                    return 400, {}, b'{"error":{"code":"Bad Request"}}'
                if data.get("url") == "not-a-url" or data.get("latitude", 0) > 90:
                    return 400, {}, b'{"error":{"code":"Bad Request"}}'
                if data.get("first_name") == "" or data.get("password") == "" or data.get("start") == "not-a-date":
                    return 400, {}, b'{"error":{"code":"Bad Request"}}'
                if data.get("number") == "abc" or data.get("email") == "not-an-email":
                    return 400, {}, b'{"error":{"code":"Bad Request"}}'
                if data.get("filename") == "" or data.get("phone") == "":
                    return 400, {}, b'{"error":{"code":"Bad Request"}}'
                if data.get("logo_png_base64") == "bm90LXBuZw==":
                    return 400, {}, b'{"error":{"code":"Bad Request"}}'
                qr_type = url.rsplit("/", 1)[-1]
                qr = {
                    "qr_code": {
                        "type": qr_type,
                        "format": "png",
                        "size": data.get("size", 256),
                        "recovery": "highest" if data.get("show_logo") else data.get("recovery", "medium"),
                        "logo_included": bool(data.get("show_logo")),
                        "logo_source": "fallback" if data.get("show_logo") and not data.get("logo_png_base64") else "custom",
                        "png_base64": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
                        "data_uri": "data:image/png;base64,AAAA",
                    }
                }
                return 200, {"Content-Type": "application/json"}, json.dumps(qr).encode()
            if body == b"{":
                return 400, {}, b'{"error":{"code":"Bad Request"}}'
            return 404, {}, b'{}'

        with patch.object(extended, "http_request", side_effect=fake_http_request):
            result = extended.main("container")
        self.assertEqual(result["finished_successful"], "true", result)
        self.assertEqual(result["container_name"], "qr-container")
        container.exec_run.assert_not_called()

    def test_missing_inputs_and_stopped_container(self):
        self.assertEqual(extended.main("")["finished_successful"], "false")
        self.assertEqual(extended.main("container", 0)["finished_successful"], "false")

        client = MagicMock()
        docker.DockerClient.return_value = client
        container = client.containers.get.return_value
        container.status = "exited"
        container.name = "qr-container"
        container.attrs = {
            "Config": {"Env": []},
            "NetworkSettings": {"Ports": {"8080/tcp": [{"HostPort": "18080"}]}, "Networks": {}},
        }
        container.exec_run.return_value = types.SimpleNamespace(exit_code=1, output=b"secret")
        result = extended.main("container")
        self.assertEqual(result["finished_successful"], "false")
        self.assertNotIn("secret", result["error_message"])

    def test_container_base_url_candidates_include_published_port_and_network_ip(self):
        attrs = {
            "Config": {"Env": ["LISTEN_ADDRESS=:8080"]},
            "NetworkSettings": {
                "Ports": {"8080/tcp": [{"HostIp": "0.0.0.0", "HostPort": "18080"}]},
                "IPAddress": "172.17.0.2",
                "Networks": {
                    "test-network": {"IPAddress": "172.18.0.2"},
                },
            },
        }
        candidates = smoke.container_base_urls(attrs)
        self.assertIn("http://127.0.0.1:8080", candidates)
        self.assertIn("http://172.17.0.2:8080", candidates)
        self.assertIn("http://172.18.0.2:8080", candidates)
        self.assertTrue(any(url.endswith(":18080") for url in candidates))

    def test_smoke_uses_shared_network_sidecar_when_port_is_not_published(self):
        client = MagicMock()
        docker.DockerClient.return_value = client
        container = client.containers.get.return_value
        container.status = "running"
        container.name = "qr-container"
        container.attrs = {
            "Config": {"Env": ["LISTEN_ADDRESS=:8080"]},
            "NetworkSettings": {"Ports": {}, "IPAddress": "172.17.0.2", "Networks": {}},
        }

        sidecar = client.containers.run.return_value
        sidecar.wait.return_value = {"StatusCode": 0}
        sidecar.logs.return_value = json.dumps({
            "finished_successful": "true",
            "readiness": {"status": "ready", "http_status": 200},
            "website": {"http_status": 200, "embed_allowed": True},
            "embed": {"http_status": 200, "compact": False},
            "compact_embed": {"http_status": 200, "compact": True},
            "geolocation": {"http_status": 200, "has_location_shortcut": True, "has_map_preview": True},
            "openapi": {"http_status": 200, "version": "v2.5.0-hardened-rc"},
            "unauthenticated_status": 401,
            "wrong_api_key_status": 401,
            "bearer_status": 200,
            "api_index": {"http_status": 200, "version": "v2.5.0-hardened-rc"},
            "batch": {"http_status": 200, "is_zip": True, "has_qr_images": True, "has_manifest": True},
            "qr_code": {
                "http_status": 200,
                "content_type": "application/json",
                "size_bytes": 100,
                "is_png": True,
                "has_png_base64": True,
                "has_data_uri": True,
                "type": "text",
                "format": "png",
                "size": 256,
                "recovery": "medium",
                "logo_included": False,
            },
        }).encode()

        result = smoke.main("container")
        self.assertEqual(result["finished_successful"], "true")
        _, kwargs = client.containers.run.call_args
        self.assertEqual(kwargs["network_mode"], "container:container")
        script = kwargs["command"][2]
        self.assertIn("curl --noproxy '*' -sS", script)

    def test_extended_uses_shared_network_sidecar_when_port_is_not_published(self):
        client = MagicMock()
        docker.DockerClient.return_value = client
        container = client.containers.get.return_value
        container.status = "running"
        container.name = "qr-container"
        container.attrs = {
            "Config": {"Env": ["LISTEN_ADDRESS=:8080"]},
            "NetworkSettings": {"Ports": {}, "IPAddress": "172.17.0.2", "Networks": {}},
        }

        sidecar = client.containers.run.return_value
        sidecar.wait.return_value = {"StatusCode": 0}
        sidecar.logs.return_value = json.dumps({
            "finished_successful": "true",
            "error_message": "",
            "checks": [{"name": name, "status": "passed"} for name in extended.REQUIRED_CHECKS]
            if hasattr(extended, "REQUIRED_CHECKS")
            else [],
            "skipped": [{"name": "qr_payload_decoding", "reason": "No QR decoder is assumed available"}],
        }).encode()

        result = extended.main("container")
        self.assertEqual(result["finished_successful"], "true")
        _, kwargs = client.containers.run.call_args
        self.assertEqual(kwargs["network_mode"], "container:container")


if __name__ == "__main__":
    unittest.main()
