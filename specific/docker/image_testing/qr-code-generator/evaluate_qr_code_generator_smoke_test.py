import logging
import os
from typing import Any


logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger(__name__)


def main(smoke_test_result: dict[str, Any] | None = None) -> dict[str, str]:
    if not isinstance(smoke_test_result, dict):
        logger.error("QR Code API smoke-test result is missing or invalid")
        return {
            "finished_successful": "false",
            "error_message": "QR Code API smoke-test result is missing or invalid",
        }

    if smoke_test_result.get("finished_successful") != "true":
        error = smoke_test_result.get("error_message")
        return {
            "finished_successful": "false",
            "error_message": error if isinstance(error, str) and error else
            "QR Code API smoke test did not report success",
        }

    errors: list[str] = []
    for field in ("container_id", "container_name"):
        value = smoke_test_result.get(field)
        if not isinstance(value, str) or not value.strip():
            errors.append(f"{field} is missing or invalid")

    health = smoke_test_result.get("health")
    if not isinstance(health, dict):
        errors.append("health result is missing or invalid")
    else:
        if health.get("status") != "ok":
            errors.append("health status is not ok")
        if type(health.get("http_status")) is not int or health["http_status"] != 200:
            errors.append("health HTTP status is not 200")

    readiness = smoke_test_result.get("readiness")
    if not isinstance(readiness, dict):
        errors.append("readiness result is missing or invalid")
    else:
        if readiness.get("status") != "ready":
            errors.append("readiness status is not ready")
        if type(readiness.get("http_status")) is not int or readiness["http_status"] != 200:
            errors.append("readiness HTTP status is not 200")

    for field in ("website", "embed", "compact_embed"):
        probe = smoke_test_result.get(field)
        if not isinstance(probe, dict):
            errors.append(f"{field} result is missing or invalid")
        elif type(probe.get("http_status")) is not int or probe["http_status"] != 200:
            errors.append(f"{field} HTTP status is not 200")

    geolocation = smoke_test_result.get("geolocation")
    if not isinstance(geolocation, dict):
        errors.append("geolocation result is missing or invalid")
    else:
        if type(geolocation.get("http_status")) is not int or geolocation["http_status"] != 200:
            errors.append("geolocation HTTP status is not 200")
        for field in ("has_location_shortcut", "has_map_preview"):
            if geolocation.get(field) is not True:
                errors.append(f"geolocation {field} is not true")

    openapi = smoke_test_result.get("openapi")
    if not isinstance(openapi, dict):
        errors.append("openapi result is missing or invalid")
    else:
        if type(openapi.get("http_status")) is not int or openapi["http_status"] != 200:
            errors.append("openapi HTTP status is not 200")
        if openapi.get("version") != "v2.3.0-rc":
            errors.append("OpenAPI version is not v2.3.0-rc")

    website = smoke_test_result.get("website")
    if isinstance(website, dict) and website.get("embed_allowed") is not True:
        errors.append("hosted website embed framing is not enabled")

    embed = smoke_test_result.get("embed")
    if isinstance(embed, dict) and embed.get("compact") is not False:
        errors.append("embed route is not marked non-compact")

    compact_embed = smoke_test_result.get("compact_embed")
    if isinstance(compact_embed, dict) and compact_embed.get("compact") is not True:
        errors.append("compact embed mode is not enabled")

    unauthenticated_status = smoke_test_result.get("unauthenticated_status")
    if type(unauthenticated_status) is not int or unauthenticated_status != 401:
        errors.append("unauthenticated HTTP status is not 401")

    wrong_api_key_status = smoke_test_result.get("wrong_api_key_status")
    if type(wrong_api_key_status) is not int or wrong_api_key_status != 401:
        errors.append("wrong-API-key HTTP status is not 401")

    bearer_status = smoke_test_result.get("bearer_status")
    if type(bearer_status) is not int or bearer_status != 200:
        errors.append("Bearer-auth HTTP status is not 200")

    batch = smoke_test_result.get("batch")
    if not isinstance(batch, dict):
        errors.append("batch result is missing or invalid")
    else:
        if type(batch.get("http_status")) is not int or batch["http_status"] != 200:
            errors.append("batch HTTP status is not 200")
        for field in ("is_zip", "has_qr_images", "has_manifest"):
            if batch.get(field) is not True:
                errors.append(f"batch {field} is not true")

    api_index = smoke_test_result.get("api_index")
    if not isinstance(api_index, dict):
        errors.append("API index result is missing or invalid")
    else:
        if type(api_index.get("http_status")) is not int or api_index["http_status"] != 200:
            errors.append("API index HTTP status is not 200")
        if api_index.get("version") != "v2.3.0-rc":
            errors.append("API index version is not v2.3.0-rc")

    qr_code = smoke_test_result.get("qr_code")
    if not isinstance(qr_code, dict):
        errors.append("qr_code result is missing or invalid")
    else:
        if type(qr_code.get("http_status")) is not int or qr_code["http_status"] != 200:
            errors.append("QR-code HTTP status is not 200")
        content_type = qr_code.get("content_type")
        if not isinstance(content_type, str) or "application/json" not in content_type:
            errors.append("QR-code content type is invalid")
        size = qr_code.get("size_bytes")
        if type(size) is not int or size <= 0:
            errors.append("QR-code PNG size is not a positive integer")
        if qr_code.get("type") != "text":
            errors.append("QR-code type is not text")
        if qr_code.get("format") != "png":
            errors.append("QR-code format is not png")
        if qr_code.get("size") != 256:
            errors.append("QR-code size is not 256")
        if qr_code.get("recovery") != "medium":
            errors.append("QR-code recovery is not medium")
        for field in ("is_png", "has_png_base64", "has_data_uri"):
            if qr_code.get(field) is not True:
                errors.append(f"QR-code {field} is not true")
        if qr_code.get("logo_included") is not False:
            errors.append("QR-code logo_included is not false")

    if errors:
        logger.error("QR Code API smoke-test result failed validation")
        return {
            "finished_successful": "false",
            "error_message": "; ".join(errors),
        }

    logger.info("QR Code API smoke test succeeded")
    return {"finished_successful": "true", "error_message": ""}
