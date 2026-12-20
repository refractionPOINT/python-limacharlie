[Documentation](../README.md) > SDK Overview

# SDK Overview

The v2 SDK is organized into domain-specific classes under `limacharlie.sdk`. All classes take an `Organization` instance which handles authentication and API routing.

## Architecture

```
Client(oid=..., api_key=...)  →  Organization(client)  →  domain classes
```

- **`Client`** — HTTP layer with JWT auth, retry, and rate limiting. Uses `urllib` (not `requests`).
- **`Organization`** — Main entry point for all org-scoped operations. Passed to domain classes.
- **Domain classes** — One per domain (sensors, rules, hive, search, etc.).

## Basic Setup

```python
from limacharlie.client import Client
from limacharlie.sdk.organization import Organization

# Uses default credentials (~/.limacharlie or env vars)
# Works with both API key and OAuth credentials
client = Client()
org = Organization(client)

# Or with explicit API key
client = Client(oid="your-org-id", api_key="your-api-key")
org = Organization(client)

# With a pre-generated JWT
client = Client(oid="your-org-id", jwt="your-jwt-token")
org = Organization(client)
```

## Class Reference

| Class | Import | Description |
|---|---|---|
| `Client` | `limacharlie.client` | HTTP client with JWT auth, retry, rate limiting |
| `Organization` | `limacharlie.sdk.organization` | Org-level operations (sensors, rules, users, etc.) |
| `Sensor` | `limacharlie.sdk.sensor` | Single sensor: tasking, tagging, events, isolation |
| `DRRules` | `limacharlie.sdk.dr_rules` | Detection & Response rules |
| `FPRules` | `limacharlie.sdk.fp_rules` | False positive rules |
| `Hive` / `HiveRecord` | `limacharlie.sdk.hive` | Key-value store with etag transactions |
| `Search` | `limacharlie.sdk.search` | LCQL query execution |
| `Insight` | `limacharlie.sdk.insight` | IOC search and enrichment |
| `Spout` | `limacharlie.sdk.spout` | Live event/detection streaming |
| `Firehose` | `limacharlie.sdk.firehose` | High-volume data streaming |
| `Replay` | `limacharlie.sdk.replay` | Rule testing against historical/sample data |
| `Extensions` | `limacharlie.sdk.extensions` | Extension management and requests |
| `Artifacts` | `limacharlie.sdk.artifacts` | Artifact upload, download, listing |
| `Payloads` | `limacharlie.sdk.payloads` | Executable/script deployment |
| `downloads` | `limacharlie.sdk.downloads` | Sensor installer & adapter binary downloads |
| `Outputs` | `limacharlie.sdk.outputs` | Data routing outputs |
| `Configs` | `limacharlie.sdk.configs` | Infrastructure-as-code sync (via ext-infrastructure) |
| `Users` | `limacharlie.sdk.users` | User management |
| `Investigations` | `limacharlie.sdk.investigations` | Investigation tracking |
| `AI` | `limacharlie.sdk.ai` | AI-assisted rule/query generation |
| `Billing` | `limacharlie.sdk.billing` | Billing and usage details |
| `Pricing` | `limacharlie.sdk.pricing` | Public, user and organization prices; monthly cost estimates |
| `Cases` | `limacharlie.sdk.cases` | SOC case management, investigation tracking, reporting |
| `CloudSec` | `limacharlie.sdk.cloudsec` | Cloud and Code Security: posture, findings, repositories, images, and remediation |
| `Mailsec` | `limacharlie.sdk.mailsec` | Email Security: onboarding, coverage, messages, verdicts, remediation, and reports |
| `Workflows` | `limacharlie.sdk.workflows` | [Workflows](../cli/workflows.md) publication, v3 Hive rendering, activation status, review, runs and evidence |
| `WorkflowProject`, `Toolchain` | `limacharlie.workflow` | [Offline authoring and native suite execution](../cli/workflows.md#build-and-test-offline) |

## Raw API Requests

`Client.raw_request()` makes authenticated HTTP requests to any LimaCharlie API endpoint without raising on non-200 responses. It returns a `(status_code, response_data)` tuple, making it useful for accessing unwrapped endpoints or scripting.

```python
from limacharlie.client import Client

client = Client(oid="your-org-id", api_key="your-api-key")

# GET request
status, data = client.raw_request("GET", f"orgs/{client.oid}")

# POST with form-encoded body
status, data = client.raw_request("POST", f"orgs/{client.oid}/sensors",
                                  params={"hostname": "test"})

# POST with JSON body
import json
status, data = client.raw_request("POST", f"orgs/{client.oid}/rules",
                                  raw_body=json.dumps({"name": "my-rule"}).encode(),
                                  content_type="application/json")

# Target alternate API hosts
status, data = client.raw_request("GET", f"orgs/{client.oid}/status",
                                  alt_root="https://billing.limacharlie.io")

# Skip authentication for public endpoints
status, data = client.raw_request("GET", "public/info", is_no_auth=True)

# Add custom headers
status, data = client.raw_request("GET", f"orgs/{client.oid}",
                                  extra_headers={"X-Custom": "value"})
```

## Compressed Responses

The client asks the API for compressed responses and decodes them before returning, so return values are the same as for an uncompressed response. Large responses, such as search result pages, transfer several times faster.

| Python | Decoder available | `Accept-Encoding` sent |
|---|---|---|
| 3.14+ | standard library `compression.zstd` | `zstd, gzip` |
| 3.10-3.13 with `zstandard` installed (`pip install 'limacharlie[zstd]'`) | `zstandard` package | `zstd, gzip` |
| 3.10-3.13 without it | standard library `gzip` | `gzip` |

A response is decoded according to its `Content-Encoding` header (`zstd`, `gzip`, `x-gzip` or none). A response that cannot be decoded (a truncated or corrupt stream, or an encoding the client did not ask for) raises `limacharlie.errors.ResponseDecodeError`, a subclass of `ApiError`; a partial body is never returned. An error response (4xx/5xx) whose body cannot be decoded still raises the exception for its status code.

To ask for uncompressed responses, pass `compressed_responses=False` or set the `LC_NO_RESPONSE_COMPRESSION` environment variable (which also covers the CLI):

```python
client = Client(oid="your-org-id", api_key="your-api-key", compressed_responses=False)
```

```bash
LC_NO_RESPONSE_COMPRESSION=1 limacharlie search run --query "..." --start ... --end ...
```

A caller that sets its own `Accept-Encoding` in `extra_headers` keeps it. Downloads from signed URLs (artifacts, payloads, exports, installers) are fetched as raw bytes, unchanged.

### Decoded-size limit

A compressed response may decode to at most 1 GiB (1073741824 bytes). The largest API responses, search result pages, decode to a few hundred megabytes at most, so the limit only stops a response with an extreme compression ratio, which would otherwise expand a few kilobytes on the wire into gigabytes of memory. The limit is checked while decoding, so such a response raises `ResponseDecodeError` after at most the limit plus one decode step, never a partial body. Uncompressed responses are not limited.

| Setting | Effect |
|---|---|
| `LC_MAX_DECODED_RESPONSE_BYTES=<bytes>` | Sets the limit, in bytes, for the SDK and the CLI. `0` or a negative number removes it. A value that is not an integer emits a warning and keeps the default. |
| `Client(max_decoded_response_bytes=<bytes>)` | Same, for one client; overrides the environment variable. |

## Detailed Guides

| Guide | Topics |
|---|---|
| [Organization](organization.md) | Org info, stats, config, MITRE |
| [Sensors](sensors.md) | Listing, tasking, tagging, events, isolation |
| [Detection Rules](detection-rules.md) | DRRules, FPRules, Replay |
| [Hive](hive.md) | Key-value store, transactions |
| [Search & Insight](search-insight.md) | LCQL queries, IOC search, enrichment |
| [Streaming](streaming.md) | Spout, Firehose |
| [Configuration Sync](configs.md) | Infrastructure-as-code |
| [Security Products](security-products.md) | Cloud Security, Code Security, Email Security, Deception, Mitigation, Application Control, setup, and pagination |
| [Other Classes](other-classes.md) | Extensions, Artifacts, Payloads, Outputs, AI, Billing, Cases |

## See Also

- [Authentication](../authentication.md) — Credential setup and resolution order
- [CLI Overview](../cli/README.md) — Using the command-line interface
