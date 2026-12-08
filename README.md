# IGWA Legal Chatbot (विवेचना प्रणाली)

An AI-powered legal investigation and case diary assistant designed exclusively for Indian law enforcement and Investigating Officers (IO / अन्वेषण अधिकारी / विवेचक), supporting **BNS 2023** (Bharatiya Nyaya Sanhita), **BNSS 2023** (Bharatiya Nagarik Suraksha Sanhita), and **BSB 2023** (Bharatiya Sakshya Adhiniyam). Built with **FastAPI**, **Streamlit**, local **FAISS** vector search, and **Google Gemini API** (with multi-key failover and Groq fallback).

## Key Features & Legal Architecture

- **Statutory Offence Relevance Engine**:
  - Substantive criminal offences, penal charges, and punishments are cited strictly under **BNS 2023** or Special Acts (e.g., Information Technology Act 2000, Arms Act, NDPS Act, Electricity Act).
  - **BNSS 2023** is strictly maintained as procedural law (FIR under Sec 173, NCR under Sec 174, search & seizure with mandatory videography under Sec 105, notice/arrest guidelines under Sec 35, witness examination under Sec 180, Case Diary and charge sheet under Sec 193/168). BNSS sections are never cited as penal offences.
  - Total exclusion of repealed **IPC** and **CrPC** sections (e.g., automatic mapping of cheating to BNS 318(4), forgery to BNS 336(3)/338/340(2), breach of trust to BNS 316, and conspiracy to BNS 61(2)).
- **Clean RAG & First Schedule Filtering**:
  - Semantic topic keyword and explicit section mapping to extract exact First Schedule classifications from `data/bnss_first_schedule_classifications.json`.
  - Immune to OCR header/page-number artifacts from ingested legal acts or tahrir PDFs.
- **Unabbreviated Output & Zero Truncation**:
  - High-capacity generation budget (up to 3,000 tokens for case analyses) ensuring complete responses with all 4 headings, classification tables, and actionable IO SOPs ending cleanly with a Hindi full stop (`।`).
- **Two Operational Chat Modes**:
  - **Mode 1 (First-turn Case Analysis)**: 1. मामले का सारांश एवं महत्वपूर्ण बिंदु, 2. अपराध का वर्गीकरण (तालिका), 3. लागू विधिक धाराएँ एवं दंड (BNS 2023 / विशेष अधिनियम), 4. विवेचना अधिकारी हेतु कार्ययोजना (SOP, सबूत संकलन एवं पर्चा दैनिकी).
  - **Mode 2 (Realtime Follow-up)**: Direct, focused answers to specific IO inquiries, evidentiary doubts, or Case Diary drafting points without repeating redundant headings.
- **Model Hierarchy & Key Failover**:
  - Primary Model: `gemini-3.1-flash-lite` (fast, highly available, zero 503 latency).
  - Fallback Models: `gemini-3.5-flash`, `gemini-3.8-flash`, followed by Groq fallback (`openai/gpt-oss-120b`).
  - Supports multiple comma-separated keys in `GEMINI_API_KEY` or `GEMINI_API_KEYS` with automatic quota and transient failure failover.

## Backend Layout

- `backend/schema.py` — request and response models
- `backend/service.py` — chat, RAG, audit, and session operations
- `backend/routes.py` — API routers, middleware, error handling, and app factory
- `backend/guardrails.py` — chatbot scope and response checks
- `rag.py` — RAG pipeline, Gemini client failover, First Schedule lookup, and system prompt
- `api.py` — compatibility entry point for `uvicorn api:app`

## ⚡ Quick Start

### 1. Setup Environment

```powershell
# Create and activate virtual environment
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# Install dependencies
pip install -r requirements.txt
```

### 2. Configure Environment Variables

Create `.env` from `.env.example`:

```powershell
Copy-Item .env.example .env
```

Add your API keys in `.env`:
```ini
# Supports single key or comma-separated keys for automatic rotation & failover
GEMINI_API_KEY="key1,key2,key3"
GEMINI_API_KEYS="key4,key5"             # Optional additional keys
GROQ_API_KEY="your_groq_api_key"        # Optional fallback
CHAT_API_URL="http://127.0.0.1:8000/python"    # Optional
CHATBOT_API_KEY="your_api_key"           # Optional; protects all API routes except /python/health
```

### 3. Run the Application

Start the **Backend API** (Terminal 1):
```powershell
.\.venv\Scripts\Activate.ps1
python -m uvicorn api:app --host 127.0.0.1 --port 8000
```

Start the **Streamlit UI** (Terminal 2):
```powershell
.\.venv\Scripts\Activate.ps1
streamlit run app.py
```

- **Web UI:** `http://localhost:8501`
- **Swagger Docs:** `http://127.0.0.1:8000/docs`
- **ngrok URL:** 'https://rebirth-equator-esophagus.ngrok-free.dev/docs'

---

## 🔌 API Endpoints

| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/python/health` | Service health & index status |
| `POST` | `/python/chat/` | Send a message with MongoDB conversation history |
| `GET` | `/docs` | Interactive Swagger API documentation |

Chat endpoints require an account access token. The chat route uses MongoDB history by default and accept an existing `session_id` for legacy file sessions. OCR data remains request-supplied chat context. If `CHATBOT_API_KEY` is configured, include `X-API-Key` on protected endpoints. API responses include an `X-Request-ID` and structured errors carry the same ID.

Clients may optionally provide a `summary` string to include a compact prior-conversation recap as context; unknown request fields remain rejected.

The Streamlit dashboard provides normal legal chat, typed case-scenario, and OCR-context modes. OCR context can be pasted as text/metadata or extracted locally from PDF/DOCX; image files are not accepted, and only extracted text and metadata are sent to the API. The dashboard displays the conversation ID returned by the API and can reopen saved MongoDB conversations and legacy file sessions. Query and OCR/document text fields allow up to 100,000 characters each (approximately 10,000 words, depending on language and spacing).

### Normal Chat or Typed Case Scenario

For a normal legal question, send only `query`. To ask about a typed case, put the case scenario and question together in the same field:

```json
{
  "query": "A woman reports that a person has followed her for weeks and threatened her. What should police do next?"
}
```

### Continuing a Persistent Chat

First request (`POST /python/chat/`):

```json
{
  "conversation_id": null,
  "query": "एक महिला ने शिकायत की कि आरोपी कई सप्ताह से उसका पीछा कर रहा था। अब पुलिस को क्या कदम उठाने चाहिए?"
}
```

The response includes a generated `conversation_id`. Send that ID on each follow-up to restore the saved case context and history.

```json
{
  "conversation_id": "<id-from-first-response>",
  "query": "अब कौन से साक्ष्य एकत्र करने चाहिए?"
}
```

---

## 💬 Persistent, User-Specific Chat History (MongoDB)

Signed-in users get ChatGPT-style conversations stored in the existing MongoDB Atlas database (`MONGODB_DB_NAME`, default `Igwa`).
All chatbot data routes require an IGWA access token. File sessions are stored under `sessions/users/<user_id>/`.

### Architecture

```
Client ──Bearer JWT──▶ FastAPI ──▶ auth.py (verify JWT, check users._id exists/ACTIVE/tokenVersion; read-only)
                          │
                          ├─▶ history_routes.py  /python/chat/conversations…  (CRUD, pagination)
                          └─▶ routes.py /python/chat/ ─▶ history_service.chat_turn ─▶ guardrails + existing RAG
                                                         │ history_context.py (token-bounded memory, titles, summary)
                                                         └─ history_repo.py ─▶ db.py (one pooled MongoClient)
