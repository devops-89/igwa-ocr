# IGWA Chatbot multi-state implementation

**PARTIALLY IMPLEMENTED / INTEGRATION BLOCKED**

The implementation uses the reviewed findings supplied in the request. No separate audit file was located in the three checkouts. Diary TENANCY.md documents its field-name inspection of users. I verified those names against its JWT code and Chatbot account lookup without accessing police records.

## Request and voice flow

1. Chatbot verifies the signed NestJS access token and the existing issuer, audience, expiry, type, account and token-version checks. Both token and active account must supply matching state and stateIsoCode. Supported codes are ASCII br and up, case insensitive. The trimmed English or Hindi state name must match. A conflicting legacy isoCode fails. A missing canonical claim requires refresh or sign-in. Correct a missing or inconsistent account assignment before reissuing credentials.
2. HTTP handlers and the voice socket bind a frozen identity to the current task. AnyIO propagates it into workers. Each socket opens an owned, active conversation and restores its authorized references. Reconnect repeats authentication. Periodic and operation checks re-read the account. A transfer invalidates the previous token.
3. The common workflow validates FIR ownership, requests confirmation, records a persistent claim and calls Diary with conversation_id and the unchanged bearer token. The operation, case or document, approval ID and expiry stay with the pending action. Receipts also distinguish the tenant, owner and conversation. A transport failure leaves the claim pending for reconciliation. A 401 requires reauthentication. Never automatically replay an uncertain write.
4. Diary resolves the tenant and template. Its tenant_db.py reads messages and conversations by user_id and tenantId and supplies a template version when it stamps its own messages. Chatbot does not set templateVersion. Its internal creation_request_id includes the tenant because the existing shared unique index uses user and request. File sessions use users/<user_id>/<tenant_id>/.

Illustrative MongoDB excerpts follow. The message foreign key is a BSON ObjectId. The conversation also stores its string ID.

~~~js
{ _id: ObjectId("111111111111111111111111"), conversation_id: "111111111111111111111111",
  user_id: "222222222222222222222222", tenantId: "up", chat_type: "query", is_deleted: false }
{ conversation_id: ObjectId("111111111111111111111111"), user_id: "222222222222222222222222",
  tenantId: "up", source: "voice", role: "user", sequence_number: 1, status: "completed" }
~~~

## Changes by file

| Files under backend | Purpose |
| --- | --- |
| auth.py, tenancy.py | Verify account and signed identity and bind task-local context |
| history_repo.py, history_service.py | Scope CRUD, atomic sequence allocation, summaries, pagination, counts, deduplication and message writes |
| history_view.py, history_pdf.py, ocr_context.py | Filter case, diary, entry, evidence, original PDF and OCR context lookups |
| resource_access.py, service.py | Tenant-scoped ownership and assignment including the Diary self-assignment exclusion, evidence and legacy file sessions |
| admin_history.py, admin_view.py | Verify target account state and restrict bulk history and PDF reads to the same state. No policy authorizes expanding Super Admin across states. Cross-state requests fail closed pending policy clarification. |
| voice/routes.py, voice/real_tools.py | Bind socket identity and check protected reads and reauthentication |
| voice/fir_catalog.py, voice/dashboard.py | Verify stored FIR and source conversation before reuse and local preview |
| voice/transcript_service.py, voice/evidence.py | Scope direct transcript and evidence queries including request state nested in the owned conversation |
| voice/workflow.py, voice/workflow_store.py, voice/api_client.py | Bind confirmations and receipts and distinguish authentication failure |
| tests and tools/check_diary_tenants.py | Update signed fixtures and synthetic records, test transfers and isolation, exercise actual local Diary application |

The existing routers, provider, session manager, prompts, audio path, tool definitions, template files and frontend remain shared. The bridge holds identity alongside the existing session IDs. No client tenant field is needed. Existing confirmation_required, workflow.confirm, workflow.cancel, workflow.result, evidence.upload.request and evidence.upload.status events remain. The response keeps result.api_response, diary_details, individual and cumulative PDF fields, and structured lock history.

## Local integration and limits

Use process-local IGWA_DIARY_BASE_URL=http://127.0.0.1:8000 and CHAT_DIARY_API_BASE_URL=http://127.0.0.1:8000 for voice and history. Voice retains its 8010 default. History otherwise uses the request base. The health probe at port 8000 timed out. The running server and its environment could not be certified. No production settings were changed.

Run .venv/Scripts/python.exe -B tools/check_diary_tenants.py from Chatbot with the adjacent Diary checkout and its test dependencies. The harness uses the actual Diary ASGI application, local loopback client, DIARY_ENV=local and DIARY_ENABLE_UP=true in its process, synthetic signed credentials, mongomock, simulated transaction callbacks, temporary PDFs and fake Blob storage. OCR HTTP responses are synthetic and AI is disabled. It exercises the common voice workflow and confirmations through the real API client, verifies the outbound Authorization header, and calls Diary with a Chatbot conversation. Evidence uses the multipart endpoint directly. It does not establish replica-set rollback behavior, network deployment, live NestJS issuance, Gemini Live speech quality or Flutter behavior.

