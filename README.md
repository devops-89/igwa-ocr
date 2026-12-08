# IGWA OCR API

The OCR service of the IGWA police software backend. Upload one PDF, or one or more images, and get the extracted
text and metadata. OCR results are stored in MongoDB. Uploaded files are never written to disk.

## Flow

```text
POST /python/ocr/upload
  -> validate the files (type, size, corruption)
  -> OCR the whole document: Gemini (returns text + metadata; fallback model if needed), Groq if Gemini fails
  -> store the result in MongoDB and respond with a document_id / job_id
  -> background text-only metadata request, only if the OCR response carried no usable metadata

GET /python/ocr/{document_id}      -> stored OCR result
GET /python/ocr/{job_id}/metadata  -> metadata status / result
```

## Folder structure

```text
IGWA/
├── services/ocr/
│   ├── routes.py              upload endpoint
│   ├── service.py             OCR and metadata flow
│   ├── gemini_client.py       Gemini prompts, response validation, page recovery
│   ├── gemini_key_manager.py  multi-key failover
│   ├── groq_client.py         Groq fallback
│   ├── application.py         cuts the attached application out of the OCR pages
│   ├── schemas.py             request/response models
│   └── utils.py               upload validation
├── config/settings.py
├── tests/                     mocked tests (no network, no real keys)
├── main.py
├── requirements.txt
└── .env / .env.example
```

## Setup (Windows PowerShell)

Requires Python 3.10+ and a Gemini API key from https://aistudio.google.com/apikey.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env   # then set your keys
python -m uvicorn main:app --reload --port 8000
```

Swagger UI: http://localhost:8000/docs

Install test dependencies with `python -m pip install -r requirements-test.txt` and run `python -m pytest`.

## Endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/python/ocr/upload` | Upload one PDF or one or more PNG/JPG/JPEG/WEBP images, get text and metadata |
| GET | `/python/ocr/{document_id}` | Fetch the stored OCR result |
| GET | `/python/ocr/{job_id}/metadata` | Poll background metadata status/result (`job_id` == `document_id`) |
| GET | `/health` (also `/python/ocr/health`) | Liveness check and Gemini key counts |

Errors: 400 (invalid upload, see below), 413 (too large), 404 (unknown document), 502 (OCR failed on every provider).

```bash
curl -X POST "http://localhost:8000/python/ocr/upload" -F "file=@sample.pdf"
curl -X POST "http://localhost:8000/python/ocr/upload" -F "file=@page1.jpg" -F "file=@page2.jpg"
```

```json
{
  "success": true,
  "message": "OCR and metadata extraction completed successfully",
  "document_id": "3a6a76b5-0c20-4a57-975a-39d13bfbf53e",
  "job_id": "3a6a76b5-0c20-4a57-975a-39d13bfbf53e",
  "status": "completed",
  "filename": "sample.pdf",
  "ocr_model": "gemini-3.1-flash-lite",
  "ocr_provider": "gemini",
  "ocr_data": { "pages": [{ "page_number": 1, "text": "..." }], "full_text": "..." },
  "metadata": { "document_type": "FIR", "fir_number": "..." },
  "metadata_model": "gemini-3.1-flash-lite",
  "metadata_status": "completed",
  "metadata_error": null,
  "isFir": true
}
```

## Upload rules

- One upload is one document: **a single PDF, or one or more images**. Two PDFs, or a PDF with images, are rejected.
- Multiple images (repeat the `file` field) are the pages of one document, in upload order: one `document_id`, one
  `full_text`, one metadata object. `filename` lists the names separated by commas.
- `MAX_FILE_SIZE_MB` (default 20) limits all files of an upload together.
- Every file is checked before any provider is called; one invalid file rejects the whole upload with 400 and a
  `detail` message, for example `'scan.pdf' is corrupted or unreadable. Please upload a valid document.`
- Rejected: unsupported or empty files, content that does not match the extension, PDFs that cannot be opened, have
  no pages, lost content or need a password, and images that cannot be fully decoded. Damage that still decodes
  (for example altered pixels inside a JPEG) cannot be detected.

## OCR

- The whole PDF (or all images) is sent in one request. Prompts forbid translation and transliteration: Hindi stays in
  Devanagari, English stays English, digits are copied exactly. `full_text` is joined from the pages in Python.