```

| Module | Responsibility |
|---|---|
| `backend/db.py` | Single shared, pooled `MongoClient`; timeouts; startup index creation; shutdown cleanup (FastAPI lifespan) |
| `backend/auth.py` | Verifies the access token issued by the account backend; yields the trusted `user_id` |
| `backend/history_repo.py` | All MongoDB queries (every one scoped by `user_id`) |
| `backend/history_service.py` | Conversation CRUD + the chat-turn lifecycle |
| `backend/history_context.py` | Pure helpers: context window/token budget, titles, rolling summary |
| `backend/history_routes.py`, `history_schema.py` | `/python/chat/conversations` routes and Pydantic models |

The API is synchronous (like the existing endpoints), so it uses the thread-safe, pooled synchronous PyMongo client; endpoints run in FastAPI's threadpool and never block the event loop.

### Authentication

The account backend issues the access token. The chatbot accepts a Bearer header or the `accessToken` cookie and uses the verified token's `sub` as the MongoDB user ID. Every request checks that the account is active and that any token version claim matches the account. See [Client configuration](#client-configuration) for CSRF and deployment settings.

### MongoDB schema

`conversations` (ids are `ObjectId`; `user_id` is `str(users._id)`, the same convention as `user_profiles.userId`):

```json
{ "_id": "ObjectId", "conversation_id": "string form of _id",
  "user_id": "str", "title": "str", "title_source": "default|auto|manual",
  "summary": "str|null", "summary_upto_sequence": 0, "case_context": "str|null",
  "case_context_sequence": "int (optional)", "case_id": "str|null", "document_id": "str|null",
  "message_count": 0, "next_sequence": 1, "creation_request_id": "str (optional)",
  "created_at": "UTC datetime", "updated_at": "UTC datetime", "last_message_at": "UTC datetime|null",
  "is_deleted": false, "deleted_at": null }
```

`messages` (one document per message - never embedded in the conversation):

```json
{ "_id": "ObjectId", "conversation_id": "ObjectId", "user_id": "str", "role": "user|assistant",
  "type": "text", "source": "chatbot", "data": {}, "references": {},
  "content": "str", "sequence_number": 1, "request_id": "str",
  "request_fingerprint": "str (optional)", "attempt_id": "ObjectId (optional)",
  "status": "pending|processing|completed|failed|cancelled",
  "metadata": { "model": null, "sources": [], "guardrail": false, "warn": false,
                "input_tokens": null, "output_tokens": null, "response_time_ms": 0 },
  "created_at": "UTC datetime", "updated_at": "UTC datetime" }
```

`message_count` counts completed timeline entries, including user questions. Pending, processing, failed, and cancelled entries remain visible in history. API reads derive the count from messages, and writes reconcile the stored counter. `case_context` holds the case source/OCR text the officer supplied so follow-ups keep it (the same data the file sessions kept). Tokens, API keys and system prompts are never stored.

### Indexes (created idempotently at startup; no other collection is touched)

| Collection | Index | Purpose |
|---|---|---|
| `conversations` | `user_id, is_deleted, last_message_at↓, _id↓` | conversation list + stable cursor |
| `conversations` | unique partial `user_id, creation_request_id` | idempotent "new conversation" retries |
| `messages` | unique `conversation_id, sequence_number` | ordering and no duplicate sequence |
| `messages` | `user_id, conversation_id` | ownership-scoped reads |
| `messages` | `conversation_id, created_at` | time-based reads |
| `messages` | unique `conversation_id, role, request_id` | request idempotency |

### Configuration

See `.env.example`: `MONGODB_URI`, `MONGODB_DB_NAME`, `JWT_SECRET` (+ optional `JWT_ALGORITHM/ISSUER/AUDIENCE/USER_ID_CLAIM/TOKEN_VERSION_CLAIM`), `CHAT_HISTORY_ENABLED`, `CHAT_CONTEXT_MAX_MESSAGES`, `CHAT_CONTEXT_MAX_TOKENS`, `CHAT_DEFAULT_PAGE_SIZE`, `CHAT_MAX_PAGE_SIZE`, `CHAT_PROCESSING_TIMEOUT_SECONDS`. TLS comes from the `mongodb+srv://` URI and is never disabled.
`MONGODB_DB_NAME` ignores a stray `# comment` glued to the value (a `.env` line like `MONGODB_DB_NAME=Igwa# MongoDB Configuration` is read as `Igwa`); put comments on their own line.

### Authenticated conversation endpoints

| Method | Path | Notes |
|---|---|---|
| `GET` | `/python/chat/conversations?limit=&cursor=&q=` | newest first, cursor pagination, title search, deleted hidden |
| `GET` | `/python/chat/conversations/{id}` | owner only |
| `GET` | `/python/chat/conversations/{id}/messages` | Flutter conversation detail and chronological turns |
| `GET` | `/python/chat/conversations/{id}/messge` | alias for the Flutter conversation detail |
| `PATCH` | `/python/chat/conversations/{id}` | `{"title": "..."}` (1-120 chars) |
| `DELETE` | `/python/chat/conversations/{id}` | soft delete |
| `POST` | `/python/chat/` | existing endpoint + optional `conversation_id`, `request_id` |