OCR services/ocr/history.py creates and updates shared conversations and messages by user without tenantId. services/ocr/storage.py also stores documents by user without tenantId. The actual adapter interoperability test expects denial and marks this timeline blocked. OCR must resolve the verified account and JWT tenant, stamp new documents, messages and conversations and scope all reads, sequence updates, metadata callbacks and writes by owner and tenant. The same extraction and classification can remain. Until then a fresh OCR upload cannot reliably enter the secure voice workflow. Do not remove conversation_id or accept unstamped references.

## Historical data proposal

Review Diary igwa_diary/migrate_bihar.py before any separate migration. Its verified Bihar inputs and consistency checks cannot establish provenance for every standalone chat, file, OCR document or receipt.

1. Dry-run against a snapshot. Build an immutable manifest from independently verified historical state assignments at creation, original issuer audit records or an already verified case and unbroken ownership chain. Include record IDs, trusted evidence IDs, timestamps and expected parent links. Current user state alone is insufficient.
2. Group by tenant, owner and conversation. Check case ownership, evidence and diary links, OCR origin, stored messages, summaries, embedded workflow and receipts together. Report missing provenance, mixed chains, deleted parents, conflicting stamps, collisions and uncertain writes separately. Keep pending confirmations expired. Quarantine unresolved groups and block retry of unresolved writes.
3. Only after separate approval, back up and use transactions with compare-and-set predicates on original owner, parent, revision and missing stamp. Preserve existing valid stamps. Map old creation keys and receipt IDs to their new tenant namespaces in the same transaction, checking for duplicates before copying. Reconcile uncertain operations against Diary before unlocking a retry. Never infer template versions in Chatbot.
4. Re-run the dry run and require zero remaining eligible changes. Compare counts, sequence ranges, parent links and retry behavior and verify negative reads from the other state. Restore the snapshot if validation fails. No migration was executed.

## Verification record

- Baseline with a fresh writable pytest temporary directory had 371 passes and 23 failures in tests/test_api.py, tests/test_central_history.py, tests/test_cookie_auth.py and tests/test_performance_and_security.py. These include route documentation, cookies, CORS and CSRF. The original default pytest temp root denied access.
- The broad regression run had 368 passes, 25 failures and one expected failure. The additional failures were the foreign OCR error code and a Node audio timeout. After restoring RESOURCE_NOT_FOUND, the focused run across audio, reads, FIR retrieval, tenant and PDF tests passed 48 with one 10-second Node timeout. Running node tests/voice/worklets.cjs directly passed in 10.4 seconds. No audio code was changed. These are separate runs, not a single clean suite.
- The 13 new tenant tests passed. They cover bad or contradictory signed claims, transfer and invalidation, same-user cross-state cases, evidence, messages, OCR PDF storage and history, reuse of request IDs, administrative denial, concurrent authenticated sockets with fake Gemini, reconnect and a stale pending approval. Existing mocked tests cover cancellation, expiry, revocation, unknown outcomes, evidence controls and event/response structure.
- The separate cross-module harness passed both states. It observed br/v1/form_120a_paged.html and up/v1/case_diary.html at the actual Jinja loader. POST /python/api/process-fir-payload, POST /python/api/case/{case_id}/progress, POST /python/api/{case_id}/evidence/upload, GET /python/api/case/{case_id}/evidence, POST /python/api/diary/{diary_id}/lock and GET /python/api/cases all returned HTTP 200 in each state. The individual PDF download also returned 200 and PDF bytes. Progress after lock returned a new diary ID. Each timeline had 12 sequential tenant-stamped messages and the same count in Chatbot. The harness verified diary_details.diary_id in api_response. The actual OCR-created timeline is the expected failure described above.
- The harness uses an in-process ASGI transport. No production or remote service was exercised, no records were migrated, no external repository was edited, and no changes were committed, pushed or deployed.

## Git status

Before implementation only backend/routes.py was modified. Its existing 11 removed lines remain untouched. Working-tree blob 8319f57beaf2c646eb4ab033330ca66d45430359 matched the original diff after implementation.

After implementation the modified backend files are the ones in the table plus the unchanged user edit to backend/routes.py. New files are backend/tenancy.py, tests/test_tenants.py, tools/check_diary_tenants.py and this report. Modified test files follow.

~~~text
tests/conftest.py
tests/test_admin_history.py
tests/test_central_history.py
tests/test_chat_history.py
tests/test_cross_module_integration.py
tests/test_flutter_history.py
tests/test_history_pdf.py
tests/test_ocr_context.py
tests/test_performance_and_security.py
tests/test_security_access.py
tests/voice/test_dashboard.py
tests/voice/test_evidence.py
tests/voice/test_fir_retrieval.py
tests/voice/test_fir_upload.py
tests/voice/test_flutter_live.py
tests/voice/test_voice_limits_and_reads.py
tests/voice/test_voice_routes.py
tests/voice/test_workflow.py
~~~