- Every page must be returned exactly once. If Gemini skips pages, only those pages are re-OCRed. If the output
  is truncated or unparsable, a multi-page PDF or image set is OCRed page by page.
- If Gemini cannot serve the request, Groq OCRs the document page by page. Whether `GROQ_MODEL` accepts image
  input is not verified by this code: check Groq's model documentation.
- Review critical identifiers: text quality is whatever the provider returns.

## Metadata

Gemini normally returns the metadata with the OCR text, so the upload response has `metadata_status: "completed"`.
Otherwise (Groq did the OCR, or the metadata was missing or invalid) the status is `pending`: poll
`GET /python/ocr/{job_id}/metadata` every 2-3 s until it is `completed` or `failed`. `skipped` means no text was
found. Statuses: `pending`, `processing`, `completed`, `failed`, `skipped`.

- `metadata.application_summary` is a 3-5 sentence summary of the whole uploaded document (any type), in the
  document's main language, or `null`. It is written by the model, so review it before relying on it.
- `isFir` is `true` only when the document is confidently an official registered FIR.
- `metadata.application` is `{found, start_page, end_page, text}`. The model only reports where the attached
  application is; the text is cut from the OCR pages. `found=false` means there is none; `application=null` or
  `found=true, text=null` means it could not be determined.
- `fir_date` and `incident_date` are `YYYY-MM-DD` or `null`; unsupported `case_type` / `case_status` values become
  `null`. `fir_document` is the upload's `document_id` when `isFir` is true.

## Gemini keys

Configure `GEMINI_API_KEYS=k1,k2,...` or `GEMINI_API_KEY_1..10` or a single `GEMINI_API_KEY` (in that order of
precedence). Keys are read from `.env` only and never logged (logs use `Key-N`).

| Failure | Action |
| --- | --- |
| 401 / invalid key | key disabled until restart; next key |
| 402 billing, 403 permission | key cooldown; next key |
| 429 | cooldown (`Retry-After`, daily quota 1h); next key |
| 5xx, network, timeout | next key, up to `GEMINI_SHARED_FAILOVER_MAX_KEYS` keys; then the fallback model (network: Groq) |
| 400, 413 | no rotation (same request fails everywhere); Groq |
| empty / truncated / invalid output | next key, up to `GEMINI_MAX_INVALID_RESPONSE_ATTEMPTS` |

Key health is kept in memory per process.

## Gemini fallback model

If `GEMINI_MODEL` returns a server error (for example 503 "high demand"), times out or does not exist, the same
request is sent to `GEMINI_FALLBACK_MODEL` (default `gemini-3.1-flash-lite`). Only if both fail
does Groq take over. `ocr_model` / `metadata_model` show which model answered.

- Both models use the same keys. A circuit breaker or a key benched after a server error applies to one model only;
  billing, quota and rate-limit cooldowns apply to the key for both models.
- Invalid keys, billing, quota, rate limits, bad requests and network errors do not switch models.
- Both models share the Gemini time budget: if the primary model uses it all up on slow timeouts, Groq is next.

## Timeouts

| Setting | Default | Covers |
| --- | --- | --- |
| `GEMINI_REQUEST_TIMEOUT_SECONDS` | 150 | one Gemini attempt |
| `GEMINI_OVERALL_BUDGET_SECONDS` | 310 | Gemini failover chain |
| `OCR_OVERALL_DEADLINE_SECONDS` | 400 | OCR, Gemini + Groq |
| `METADATA_TIMEOUT_SECONDS` | 90 | each background metadata attempt (only when needed) |

A large or scanned PDF can take minutes, so set the client/proxy timeout accordingly.

## OCR storage

Set `MONGODB_URI` in `.env` to the existing MongoDB connection string. OCR stores records in
`Igwa.ocr_documents` and creates the collection and indexes on the first successful write.
The account needs read, insert, update, and index creation permissions for this collection.

Both GET endpoints can retrieve stored results after a restart. FastAPI background metadata tasks still
run in the server process. An interrupted task can leave its persisted metadata status pending or processing.

## OCR authentication