The Flutter list returns `{success, status_code, data}`, with summaries in the `data` array and top-level `next_cursor` and `has_more` when another page is available. The Flutter detail returns the conversation, its authorized `case_data`, and chronological `turns` in the `data` object. Use `?format=raw` on the list or canonical messages endpoint for the original paginated format. The detail can replay paraphrases when a paraphrase event is stored.

Set `CHAT_DIARY_API_BASE_URL` when the public Case Diary origin differs from the request origin. The service uses it to build authenticated PDF links.

Errors keep the existing shape `{"code", "message", "request_id"}`: `401` (`authentication_required`, `invalid_token`, `token_expired`, `token_revoked`), `404 conversation_not_found` (missing, deleted, malformed id **and** other users' conversations - indistinguishable), `409` (`request_in_progress`, `request_id_reused`), `422`/`400` validation, `502 upstream_failure`, `503` (`history_unavailable`, `history_write_failed`, `auth_not_configured`).

### Chat with history

```http
POST /python/chat/
Authorization: Bearer <jwt>
{ "query": "Explain Section 302 of the IPC.", "conversation_id": null, "request_id": "client-uuid-1" }
```
```json
{ "success": true, "conversation_id": "665f...", "conversation_title": "Section 302 of the IPC",
  "user_message_id": "665f...", "assistant_message_id": "665f...",
  "answer": "...", "sources": [{"idx": 1, "file": "BNS2023.pdf", "snippet": "..."}],
  "warn": false, "guardrail": false, "model": "gemini" }
```
Both chat routes return the same response structure. A null or omitted `conversation_id` starts a new conversation under the authenticated user. A supplied ID must be a valid, owned, non-deleted MongoDB ObjectId, or the API returns `404`. Follow-ups return the same canonical ID. An inconsistent explicit stored ID or conflicting authorized case or evidence links return `409`. Older records with only `_id` remain readable and need no backfill. The public `POST /python/chat/conversations` route has been removed. Use `PATCH` to set a manual title after the first turn.

For existing file sessions, omit `conversation_id` and send the legacy `session_id`. Supplying both fields with a nonempty session ID returns `400`. File and MongoDB history remain separate. Deployments with `CHAT_HISTORY_ENABLED=false` retain file-backed chat when `conversation_id` is omitted. An explicit null or valid conversation ID requires enabled MongoDB history and returns `503` while disabled.

Supply an optional `case_id` or `document_id` at creation or on a later turn to link an authorized resource. `document_id` accepts a Case Diary evidence ObjectId or unique evidence identifier in an authorized case. Links can be added when absent and remain fixed after that. Case Diary owns the records and provides file downloads.

**Lifecycle:** verify token → create/validate conversation (ownership) → store user message + `processing` assistant placeholder (one atomic `$inc` reserves both sequence numbers, so concurrent requests never collide) → load bounded context → guardrails + RAG → mark assistant `completed` → update conversation. No DB transaction is held during the LLM call.

- **Failure:** a model failure leaves the question and an empty failed assistant entry. The error includes the authorized `conversation_id`. Retry the same payload with the same optional `request_id` to reuse the stored question.
- **Idempotency:** same `request_id` + same text after success returns the stored answer (`"replayed": true`) without calling the LLM; a retry while the first is running gets `409 request_in_progress` (a stuck `processing` reply becomes retryable after `CHAT_PROCESSING_TIMEOUT_SECONDS`); same `request_id` with different content is `409 request_id_reused`. The optional key is necessary to distinguish a retry from a deliberately identical new action. Ordered sequence numbers may have gaps after a race or failed write. Use a fresh `request_id` per user action and reuse it only for retries.
- **Persistence failure:** if a write fails, the API returns a `503` and includes the conversation ID once resolved. If the answer committed before a metadata write failed, the same request key replays the saved answer and repairs the metadata without invoking the model.

### Conversation memory

History (MongoDB) and memory (what the model sees) are separate. Per request only *this* conversation's recent, **completed and answered** turns are loaded (newest `CHAT_CONTEXT_MAX_MESSAGES`, trimmed to `CHAT_CONTEXT_MAX_TOKENS` by a cheap estimator), excluding the current message. The existing RAG only uses chat history when a case context exists, so for follow-ups without one the officer's **earlier questions** are passed as the retrieval context ("this section" → Section 302 is retrieved). Earlier assistant answers are never used as retrieval sources or "facts". Questions that fall out of the window are folded into a bounded, deterministic extractive `summary` (no LLM call; original messages are untouched). Stored text is passed as quoted conversation data, never as system instructions. Note the existing RAG prompt itself renders only the last 6 turns × 300 characters of history.

Titles: `New Chat` → generated deterministically from the first message (question stems removed, ≤60 chars, e-mails/URLs/long digit runs such as phone or Aadhaar numbers removed). A manual rename always wins. Personal names in free text cannot be detected automatically.

### Frontend integration

1. Sign in with the account backend, keep its access token and send `Authorization: Bearer ...` on every call (refresh it on `401 token_expired`).
2. Sidebar: `GET /python/chat/conversations` (append `?cursor=<next_cursor>` while `has_more`; `?q=` to search).
3. New Chat clears the active ID locally. Send `conversation_id: null` with the first question. **Store the returned `conversation_id`** and send it with every following message.
4. Open a chat with `GET /python/chat/conversations/{id}/messages` and render `data.turns`. Clients that page through raw messages can use `?format=raw&cursor=<next_cursor>`.
5. Send: generate `request_id = crypto.randomUUID()` per message; reuse it only when retrying after a network/5xx error. Render `answer`/`sources`; show `status: failed` messages with a Retry button.
6. Rename: `PATCH`; delete: `DELETE` (then remove it from the list). Treat `404` as "gone".
7. Streaming: the API is not streamed today, so there are no stream events. If streaming is added later, create the assistant message as `processing` before streaming and finalise it once.

### Postman

1. Set `chatBase` to `http://127.0.0.1:8000/python`. Choose **Authorization ? Bearer Token** and use a Node.js access token.
2. POST to `{{chatBase}}/chat/` with JSON `{"query":"What steps should police take after registering an FIR?","conversation_id":null,"request_id":"first-message"}`. Copy the response's `conversation_id`.
3. POST to the same URL with `{"query":"What evidence should be collected next?","conversation_id":"<copied ID>","request_id":"second-message"}`. The response keeps that ID. Use `GET {{chatBase}}/chat/conversations/<copied ID>/messages` to see both turns.
4. Reuse the same request ID only for retrying the same operation. Use **New Chat** and a fresh key to intentionally start another conversation. For cookie auth, set the API host's cookies and use the matching CSRF header on writes.

### Continue from OCR or Case Diary

Upload the PDF through OCR or start an operation through Case Diary. Save its returned `conversation_id` and send it with `query` to either Chat URL. In Postman, replace the first request body with `{"conversation_id":"<OCR or Diary response ID>","query":"Summarize this FIR."}` and use the same user's access token.

The chatbot resolves completed OCR timeline entries using the current conversation and authenticated user. It then reads the corresponding `ocr_documents` record by both UUID references, owner and conversation. No PDF, OCR text or extracted metadata needs to be resent. The conversation-level `document_id` still refers to Case Diary evidence.

OCR text is available while metadata is pending, processing, failed, or skipped. When extraction completes, subsequent questions read the latest metadata. For document-specific questions, mention the filename or OCR UUID. Each selected file is labelled separately, and comparison questions can use up to three recent documents. Older or longer documents may be omitted or truncated to fit the context budget. OCR text goes to the selected model provider as untrusted reference data. It stays out of the shared legal index and persisted conversation case context.

### Internal timeline integration

Trusted backend code can resolve an authenticated user's conversation with `resolve_conversation`, add authorized case or document links with `associate_references`, and append a display entry through `record_event`. The event writer shares the chat sequence, owner filter, and persistence. Provide a stable event operation ID for retries, and a separate ID for each distinct event with the same role. When recording an error or completion after a pending event, append it with a new operation ID.

Messages support `text`, `file_upload`, `ocr_result`, `case_created`, `diary_request`, `diary_generated`, `progress_request`, `progress_added`, `evidence_upload`, `evidence_added`, `diary_locked`, and `error`. Sources are `chatbot`, `ocr`, `case_diary`, and `system`. Events support `pending`, `completed`, and `failed`; chatbot turns retain `processing` and `cancelled`. Existing messages default to `text` and `chatbot` with empty `data` and `references` when read.

OCR and Case Diary record their events directly in the shared database and retain ownership of their business records. The public messages API reads the combined timeline. Future integrations can reuse the same internal contract.

### Testing

```bash
python -m pytest tests -q          # in-memory MongoDB mock (default; never touches a real database)
IGWA_TEST_MONGODB_URI="<uri>" python -m pytest tests/test_chat_history.py   # optional: real server, throwaway igwa_test_<random> database, dropped afterwards
```

The cross-module integration test uses the local OCR and Case Diary persistence adapters with mocked transactions and a shared isolated database. It exercises the Chatbot HTTP routes. Run it with `python -m pytest tests/test_cross_module_integration.py -q` from this checkout.

Manual check: start the API, open `/docs`, and use **Authorize** with an access token from the account backend.

### Data retention and migration

- Conversations use soft deletion. Deleted conversations and their messages remain in MongoDB, outside API access.
- Root-level `sessions/*.json` and MongoDB records without an owner remain inaccessible. Backfill ownership only from verified provenance. Move verified file sessions under `sessions/users/<user_id>/` and set their `user_id` explicitly.
- Existing records with a `document_id` and missing case association require a verified Case Diary case/evidence mapping before access can be restored. Keep records with unresolved ownership or references quarantined.
- The API builds its shared FAISS index in `storage/shared-legal/` from the bundled legal corpus. Keep that corpus and its cache under operator control and keep private uploads out of both locations.

## Client configuration

Use the same HS256 access-signing secret and claims configuration as Case Diary. Set `DIARY_JWT_ACCESS_SECRET` (or `JWT_SECRET`), `MONGODB_URI`, and the shared `MONGODB_DB_NAME` (default `Igwa`). The API requires a valid ObjectId in `sub` and an integer `exp`. Configure `DIARY_JWT_TYPE_CLAIM` and `DIARY_JWT_ACCESS_TYPE`, or set `DIARY_JWT_ACCESS_KEY_ONLY=true` when the key is dedicated to access tokens. Copy `DIARY_JWT_ISSUER`, `DIARY_JWT_AUDIENCE`, and `DIARY_JWT_REQUIRED_CLAIMS` if used. MongoDB access needs reads on `users`, `cases`, `case_diaries`, `evidences`, and `ocr_documents`, and reads/writes plus index creation on `conversations` and `messages`.

Set `DIARY_ALLOWED_ORIGINS` to the exact browser frontend origins. If `CHATBOT_API_KEY` is configured, send `X-API-Key` on business requests in addition to the account credential. Serve the deployed API over HTTPS.

- **Flutter and Bearer clients.** Send `Authorization: Bearer <access token>`. A supplied Authorization header is authoritative. Missing, malformed, invalid, or expired credentials and duplicate authentication credentials return `401`.
- **Browser cookie clients.** Send credentials using the existing `accessToken` cookie. For writes, send the `csrf-token` cookie and copy its decoded value into `X-CSRF-TOKEN`. Cookie-authenticated writes with an `Origin` header require an exact trusted match. The CSRF pair is also required for a Bearer write carrying the CSRF cookie. CSRF failures return `403`.
- **Resource access.** Missing and inaccessible resources return `404`. The verified user ID scopes sessions and history. Case access follows Case Diary's rule for owners and explicitly assigned legacy cases.
- **Token issuance.** The account backend manages the access and CSRF cookies, including their scope and flags. The optional legacy `GET /python/chat/csrf-token` issuer requires `CSRF_MODE=signed_token` and `CSRF_SECRET`. Its issued tokens still require the cookie/header pair.

### Local restart and smoke test

Install dependencies with `python -m pip install -r requirements.txt`, populate your existing `.env` using `.env.example`, then restart with:

```powershell
python -m uvicorn api:app --host 127.0.0.1 --port 8000
python -m pytest tests -q
```

```powershell
curl.exe -H "Authorization: Bearer $env:IGWA_ACCESS_TOKEN" http://127.0.0.1:8000/python/chat/conversations
curl.exe -b "accessToken=$env:IGWA_ACCESS_TOKEN; csrf-token=$env:IGWA_CSRF_TOKEN" -H "X-CSRF-TOKEN: $env:IGWA_CSRF_TOKEN" -H "Origin: $env:IGWA_FRONTEND_ORIGIN" -H "Content-Type: application/json" --data-binary '@chat-request.json' http://127.0.0.1:8000/python/chat/
```

Use local environment variables for the real access token, CSRF cookie value and one configured frontend origin. Save one of the Postman request bodies to `chat-request.json` for the cookie example. The examples assume the cookie value is unescaped. In Postman, use Authorization ? Bearer Token, or use the cookie jar for the API host with `accessToken` and `csrf-token` plus the matching CSRF header on writes. Swagger's Authorize button supports Bearer tokens. Browser cookie testing in Swagger uses cookies already set for the API host. For the standalone Streamlit app, provide your account access token in the sidebar.

## Gemini Live voice chat

Voice uses the existing FastAPI process and the shared MongoDB history. It uses
native Gemini Live audio with the standalone project's `gemini-4-live` and
`Kore` defaults. The voice endpoint uses its own Live connection per authenticated
session. It uses the existing text and history APIs when switching back to text.

From the chatbot directory, install into the existing virtual environment and
start the API:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m uvicorn api:app --host 127.0.0.1 --port 8020 --reload
```

Set `ENABLE_VOICE_CHAT=true` and keep `CHAT_HISTORY_ENABLED=true` in your
local environment. Use the same MongoDB, JWT, and account cookie settings as
text chat. Voice uses the first configured key from `GEMINI_API_KEY` and
`GEMINI_API_KEYS`. It defaults to 16 kHz capture, 24 kHz playback, 20 ms
frames, five sessions per process, a five-minute idle timeout, and a 15-minute
session lifetime. See `.env.example` for the voice settings. Transcriptions,
function calling, and Gemini session resumption are independently configurable.
The Live SDK is pinned to the version used by the standalone voice project.
That SDK requires Pydantic 2.12.5 or newer within the 2.x series.

| Method | Path | Access |
| --- | --- | --- |
| GET | `/python/chat/voice/health` | Public feature status |
| GET | `/python/chat/voice/config/status` | Existing IGWA account |
| GET | `/python/chat/voice/demo` | Existing IGWA account, or explicit development demo mode |
| WS | `/python/chat/voice/live` | Existing IGWA account plus the browser handshake checks below |

### Browser testing

1. Add the demo page's exact origin to the existing effective origin allowlist
   (`DIARY_ALLOWED_ORIGINS`, `CORS_ALLOWED_ORIGINS`, or
   `CHATBOT_CORS_ORIGINS`, in that order). For local testing use
   `http://127.0.0.1:8020`. Use HTTPS/WSS in production.
2. Sign in through the existing IGWA account flow. Serve or reverse-proxy the
   demo on an origin and path that receive the account's access and CSRF cookies.
   The demo reads the configured, JavaScript-accessible CSRF cookie and uses the
   existing HttpOnly access cookie through the browser. Ensure the access and
   CSRF cookies are also scoped to the WebSocket path.
3. In Chrome or Edge visit `http://127.0.0.1:8020/python/chat/voice/demo`. Leave
   the conversation ID blank to start fresh or paste an owned conversation ID.
   Select **Start Conversation**, allow the microphone, and speak in English,
   Hindi, or Hinglish. Speak over a reply to check interruption.
4. Wait for the **Saved** status and select **End Conversation**. Use the
   displayed ID in the existing conversation details or send it to the normal
   text chatbot. The raw history endpoint
   `GET /python/chat/conversations/{conversation_id}/messages?format=raw`
   shows the source and includes cancelled assistant transcripts.
5. Open `http://127.0.0.1:8020/docs` for HTTP API documentation.

`VOICE_DEVELOPMENT_DEMO=true` makes the page available before sign-in. The
WebSocket still requires authentication and CSRF. The simulated FIR workflow is
available only with both `VOICE_DEVELOPMENT_DEMO=true` and
`ENABLE_MOCK_TOOLS=true`. Use these settings on a development instance.

### WebSocket protocol

Native clients send an existing `Authorization: Bearer <access-token>` header.
Browser clients send cookies, an allowlisted `Origin`, and the decoded CSRF
cookie value as `csrf_token` in the first JSON frame. Native clients that
include CSRF cookies must also prove possession using the existing CSRF
header or the first frame. The same JWT signature, expiration, `sub`, account
status, and token version checks apply. Authentication and the initial
conversation checks complete before a Gemini connection opens.

```json
{"type":"session.start","conversation_id":null,"language":"auto","request_id":"optional-client-retry-id"}
```

Wait for `session.started`. It includes `session_id`, `conversation_id`,
`input_rate`, `output_rate`, and `chunk_ms`. Send mono signed PCM16
little-endian data in binary frames of `input_rate * chunk_ms * 2 / 1000`
bytes. Playback frames contain mono PCM16 little-endian at `output_rate`.
`assistant.interrupted` and `assistant.reset` discard queued audio from the
prior playback generation. `transcript.user` and `transcript.assistant`
carry progressive text, and `history.saved` confirms a database write with its
shared sequence number. Send `{"type":"session.end"}` to end. Reconnect with the
returned conversation ID. If the connection fails before receiving it, repeat
the same optional `request_id` with an omitted or null conversation ID.

The first turn allocates its user and assistant sequence slots atomically.
Finalized transcripts share the same collections, title generator, counters,
and timestamps as text chat. Interrupted assistant text is recorded as
cancelled when available. Partial captions and audio are kept in process
memory during streaming. Voice restores a bounded context once per fresh
Gemini connection and uses the provider's resumption handle when available.
Provider events carry no stable transcript ID across independent sessions.
Provider replay is handled within a resumed bridge and the client creates a
new audio stream on a fresh WebSocket. Unfinalized speech may be lost during
a disconnect.

### Data tools

The current-time tool is available by default with function calling. Enable
`VOICE_ENABLE_REAL_READ_TOOLS` only after obtaining organizational and Gemini
data-handling approvals. Linked conversations can restore prior chat turns.
The assistant fetches case fields and OCR excerpts when requested. With the flag
off, stored context from case-linked and OCR conversations is withheld from Live.

Approved reads use the current identity, owned repository records and fixed
authenticated endpoints under `IGWA_DIARY_BASE_URL`, `IGWA_OCR_BASE_URL` and
`IGWA_CHATBOT_BASE_URL`.
The OCR metadata endpoint is used for structured fields. The result endpoint is
used for targeted excerpts, with access limited to the active conversation or an
owned case's recorded FIR link. Diary investigation entries are retrieved
separately from diary metadata. Workflow mutations are disabled by default.
Enable `VOICE_ENABLE_WORKFLOW_WRITES` only for an approved deployment and client.
A locked diary follows the existing Diary service routing for subsequent progress.
Each generated diary, progress entry, and diary lock requires its own explicit
client confirmation. The existing Diary service owns those history entries.

Audio and JSON controls have separate token buckets per session. Audio is billed
by PCM bytes after exact frame-size validation. Tool calls have a per-session
budget that counts individual calls in a Gemini batch. Connection attempts are
limited before authentication by peer and by worker. See the `VOICE_AUDIO_*`,
`VOICE_CONTROL_*`, `VOICE_TOOL_*` and `VOICE_CONNECT_*` settings in `.env.example`.
For a multi-worker deployment the connection quotas apply to each worker.

### Diagnose voice startup

Start the chatbot from this checkout so it uses the project `.env`. Shell or
service-manager environment variables take precedence. A voice upgrade rejected
with HTTP 401 is an authentication failure, HTTP 403 indicates a disabled voice
feature or untrusted Origin, HTTP 429 indicates connection throttling, and HTTP
503 indicates unavailable authentication or chat history. The error code and
request ID identify the failing stage without logging credentials.

The server bounds opening authentication with `VOICE_AUTH_TIMEOUT`, the first
control message with `VOICE_START_MESSAGE_TIMEOUT`, and initialization after
`session.start` with `VOICE_INITIALIZATION_TIMEOUT`. The CLI exposes separate
`--open-timeout` and `--session-timeout` options.

If startup logs `mongodb_dns_timeout` with a `mongodb+srv` URI, check SRV and TXT
resolution from the machine running the chatbot. An HTTP health response can
still succeed while MongoDB-backed authentication and history are unavailable.

### Flutter workflow over the existing WebSocket

Use the [frontend integration guide](docs/voice-frontend-integration.md) for the production app handoff, request examples, and release checks.

Send the current conversation ID with `session.start` when resuming.
`session.started` includes `workflow_enabled` and `workflow_writes`.
Use the existing Bearer or cookie/CSRF flow. New commands remain on the
authenticated socket, and PCM and transcription frames keep their existing shapes.

| Direction | Event | Contract |
| --- | --- | --- |
| Server ? client | `upload_required` | `upload_kind`, `method`, `path`, `conversation_id`, `file_field`. Evidence also includes `case_id` and `category_field`. Resolve paths against the appropriate configured service origin. |
| Client ? OCR | HTTP multipart POST | Send `file` and the current `conversation_id` to `/python/ocr/upload` using the user's authentication. |
| Client ? server | `fir.upload.request` | Optionally request the FIR upload event directly on an authenticated voice socket. |
| Client ? server | `upload_completed` | Send only `type` and the returned `document_id`. The server retrieves and validates the saved OCR result. |
| Client ? server | `upload_failed` | `reason` is `unsupported_file`, `upload_error`, or `cancelled`. |
| Server ? client | `upload_completed`, `ocr_processing`, `ocr_completed` | Carry `document_id`, `ocr_status`, `metadata_status`, `page_count`, and `text_char_count`. `ocr_completed` also carries `status` and `ready`. |
| Server ? client | `tool_started`, `tool_completed` | Carry `tool`. Completion includes `ok` and optional `code`. A prepared write has code `CONFIRMATION_REQUIRED`. |
| Server ? client | `case_selection_required` | Display the verified `cases` and ask the user which case to select. |
| Server ? client | `confirmation_required` | Render the exact `operation` and `preview`. The `confirmation_id` is socket-local, one-use, and expires after `expires_in_seconds`. |
| Client ? server | `workflow.confirm` or `workflow.cancel` | Send the `confirmation_id` only after the user acts on the preview. |
| Server ? client | `workflow.result`, `diary_generated`, `progress_added`, `diary_locked` | Carry the outcome, relevant IDs and available current PDF URLs. A replay may include `duplicate`. Show `pdf_status` separately from the write outcome. |
| Server ? client | `error` | `code`, `message`, `retryable`. |

For evidence, upload directly to the emitted Diary path with `files`, one
`evidence_category` per file, and the same `conversation_id`. Keep the response
from the existing evidence API. The voice socket accepts OCR completion IDs only.

The Diary progress endpoint has no upstream idempotency key. The voice service
persists a majority-acknowledged submission claim before dispatch. If the
downstream outcome is ambiguous, it returns `WRITE_OUTCOME_UNKNOWN` and will
not send the same operation again. Reconcile the result through Diary and
conversation history. Claims live in `voice_workflow_requests` and voice context
lives on the owned conversation document. Apply the deployment's case-data
retention policy to that collection. The Diary FIR payload has one narrative field
(`application`). The voice service uses the original text from
`metadata.application.text` for a verified FIR. If the OCR service could not
extract that passage, enter and verify the original application in the dashboard
and request diary generation again. The review shows the exact application
and payload before approval. No PDF bytes go through the WebSocket or Gemini Live.

### Run the orchestration locally or on Ubuntu

The three existing services must use compatible authentication and the same
IGWA MongoDB database. Configure their existing secrets and datastore settings
before launching. Set `ENABLE_VOICE_CHAT=true`, `CHAT_HISTORY_ENABLED=true`, and
`VOICE_ENABLE_REAL_READ_TOOLS=true` in the chatbot environment. Enable
`VOICE_ENABLE_WORKFLOW_WRITES=true` only for approved workflow testing. Keep
`ENABLE_MOCK_TOOLS=false`. Service URLs and timeout defaults are in
`.env.example`.

On Windows, from each respective checkout and its configured virtual environment,
run these in separate PowerShell terminals:

```powershell
# Igwa_ocr
.\.venv\Scripts\python.exe -m uvicorn main:app --host 127.0.0.1 --port 8030
# igwa_diary
.\.venv\Scripts\python.exe -m uvicorn igwa_diary.api:app --host 127.0.0.1 --port 8010
# igwa-chatbot
.\.venv\Scripts\python.exe -m uvicorn api:app --host 127.0.0.1 --port 8020 --ws-max-size 65536
```

From the chatbot checkout, run the terminal client with an approved test PDF:

```powershell
.\.venv\Scripts\python.exe -m pip install "websockets>=15" sounddevice httpx
.\.venv\Scripts\python.exe test_voice_live.py --fir-pdf "C:\path\to\approved-fir.pdf" --auto-upload --debug
```

Use `--fir-pdf` without `--auto-upload` to exercise Gemini's native
`request_fir_upload` tool. Gemini receives a pending result on its original
function call ID immediately. The conversation stays available while the user
selects a file and OCR runs. Gemini receives a separate application event on
success, cancellation, failure or timeout. Debug mode prints workflow
diagnostics and omits conversation transcript text. Use `ocr_completed` with
`ready: true` to identify the verified document.

On Ubuntu, run the equivalent commands from each respective checkout under the
deployment's service supervisor. Keep the services on loopback when colocated,
and use the existing HTTPS reverse proxy with WebSocket upgrade support for
remote application clients.

```bash
# Each checkout, if its environment is not already provisioned
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
# Igwa_ocr
.venv/bin/python -m uvicorn main:app --host 127.0.0.1 --port 8030
# igwa_diary
.venv/bin/python -m uvicorn igwa_diary.api:app --host 127.0.0.1 --port 8010
# igwa-chatbot
.venv/bin/python -m uvicorn api:app --host 127.0.0.1 --port 8020 --ws-max-size 65536
```

### Automated tests

```powershell
.\.venv\Scripts\python.exe -m pytest -q --basetemp .pytest_cache/voice-suite
```

The voice suite mocks Gemini Live, MongoDB, and upstream service calls. The
AudioWorklet harness runs under Node.js. A live microphone and a real Gemini
account are needed to verify end-to-end speech manually.

### Browser testing dashboard

Open **http://127.0.0.1:8020/voice-test** in Chrome or Edge. The dashboard
runs inside FastAPI with browser JavaScript and AudioWorklets. It requires an
IGWA access token from an active test account, access to the shared IGWA
MongoDB database, and the chatbot's existing Gemini Live configuration.

Use three PowerShell terminals, with each terminal in its service checkout
and its existing virtual environment provisioned. From the chatbot checkout,
the sibling directories are `..\Igwa_ocr` and `..\igwa_diary`.

```powershell
# OCR, from the Igwa_ocr checkout
.\.venv\Scripts\python.exe -m uvicorn main:app --host 127.0.0.1 --port 8030
```

```powershell
# Case Diary, from the igwa_diary checkout
.\.venv\Scripts\python.exe -m uvicorn igwa_diary.api:app --host 127.0.0.1 --port 8010
```

```powershell
# Chatbot, from the igwa-chatbot checkout
$env:VOICE_DEVELOPMENT_DASHBOARD = 'true'
$env:ENABLE_VOICE_CHAT = 'true'
$env:CHAT_HISTORY_ENABLED = 'true'
$env:ENABLE_FUNCTION_CALLING = 'true'
$env:VOICE_ENABLE_REAL_READ_TOOLS = 'true'
$env:ENABLE_MOCK_TOOLS = 'false'
$env:VOICE_ENABLE_WORKFLOW_WRITES = 'false'
$env:DIARY_ALLOWED_ORIGINS = 'http://127.0.0.1:8020'
$env:IGWA_OCR_BASE_URL = 'http://127.0.0.1:8030'
$env:IGWA_DIARY_BASE_URL = 'http://127.0.0.1:8010'
.\.venv\Scripts\python.exe -m uvicorn api:app --host 127.0.0.1 --port 8020 --no-proxy-headers --ws-max-size 65536
```

For approved Diary write tests, set `VOICE_ENABLE_WORKFLOW_WRITES=true`
before starting the chatbot. If port 8020 is already in use, use port 18020
in the chatbot launch command, the exact trusted origin and the browser URL.
Leave the OCR and Diary ports as configured above. The first configured
trusted-origin setting takes precedence. The terminal commands set
`DIARY_ALLOWED_ORIGINS` for this chatbot process.

Keep `VOICE_DEVELOPMENT_DASHBOARD` disabled in production. The dashboard and
its helper routes require loopback, and the WebSocket requires the page's
exact origin. Run the dashboard directly on loopback with proxy headers
disabled. It sends the access token in the bridge's opening message and uses
Bearer authentication for HTTP. The existing voice handler authorizes the
session and owns its lifecycle. The history proxy uses the chatbot's existing
server-side API key if configured.

1. **Health and authentication.** Check Chatbot, OCR and Diary for HTTP 200.
   Try an invalid JWT and review the rejection. Paste the test account's JWT,
   choose a language and select **Connect**. A blank conversation ID creates
   a conversation. **New conversation** closes the current connection and
   connects with an empty ID. Health checks verify HTTP reachability.
2. **Voice and interruption.** Select **Start microphone** and grant browser
   microphone access. Say “Get my total cases.” Watch the meter and live
   transcript and listen to the reply. Speak over the assistant to test
   interruption and queue flushing. Mute and unmute the microphone, toggle
   the speaker, stop and restart the microphone, and disconnect. The
   WebSocket voice protocol has no browser text-command event.
3. **FIR and OCR.** Choose an approved FIR PDF up to 20 MiB and select
   **Upload PDF**. To exercise Gemini's upload request, leave automatic upload
   off and ask the assistant to request an FIR upload. When the request
   appears, select the file and **Upload PDF**, or choose **Cancel upload**.
   You can continue speaking while the upload is pending. With automatic upload enabled,
   selecting a PDF or connecting with one already selected starts the upload.
   Wait for `ocr_completed` with `READY` in the console. This means the PDF
   is readable for questions. Check the separate classification and Diary
   eligibility indicators. A readable non-FIR or unclear PDF stays available
   for questions. Diary creation requires the original verified FIR and the
   mandatory fields. Check the document ID, counts, extracted text and
   metadata, then say “Read the uploaded document,”
   “What is the complainant's name?” and “Who are the accused persons?”
   Upload a second PDF in the same conversation and repeat after verification.
4. **Case selection and Diary reads.** Ask for the latest diary. If multiple
   cases require disambiguation, use the displayed case candidates and say
   “Select case” with its identifier, then ask for the latest diary again.
   Check the selected case and diary identifiers and use **Open PDF** when an
   authorized URL is returned.
5. **Diary writes.** With server writes enabled, check **Allow reviewed Diary
   writes for this connection** before connecting. The dashboard reports the
   server configuration and session permission separately. After FIR verification, say
   “Generate a case diary from this FIR.” Review the proposal and select
   **Reject** to test cancellation. Ask again and approve on an approved test
   record. Say “Add this case progress” followed by the approved test note
   and review its proposal. Read the latest diary before testing “Lock the
   latest diary” on a test record intended for locking. Review each proposal
   independently and check the outcome, identifiers, PDF status and URL.
6. **History and diagnostics.** Disconnect so the server can flush
   transcripts. Select **Load conversations**, choose the conversation and
   inspect its messages. Use **Older messages** and **More conversations**
   when pagination is available. Select **Reconnect to selection** to resume.
   Filter console events by tool, event or ID. Export sanitized JSON and use
   **Clear** to reset the console.

Run the complete chatbot test suite from its checkout:

```powershell
.\.venv\Scripts\python.exe -m pytest -q --basetemp .pytest_cache/dashboard-full-suite
```

## Original OCR PDFs in chat history

The OCR service writes existing `file_upload` and `ocr_result` messages when
OCR succeeds. Its independent background worker uploads the original bytes as
`application/pdf` to a private Vercel Blob store and updates
`Igwa.ocr_documents.original_file`. The worker can publish its first state
after chat history becomes visible.

`GET /python/chat/conversations/{conversation_id}/messages` returns the PDF
fields in `data.messages[].data` of OCR `file_upload` messages when using
`?format=raw`. The default Flutter response exposes the same fields in
`data.turns[].response.data` on the corresponding OCR turn. Raw history
enriches the selected page. Flutter continues to return its existing turn list.

### MongoDB mapping

| Stored field | History use |
| --- | --- |
| `messages.references.ocr_document_id` | Matches the string `ocr_documents.document_id`. |
| `ocr_documents.user_id`, `conversation_id`, `deleted_at` | Independently scope the lookup to the authenticated user, the owned conversation and active records. |
| `messages.data.filename` | Preserves the filename in raw history. Flutter retains its existing file list and OCR filename. |
| `original_file.filename` | Filename recorded by the OCR worker. |
| `original_file.storage_provider` | Must be `vercel_blob`. |
| `original_file.storage_store_id`, `storage_key` | Must match the configured private store and the worker's exact `ocr-documents/<user_id>/<document_id>/original.pdf` path. |
| `original_file.upload_status` | Determines whether the PDF can be signed. |
| `original_file.content_type`, `file_size` | Returns `application/pdf` and the size in bytes when present. |

The metadata lookup uses one projected query for distinct references and reuses
the existing unique `document_id_1` index. Chat history reads neither OCR text
nor PDF bytes for this lookup and makes no OCR API request. Flutter continues
to return its existing OCR response data.

### Response and frontend integration

Completed upload, raw message `data` excerpt. The example URL is illustrative.

```json
{
  "filename": "FIR.pdf",
  "file_url": "https://example.private.blob.vercel-storage.com/ocr-documents/OWNER/DOCUMENT/original.pdf?vercel-blob-delegation=EXAMPLE&vercel-blob-signature=EXAMPLE&vercel-blob-valid-until=1796726100000",
  "file_upload_status": "completed",
  "content_type": "application/pdf",
  "file_size": 245678,
  "file_url_expires_at": "2026-12-08T10:35:00Z"
}
```

Pending upload, raw message `data` excerpt.

```json
{
  "filename": "FIR.pdf",
  "file_url": null,
  "file_upload_status": "pending",
  "content_type": "application/pdf",
  "file_size": 245678,
  "file_url_expires_at": null
}
```

Show **Open PDF** when `file_url` is present. Open the URL as supplied using a
browser navigation or PDF viewer that can start with GET. The request goes
directly to Vercel Blob. Keep the query string intact and omit IGWA
authorization headers. Refresh the same history page after expiry or to check
on `pending` or `uploading` files. Use `file_url_expires_at` as the UTC
expiration timestamp. Treat a null URL as unavailable for viewing. `failed`
reports a failed storage upload and `unavailable` covers missing or unauthorized
metadata and signing failures. A signing failure leaves the stored status
intact. PDFs may briefly show as unavailable before the worker publishes its
first state.

### Production configuration

- Install Node.js 20 or later where the chatbot process can launch it. Install
  the locked SDK at build time with
  `npm ci --prefix backend/blob_signer --omit=dev`.
- Set `OCR_ORIGINAL_BLOB_TOKEN` in the chatbot server's secret environment to a
  read-write token for the dedicated private OCR store. This reuses the OCR
  worker's setting name. Vercel documents a store read-write token for static
  delegation issuance and also supports OIDC in a linked Vercel project.
  This integration uses the current OCR store's static credential.
  [Vercel signed URL authentication](https://vercel.com/docs/vercel-blob/vercel-signed-urls#issuesignedtoken)
- Set `OCR_PDF_URL_TTL_SECONDS` only to override the 900-second default. The
  chatbot accepts 1 to 86,400 seconds. Use the shared MongoDB connection
  already configured for the chatbot and allow HTTPS egress to Vercel's Blob
  control API.

The official `@vercel/blob` SDK obtains a GET-only delegation for the exact
pathname and creates a new signed private URL locally on each history fetch.
A bounded in-memory cache reuses the exact-object delegation for about two
minutes at a given URL TTL. At most two signing batches run concurrently per
chatbot process, with up to eight delegation calls per batch. The metadata
lookup has a 250 ms budget, delegation issuance has a 900 ms batch deadline,
and a stalled signer is retired after a 1.6-second response timeout.
Overloaded or failed signing yields an unavailable link. History responses
use `Cache-Control: private, no-store`. A signed URL is a bearer link until
its expiry. Keep it out of logs, analytics and persistent client storage.
[Vercel signed GET documentation](https://vercel.com/docs/vercel-blob/vercel-signed-urls#get---get-a-blob)

For deployment acceptance, use a known original PDF in the private OCR store.
Open the signed URL in the browser and verify a GET returns the original file
with `Content-Type: application/pdf` and inline disposition. Confirm your
viewer can read it, including range reads if it uses them. Open the URL after
expiry in a fresh session, then refresh history and verify that the new URL
works. Vercel documents inline browser display for PDF content types.
The local SDK test uses a mocked Blob control plane. Live access, response
headers and expiry enforcement require a configured private store credential.
[Vercel Blob content disposition](https://vercel.com/docs/vercel-blob/public-storage#accessing-public-blobs)

### Local latency measurement

Measured 40 paired requests per scenario through FastAPI's test client with
in-memory MongoDB and mock Vercel delegation responses. The baseline used the
pre-change raw history service. The signer process was warmed before sampling.
A cold delegation means a cache miss in an already-running signer. Production
database and Vercel network round trips, plus first process startup, are
outside these measurements.

| Raw page with three rows | Before p50 / p95 | After p50 / p95 |
| --- | --- | --- |
| Plain chat | 5.81 / 11.10 ms | 5.78 / 11.50 ms |
| Pending PDFs | 5.27 / 8.88 ms | 5.62 / 9.36 ms |
| Completed PDFs, cold delegations | 4.53 / 6.42 ms | 8.41 / 11.45 ms |
| Completed PDFs, warm delegations | 3.25 / 5.17 ms | 5.16 / 8.16 ms |
