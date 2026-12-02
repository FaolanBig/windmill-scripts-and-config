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
        return {"finished_successful": "false", "error_message": "QR Code API smoke-test result is missing or invalid"}
    if smoke_test_result.get("finished_successful") != "true":
        error = smoke_test_result.get("error_message")
        return {
            "finished_successful": "false",
            "error_message": error if isinstance(error, str) and error else "QR Code API smoke test did not report success",
        }

    errors: list[str] = []
    for field in ("container_id", "container_name"):
        value = smoke_test_result.get(field)
        if not isinstance(value, str) or not value.strip():
            errors.append(f"{field} is missing or invalid")

    health = smoke_test_result.get("health")
    if not isinstance(health, dict):
        errors.append("health result is missing or invalid")
    elif health.get("status") != "ok" or type(health.get("http_status")) is not int or health["http_status"] != 200:
        errors.append("health result is invalid")

    readiness = smoke_test_result.get("readiness")
    if not isinstance(readiness, dict):
        errors.append("readiness result is missing or invalid")
    elif readiness.get("status") != "ready" or readiness.get("http_status") != 200:
        errors.append("readiness result is invalid")

    for field in ("website", "embed", "compact_embed"):
        probe = smoke_test_result.get(field)
        if not isinstance(probe, dict) or probe.get("http_status") != 200:
            errors.append(f"{field} result is missing or invalid")

    website = smoke_test_result.get("website")
    if isinstance(website, dict) and website.get("embed_allowed") is not True:
        errors.append("hosted website embed framing is not enabled")
    embed = smoke_test_result.get("embed")
    if isinstance(embed, dict) and embed.get("compact") is not False:
        errors.append("embed route is not marked non-compact")
    compact_embed = smoke_test_result.get("compact_embed")
    if isinstance(compact_embed, dict) and compact_embed.get("compact") is not True:
        errors.append("compact embed mode is not enabled")

    geolocation = smoke_test_result.get("geolocation")
    if not isinstance(geolocation, dict):
        errors.append("geolocation result is missing or invalid")
    else:
        if geolocation.get("http_status") != 200:
            errors.append("geolocation HTTP status is not 200")
        for field in ("has_location_shortcut", "has_map_preview"):
            if geolocation.get(field) is not True:
                errors.append(f"geolocation {field} is not true")

    openapi = smoke_test_result.get("openapi")
    if not isinstance(openapi, dict):
        errors.append("openapi result is missing or invalid")
    elif openapi.get("http_status") != 200 or not isinstance(openapi.get("version"), str) or not openapi["version"].strip():
        errors.append("OpenAPI version is missing or invalid")

    for field, expected in (
        ("unauthenticated_status", 401),
        ("wrong_api_key_status", 401),
        ("bearer_status", 200),
    ):
        if type(smoke_test_result.get(field)) is not int or smoke_test_result[field] != expected:
            errors.append(f"{field} is not {expected}")

    api_index = smoke_test_result.get("api_index")
    if not isinstance(api_index, dict):
        errors.append("API index result is missing or invalid")
    elif api_index.get("http_status") != 200 or not isinstance(api_index.get("version"), str) or not api_index["version"].strip():
        errors.append("API index version is missing or invalid")
    elif isinstance(openapi, dict) and api_index["version"] != openapi.get("version"):
        errors.append("OpenAPI and API index versions do not match")

    batch = smoke_test_result.get("batch")
    if not isinstance(batch, dict):
        errors.append("batch result is missing or invalid")
    else:
        if batch.get("http_status") != 200:
            errors.append("batch HTTP status is not 200")
        for field in ("is_zip", "has_qr_images", "has_manifest"):
            if batch.get(field) is not True:
                errors.append(f"batch {field} is not true")

    qr_code = smoke_test_result.get("qr_code")
    if not isinstance(qr_code, dict):
        errors.append("qr_code result is missing or invalid")
    else:
        if qr_code.get("http_status") != 200:
            errors.append("QR-code HTTP status is not 200")
        if "application/json" not in str(qr_code.get("content_type")):
            errors.append("QR-code content type is invalid")
        if type(qr_code.get("size_bytes")) is not int or qr_code["size_bytes"] <= 0:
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
        return {"finished_successful": "false", "error_message": "; ".join(errors)}
    logger.info("QR Code API smoke test succeeded")
    return {"finished_successful": "true", "error_message": ""}