Copy the Node.js access-token verification settings from Case Diary or Chatbot into the OCR `.env`.
Set `DIARY_JWT_ACCESS_SECRET` (or `JWT_SECRET`). OCR uses HS256 and requires an integer `exp` and
a MongoDB ObjectId string in `sub`. Set `DIARY_JWT_TYPE_CLAIM` and `DIARY_JWT_ACCESS_TYPE` to the
actual access-token discriminator, or set `DIARY_JWT_ACCESS_KEY_ONLY=true` if the signing key is
dedicated to access tokens and refresh tokens use a different key. Copy `DIARY_JWT_ISSUER`,
`DIARY_JWT_AUDIENCE` and `DIARY_JWT_REQUIRED_CLAIMS` if configured. The MongoDB account also
needs read access to `Igwa.users`. OCR checks that the account is active and undeleted and that
its token version matches when the configured claim is present (`JWT_TOKEN_VERSION_CLAIM`,
default `tokenVersion`).

An `Authorization: Bearer <accessToken>` header takes priority. If the header is absent, OCR
checks the `accessToken` cookie. Cookie-authenticated uploads require both the `csrf-token`
cookie and its decoded value in `X-CSRF-TOKEN`. Bearer uploads require that pair only when
they carry the CSRF cookie. If a cookie-authenticated upload supplies an `Origin`, it must
match a configured origin in `DIARY_ALLOWED_ORIGINS` (fallback `CORS_ALLOWED_ORIGINS`).
Set this list for browser clients and send credentials on cross-origin requests. If the
deployment uses the Chatbot signed `v1.` CSRF format, copy `CSRF_MODE=signed_token` and
`CSRF_SECRET` to enable signature, expiry and user binding checks for those tokens.
Read requests require authentication without a CSRF pair.

In Postman, use **Authorization → Bearer Token** with the account backend's access token and
clear any CSRF cookie for Bearer-only testing. For cookie authentication, use **No Auth**,
add `accessToken` and `csrf-token` to the cookie jar for the API host, and set the matching
`X-CSRF-TOKEN` header on the upload. Use a **Body → form-data** file field named `file`.
Poll the two GET routes with the IDs from the response and the same account. Swagger's
**Authorize** button accepts Bearer tokens, and its cookie flow uses browser cookies already
set for the API host.

Only the owner can retrieve an OCR result or its metadata. Requests for a different owner's
record, an unowned record, or a missing record all return `404`.

## OCR conversation history

OCR uses the shared `Igwa.conversations` and `Igwa.messages` collections. Configure the same
MongoDB deployment as Chatbot and Case Diary with `MONGODB_DB_NAME=Igwa` and
`CHAT_HISTORY_ENABLED=true`. Upload persistence requires a MongoDB replica set or sharded
deployment that supports transactions. The database account needs reads on `users`, `cases`,
and `evidences`, and reads and writes on the shared history and OCR collections.

In Postman use `POST /python/ocr/upload` with the authenticated **Body → form-data** request:

| Field | Type | New conversation | Continue conversation |
| --- | --- | --- | --- |
| `file` | File | `sample.pdf` | `sample.pdf` |
| `conversation_id` | Text | Omit this row | `692eb1a4f02c71a79e91b001` |

Repeat the `file` field for multiple images. Successful uploads return the string
`conversation_id` alongside the existing IDs and result. Both OCR GET routes return the
stored association, including `null` for owned legacy results without one, and do no writes.
Invalid, deleted, and unowned conversations return `404`. Conflicting associations and
inconsistent stored identifiers return `409`. An already-owned conversation ID is available
in the `X-Conversation-ID` header after recoverable OCR or persistence failures.

The first successful upload commits the new conversation, OCR record, and two history messages
in one transaction. History messages carry `references.ocr_document_id`, with `job_id` on the
assistant message. The conversation's `document_id` remains a Case Diary evidence reference.
Case-only conversations can accept uploads when the user still has case access. Evidence-bound
conversations cannot accept a replacement file through OCR.

The metadata task updates the OCR result and the existing history message in the background,
including recording a failed metadata status. A verified FIR number can title a new or default
conversation while preserving manual titles. OCR has no client retry key. Resubmitting a file
may create another OCR result, and omitting `conversation_id` can start an independent conversation.

## Original OCR PDF storage

The authenticated upload route validates the multipart files, resolves the owned
conversation, and runs Gemini OCR with the existing Groq fallback. OCR and the
history messages commit together in MongoDB. Metadata returned by the OCR model
is stored in that transaction. The existing FastAPI background metadata path
handles text-only fallback. The upload already reads the validated PDF into bytes
and FastAPI closes its request-owned temporary upload afterward. Previously only
OCR output and the filename were persisted, leaving history without PDF bytes or
a storage key.

