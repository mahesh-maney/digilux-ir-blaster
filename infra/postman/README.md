# Postman collection

Import both files:

- `postman/digilux-ir-local.postman_collection.json`
- `postman/digilux-ir-local.postman_environment.json`

Then select the **Digilux IR local** environment and press **Run collection**
(or **Send** on individual requests).

## Start the harness first

```bash
cd infra
./.venv/bin/python tools/local_api.py --encrypt --verify --rate-limit
```

The collection works with or without `--encrypt`. When encryption is off, the
decrypt step detects a plain body and does nothing.

## What is automated

| Automation | Detail |
|---|---|
| **Decryption** | Every request's test script decrypts the JWE envelope via WebCrypto (CryptoJS has no AES-GCM) and replaces `pm.response.json()`, so assertions see plaintext. |
| **Idempotency keys** | Each write request mints its own key in a pre-request script. The replay request deliberately reuses the key from *Learn a code*. |
| **Paging token** | *List buttons* stores `next_token`; *Next page* consumes it. |
| **Identity** | `X-Local-Groups` and `X-Local-Controller` come from environment variables. |

## Collection layout

| Folder | Requests | Notes |
|---|---:|---|
| 1. Catalog | 5 | manufacturers, device types, models, buttons, next page |
| 2. Learn | 7 | insert, replay, conflict, key reuse, invalid button, short key, opaque code |
| 3. Download | 4 | controller download, reader rejection, GET single, GET list |
| 4. Errors and limits | 5 | missing field, unsupported type, bad token, limit bounds, wrong content type |

**Run in order** — *Next page* depends on *List buttons*, and *Replay* depends on
*Learn a code*.

## Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `baseUrl` | `http://127.0.0.1:8000` | harness address |
| `groups` | `controller:learn` | Cognito group; set `ir:read` to test denial |
| `controllerId` | `demo-controller` | the seeded, registered controller |
| `encryptionKeyB64` | 32 bytes of `k`, base64url | decrypt key for `demo-controller` |
| `manufacturer` / `deviceType` / `modelNumber` | Samsung / TV / UA43AU7700 | request parameters |

## Expected results

41 assertions pass. Notable ones:

- **Conflict** returns `409` with `severity: RED` and a `conflict_id`.
- **Key reuse** returns `409 IDEMPOTENCY_KEY_CONFLICT`.
- **Download as reader** returns `403`.
- **Wrong content type** returns `415`.
- **Opaque code string** (`"E0E040BF"`) returns `422` — codes must be structured.

## Regenerating

```bash
./.venv/bin/python tools/build_postman.py
```

Edit the generator, not the JSON, so the collection stays in step with the API.

## Limits of this collection

It exercises the API through the local harness. API Gateway routing, the
Cognito authorizer and IAM are not represented — those only surface on a deploy.

Note: with `--encrypt` on, an **unprovisioned controller** returns `503` rather
than `403`, because encryption fails closed before authorization surfaces. The
*Download as reader* test accepts either code for that reason.
