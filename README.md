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