With a spool configured, the OCR handler offers the existing PDF bytes to a
single staging thread before calling the OCR provider. The request never waits for
the staging thread, worker, Vercel, or the storage metadata update. The spool uses
SQLite transactions on a persistent local volume, capped at eight in-flight
staging submissions per API process, 4,096 durable jobs, and a configurable PDF
byte budget. SQLite reuses freed pages. Allow additional disk space for database
pages and the rollback journal, and enforce a volume quota if a hard physical
limit is required. Staging creates one durable copy of the validated bytes.

A separate supervised worker handles one upload at a time and holds an
OS-backed SQLite lock for its spool. Uploads can finish before OCR commits. The
worker keeps the terminal result locally, then publishes it to the owned OCR
document when the transaction becomes visible. Updates match both document and
user IDs and atomically set only the nested storage field in
`Igwa.ocr_documents`. Storage progresses through `pending`, `uploading`,
`completed` or `failed`, independently of OCR status. Legacy records, images, and unregistered uploads may
lack this field. The field can also be absent while a job is queued or a MongoDB
write is unavailable. Existing API responses continue to omit it.

The worker makes at most five attempts with exponential delays of 5, 10, 20 and
40 seconds after failures. The deterministic key uses the authenticated user ID
and the server-generated document ID. Retrying writes the same immutable bytes
to the same private object, including after an interrupted worker. The SQLite
payload is cleared on upload success or terminal failure. For an upload without
an OCR record, the worker allows 24 hours for OCR to commit, then attempts to
delete the orphan. Unreconciled jobs expire at 48 hours and emit an expiration
log for operator follow-up. Keep the OCR deadline below the orphan grace period.

### Deployment

