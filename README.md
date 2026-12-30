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
default `tokenVersion`). Tenant authentication requires matching `state` and canonical lowercase
`stateIsoCode` claims (`bihar`/`br` or `uttar pradesh`/`up`) and matching trusted values on the
active `Igwa.users` record. OCR does not accept a client supplied tenant.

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

OCR uses the shared `Igwa.conversations` and `Igwa.messages` collections. New OCR documents,
conversations and messages carry the authenticated `tenantId` alongside `user_id`. OCR lookups
require both fields. Configure the same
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

The authenticated OCR upload route starts a managed background task with the
validated PDF bytes already in memory. The task sends the raw bytes directly to
Vercel Blob over HTTPS. OCR and conversation history commit together as before,
and the API returns the existing response as soon as required persistence
finishes. Blob uploads and their retries run independently. The PDF storage path
runs inside the normal OCR API process. Existing OCR multipart temporary-file
handling still applies.

Set the existing `BLOB_READ_WRITE_TOKEN` in the API environment to enable
storage with the existing **public** store. The upload requests public
access and stores the permanent HTTPS URL returned by Vercel. A blank credential
disables original storage. `OCR_ORIGINAL_BLOB_CONNECT_TIMEOUT` defaults to 5 seconds and
`OCR_ORIGINAL_BLOB_UPLOAD_TIMEOUT` defaults to 120 seconds per attempt. Existing
`MONGODB_URI` configuration covers `Igwa.ocr_documents`.

Each API process admits at most four tasks and reserves at most 64 MiB of PDF
payloads for original storage. A request that exceeds either limit records
`failed` with `UploadCapacity` and continues through OCR. Transport errors,
timeouts, HTTP 408, 429 and 5xx can retry twice in memory. Retries use the same
object key, `ocr-documents/<user-id>/<document-id>/original.pdf`. Separate OCR
submissions have separate document IDs. During orderly shutdown the app cancels
unfinished transfers and makes a bounded attempt to record failure.

The initial `original_file` state is written with the OCR record when it fits.
Background updates are atomic, scoped to the owner and document, and wait for the
OCR transaction to commit. The storage status moves from `pending` through
`uploading` while a transfer remains active after commit, then to `completed` or
`failed`. A transfer that finishes before commit can publish its terminal result
directly. The storage task releases its PDF reference when the transfer ends.

Example `original_file` on a completed OCR record:

```json
{
  "filename": "fir.pdf",
  "storage_provider": "vercel_blob",
  "storage_store_id": "abc123",
  "storage_key": "ocr-documents/507f1f77bcf86cd799439011/5da205a9-e206-4cc2-a7bf-df1892a8375f/original.pdf",
  "storage_url": "https://abc123.public.blob.vercel-storage.com/ocr-documents/507f1f77bcf86cd799439011/5da205a9-e206-4cc2-a7bf-df1892a8375f/original.pdf",
  "content_type": "application/pdf",
  "file_size": 64823,
  "upload_status": "completed",
  "retry_count": 0,
  "last_attempt_at": {"$date": "2026-12-08T09:30:00Z"},
  "uploaded_at": {"$date": "2026-12-08T09:30:01Z"},
  "last_error": null
}
```

Anyone with a Blob URL can download its PDF directly. OCR authentication still
protects the OCR API and its MongoDB records.

An unexpected exit can lose in-flight uploads or leave a stale storage status.
A completed Blob upload may be left without a MongoDB reference if the OCR
transaction fails, the process exits at that point, or metadata updates exhaust
their MongoDB retries. A record near MongoDB's BSON size limit may also lack
storage metadata.
