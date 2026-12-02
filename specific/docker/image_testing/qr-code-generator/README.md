# QR Code Generator image testing

This directory contains Windmill scripts for testing the
[QR Code API Server v2.5.0-hardened-rc](https://github.com/FaolanBig/qr-code_api_server/tree/release_version_v2.5.0-hardened-rc).

- `qr_code_generator_smoke_test.py` waits for `/healthz` and `/readyz`, verifies public web, embed, compact, geolocation, batch, and OpenAPI endpoints, checks missing/wrong/Bearer authentication and the v2.5.0-hardened-rc API index, and creates a PNG text QR code.
- `qr_code_generator_extended_test.py` exercises authentication, public probes, hosted and embeddable web interfaces, API index and headers, all ten QR types and batch ZIP generation, image options, custom/fallback logos, both multipart logo fields, validation, rate/security headers, PNG integrity, geolocation map support, and batch validation.
- `evaluate_qr_code_generator_smoke_test.py` validates the smoke-test report.
- `evaluate_qr_code_generator_extended_test.py` requires every explicit extended check to pass and preserves skipped checks.

The tests retrieve `f/Image_Testing/qr_code_api_key` from Windmill. The value must contain at least 32 characters. The container must define `API_KEY` (or be passed the API key in `ct_environment`) and listen on port `8080`, or set `LISTEN_ADDRESS` to a host-port value such as `:8081`.

Reuse the repository's generic Docker container creation and removal scripts. The test scripts use Docker exec and do not require a published API port.