Create a dedicated **private** Vercel Blob store and supply its read-write token
only to the OCR upload worker. Vercel supports scoped, expiring direct access to
private blobs. The repository's legacy Case Diary entrypoint references a
package absent from this checkout, so its store configuration could not be
verified. Use the same Vercel service with dedicated private OCR credentials.
See [Vercel private storage](https://vercel.com/docs/vercel-blob/private-storage)
and [Vercel signed URLs](https://vercel.com/changelog/signed-urls-are-now-available-for-vercel-blob).

| Variable | Where | Default |
| --- | --- | --- |
| `OCR_ORIGINAL_SPOOL_DIR` | API and worker | Blank, which disables staging. Use the same persistent absolute path. |
| `OCR_ORIGINAL_SPOOL_MAX_MB` | API | 512 MiB of queued PDF payloads |
| `OCR_ORIGINAL_BLOB_TOKEN` | Worker | Blank. Provide a dedicated private store read-write token. |
| `OCR_ORIGINAL_BLOB_CONNECT_TIMEOUT` | Worker | 5 seconds |
| `OCR_ORIGINAL_BLOB_UPLOAD_TIMEOUT` | Worker | 120 seconds total per request |
| `MONGODB_URI` | API and worker | Existing MongoDB configuration. Worker needs update permission on `Igwa.ocr_documents`. |

Use a local persistent volume with SQLite locking, service-account-only
permissions, and encryption at rest. For multiple API hosts, give each host its
own persistent spool and supervised worker. Keep the same Vercel store across
restarts and token rotations. Restrict access to logs and spool files. Healthy
storage logs contain document IDs, statuses, safe error types, and durations.

Example systemd unit for a host already running the OCR API under the `igwa`
account. Set the API's spool path to `/var/lib/igwa-ocr/originals` as well.
Provision the volume before enabling the feature.

```ini
[Unit]
Description=IGWA OCR original PDF worker
After=network-online.target

[Service]
User=igwa
Group=igwa
WorkingDirectory=/opt/igwa-ocr
StateDirectory=igwa-ocr
StateDirectoryMode=0700
UMask=0077
Environment=OCR_ORIGINAL_SPOOL_DIR=/var/lib/igwa-ocr/originals
EnvironmentFile=/etc/igwa/ocr-original-worker.env
ExecStart=/opt/igwa-ocr/.venv/bin/python -m services.ocr.original_worker
Restart=on-failure
RestartSec=5
Nice=10
CPUWeight=25

[Install]
WantedBy=multi-user.target
```

The worker requires Python 3.11 or later and uses the existing Python
dependencies. Container deployments can run the same command under their
supervisor with the persistent local volume mounted in both services. No unit
was installed and no production credentials or services were used.

### Example stored OCR record

The following Mongo shell example omits unrelated OCR and metadata fields.

```javascript
{
  document_id: "941df121-ebcc-4aff-ad1d-96c0e330b038",
  user_id: "507f1f77bcf86cd799439011",
  status: "completed",
  original_file: {
    filename: "FIR.pdf",
    storage_provider: "vercel_blob",
    storage_store_id: "exampleStore",
    storage_key: "ocr-documents/507f1f77bcf86cd799439011/941df121-ebcc-4aff-ad1d-96c0e330b038/original.pdf",
    content_type: "application/pdf",
    file_size: 245678,
    upload_status: "completed",
    retry_count: 0,
    uploaded_at: ISODate("2026-12-08T08:10:01Z"),
    last_attempt_at: ISODate("2026-12-08T08:10:00Z"),
    last_error: null
  }
}
```

For the future Chatbot integration, resolve the message's `ocr_document_id`
under the authenticated owner's conversation, retrieve the owned OCR record,
and require that `original_file.upload_status` is `completed`. Use the stored
store ID and key to sign a short-lived, object-scoped GET against the private
store. Treat missing and unsuccessful storage states as unavailable.

### Operational limits

OCR can succeed while original storage is unavailable. If the process dies
before the asynchronous SQLite commit, the in-memory handoff can be lost. A
full queue, spool write failure, expired reconciliation, or lost spool volume
can also leave the original unavailable. The worker logs these conditions.
Previously uploaded originals cannot be reconstructed from the OCR record.

### Local verification

The suite passed 424 tests with `tests/test_diary.py` excluded because this
checkout lacks `igwa_diary`. The storage tests used local SQLite,
simulated Vercel responses and a MongoDB test double. They exercised both
completion orders, a 60-second upload, a killed and restarted worker,
duplicate-worker locking, retries, cleanup, MongoDB write failure and
recovery, concurrent metadata updates, ownership, history, and staging failure.

The opt-in `tests/benchmark_ocr_original_storage.py` compared pre-change HEAD
and enabled storage on byte-identical synthetic PDFs. Each scenario used 24
measured requests and a fixed 40 ms OCR provider stub. Latency ends when the
ASGI response body is sent. CPU is percent of one core and RSS is peak sampled
process memory. Both include the worker thread used by the benchmark harness.
Slow storage holds the worker during the measured requests. The restart and
60-second tests are separate from the benchmark.

| Scenario | Mean ms before → after | P50 ms before → after | P95 ms before → after | CPU % before → after | RSS MiB before → after |
| --- | ---: | ---: | ---: | ---: | ---: |
| Small, 17 KiB | 59.51 → 59.43 | 59.32 → 58.65 | 65.47 → 70.50 | 24.8 → 63.8 | 125.3 → 126.5 |
| Medium, 2 MiB | 75.49 → 79.13 | 74.57 → 78.06 | 91.84 → 97.91 | 37.7 → 110.1 | 127.7 → 151.0 |
| Large, 12 MiB | 180.93 → 143.68 | 175.33 → 137.45 | 244.08 → 189.24 | 50.8 → 128.7 | 137.8 → 272.8 |
| Four concurrent | 118.18 → 139.44 | 119.46 → 133.90 | 141.47 → 176.14 | 84.3 → 147.3 | 128.2 → 152.0 |
| Four concurrent, slow storage | 131.82 → 130.31 | 137.57 → 129.18 | 148.68 → 158.80 | 74.5 → 148.6 | 128.5 → 149.9 |
| Four concurrent, storage failure | 143.46 → 120.62 | 141.55 → 114.91 | 189.60 → 147.47 | 72.6 → 149.2 | 128.5 → 153.8 |

OCR succeeded for 100% of requests in each scenario before and after. There
is no request dependency on upload completion. The local measurements still
show concurrent latency and resource overhead with the staging and simulated
upload worker active. Staging writes from a view of the existing bytes to
avoid SQLite binding a second full-size buffer. Queued PDF bytes remain in
memory until they reach the staging thread. Zero regression remains unverified
with a separately supervised worker, the production volume, and live providers.
