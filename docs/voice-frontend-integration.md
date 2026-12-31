# IGWA Gemini Live frontend integration

This guide is for the Flutter team adding live voice, FIR upload, and reviewed Case Diary generation to the existing IGWA app. Use the current signed-in user, the existing conversation UI, and the public Chatbot and OCR APIs. The Chatbot runs Diary operations after the user reviews and approves the proposed write.

## 1. Configure the environments

| Service | Local development | Production |
| --- | --- | --- |
| Chatbot | `http://127.0.0.1:8020` | Environment-specific HTTPS Chatbot base URL |
| OCR | `http://127.0.0.1:8030` | Environment-specific HTTPS OCR base URL |
| Voice | `ws://127.0.0.1:8020/python/chat/voice/live` | `wss://<chatbot-host>/python/chat/voice/live` |

Use a reachable development host from the device or emulator. Its loopback address refers to the device or emulator itself. Keep the service URLs in the app's existing environment configuration.

The Chatbot needs `ENABLE_VOICE_CHAT=true`, `CHAT_HISTORY_ENABLED=true`, `ENABLE_FUNCTION_CALLING=true`, `VOICE_ENABLE_REAL_READ_TOOLS=true`, and working Gemini Live and MongoDB settings. Enable `VOICE_ENABLE_WORKFLOW_WRITES=true` for environments that allow reviewed writes. Keep `ENABLE_MOCK_TOOLS=false`. The local test dashboard at `/voice-test` and its routes under `/voice-test/*` are developer tools. App traffic uses the public endpoints in this guide.

### Authentication

- **Flutter Android and iOS:** Use the existing IGWA access JWT. Send `Authorization: Bearer <access-token>` in the WebSocket upgrade and on authenticated HTTP requests. Use the same account for Chatbot and OCR. Keep credentials in the app's existing auth layer and exclude them from URLs and diagnostics.
- **Flutter Web:** Use the existing cookie-auth setup. Configure the app origin in the backend's exact trusted origin list, allow credentialed requests, and serve the access and CSRF cookies with the deployment's appropriate domain and cookie attributes. Send the decoded CSRF cookie value as `csrf_token` in `session.start`. For the OCR upload, send the corresponding CSRF header, typically `X-CSRF-TOKEN`. Browser WebSocket constructors lack a custom Authorization header. A browser deployment with only Bearer auth needs a production auth integration from the backend team.
- **History HTTP:** If the deployment enforces `CHATBOT_API_KEY`, use the existing trusted gateway or backend-for-frontend to attach `X-API-Key`. Keep the key server-side.

## 2. Connect and stream audio

Implement a voice session controller with one WebSocket, one capture stream, one playback queue, and the server-issued conversation ID. The chat screen can listen to this controller for session state, captions, uploads, and diary actions.

Native Flutter can open the upgrade with `dart:io`. Use the app's existing transport wrapper where available.

```dart
final socket = await WebSocket.connect(
  voiceUrl,
  headers: {'Authorization': 'Bearer ${auth.accessToken}'},
);

socket.listen(
  (message) {
    if (message is String) {
      handleVoiceEvent(jsonDecode(message) as Map<String, dynamic>);
    } else if (message is List<int>) {
      playback.enqueuePcm16(Uint8List.fromList(message));
    }
  },
  onError: handleVoiceError,
  onDone: handleVoiceClosed,
);

socket.add(jsonEncode({
  'type': 'session.start',
  'conversation_id': existingConversationId, // null for a new conversation
  'language': 'hinglish', // auto, en, hi, hinglish, bho, bn
  'request_id': startRequestId, // optional, stable for retries of this start
  'extended_events': true,
}));
```

The `language` field sets the initial reply preference. Users can switch by speaking a different language or asking for one on the active socket. Keep the current conversation ID and pending workflow controls when they switch.

Wait for `session.started` before streaming microphone frames. Store its `conversation_id` as the active conversation and read `input_rate`, `output_rate`, `chunk_ms`, `workflow_enabled`, and `workflow_writes`. The last two flags are the source of truth for enabling workflow and write controls in this session. The app does not send an `allow_writes` field on the public socket.

- Capture mono signed PCM16 little-endian. Resample as needed and send binary frames of `input_rate * chunk_ms * 2 / 1000` bytes. With 16 kHz and 20 ms, each frame is 640 bytes. Use raw samples without WAV headers or Base64.
- Play incoming binary frames as mono PCM16 little-endian at `output_rate`, currently 24 kHz. Output messages vary in length up to 3,840 bytes (80 ms). If the existing player needs 20 ms blocks, buffer into 960-byte blocks and play the final tail. Bound the playback queue and flush it on `assistant.interrupted`, `assistant.reset`, or disconnect. Use `assistant.audio_started` and `assistant.audio_complete` to track playback generations.
- Upsert `transcript.user` and `transcript.assistant` by `sequence_number` within a connection. Replace the caption with `text`, mark it final with `is_final`, and show cancellation with `interrupted`. Socket transcript numbers are separate from persisted history sequence numbers.
- Send `microphone.mute` and `microphone.unmute` as JSON controls. Pause capture during `session.reconnecting` and resume after `session.recovered`. On a fresh socket, send the previous `conversation_id` in a new `session.start`. If startup failed before returning an ID, reuse the original `request_id` for that same start.
- Send `{"type":"audio.stream_end"}` after the last PCM frame when capture stops and the session should remain open. Muting already sends an end marker and drops unsent capture. Unmute before restarting capture.
- To end the session after a response, wait for `turn.completed`, stop capture, send `{"type":"session.end"}`, and release audio resources. The server flushes history, emits `session.ended` for extended clients, and closes normally. Ending mid-turn can cancel input or output. Clear socket-local previews on disconnect.

### Flutter transport and callbacks

In `GeminiLiveService`, replace the provider socket and JSON codec with the IGWA transport above. Keep the existing recorder, resampler, playback queue, echo suppression and Bluetooth routing. Start sending raw PCM after `session.started`. Route binary responses to the existing player, including frames interleaved with JSON events. The existing IGWA access token is the native connection credential. Provider keys, system instructions, model settings and tools are managed by the backend.

In `HomeChatbotController`, map `session.started` to readiness, the two transcript events to caption upserts, `speech.started` and `speech.ended` to microphone activity, `assistant.interrupted` and `assistant.reset` to playback flushes, and `turn.completed` to turn completion. The transport can emit completion while buffered audio is still playing. Preserve playback completion callbacks for device-level state. Register listeners once per socket and ignore stale callbacks after reconnect. Keep conversation selection and attachment UI state in the controller.

### Typed input with optional attachments

Send a typed turn when listening and no speech is in flight. Pause recorder delivery while submitting if needed to avoid mixing it with a spoken turn. Resume capture for the next spoken turn or for barge-in once playback begins. The accepted typed question is echoed as a final `transcript.user` with `input_kind: "text"`. Assistant audio and transcripts use the same events as spoken input. Enable output transcription on the server for persisted spoken answers and captions.

```json
{"type":"message.send","text":"Summarize this note aloud.","text_attachment":"The site inspection started at 09:30."}
```

Use the existing image picker, apply orientation, resize to at most 1,024 pixels per side and JPEG-encode to at most 40 KiB. Use one still image per message. The backend verifies and re-encodes it before delivery. A text attachment is inline plain text. History stores the question and finalized assistant transcript. Image bytes and the input attachment text are per-turn context.

```dart
// Imports also used by the socket example: dart:convert, dart:io, dart:typed_data.
void sendTurn(WebSocket socket, String text,
    {String? textAttachment, Uint8List? jpeg}) {
  if (jpeg != null && jpeg.length > 40 * 1024) {
    throw ArgumentError('Compress the JPEG to 40 KiB or less.');
  }
  final message = jsonEncode({
    'type': 'message.send',
    'text': text,
    if (textAttachment != null) 'text_attachment': textAttachment,
    if (jpeg != null) 'image': {'mime_type': 'image/jpeg', 'data': base64Encode(jpeg)},
  });
  if (utf8.encode(message).length > 60000) {
    throw ArgumentError('The combined voice message is too large.');
  }
  socket.add(message);
}
```

## 3. Upload a PDF and show OCR status

### PDF questions and multiple attachments

After readiness, POST a PDF to the configured OCR service with the current `conversation_id` and multipart `file` field. An existing PDF already uploaded to that conversation can be selected by its returned UUID. For OCR documents in a different conversation, switch to that conversation or upload through the OCR API using the active conversation ID.

```dart
// import 'package:http/http.dart' as http;
final upload = http.MultipartRequest('POST', ocrBase.resolve('/python/ocr/upload'))
  ..headers['Authorization'] = 'Bearer $accessToken'
  ..fields['conversation_id'] = conversationId
  ..files.add(await http.MultipartFile.fromPath('file', pdfPath));
final response = await http.Response.fromStream(await upload.send());
if (response.statusCode < 200 || response.statusCode >= 300) {
  throw StateError('OCR upload failed (${response.statusCode})');
}
final result = jsonDecode(response.body) as Map<String, dynamic>;
final id = result['document_id'];
if (result['success'] != true || result['conversation_id'] != conversationId ||
    id is! String ||
    !RegExp(r'^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$',
        caseSensitive: false).hasMatch(id)) {
  throw StateError('OCR returned an invalid document reference.');
}
socket.add(jsonEncode({
  'type': 'ocr.attach',
  'conversation_id': conversationId,
  'document_ids': {...selectedDocumentIds, id}.toList(),
}));
```

Send the entire selected set of up to five distinct PDFs. A successful `ocr.attached` replaces the previous selection. Send an empty array to clear it. A rejected binding leaves the previous selection active. Wait for the acknowledgement before asking a typed or spoken question. On a new socket, rebind after readiness. An upstream provider reconnect on the same socket keeps the selection.

`ocr.attached` reports the current OCR and metadata status. Poll authenticated `GET /python/ocr/{document_id}/metadata` for updates to `metadata_status` or rebind to refresh the snapshot. OCR text can be available while metadata extraction is pending. The assistant searches and retrieves bounded pages from the complete text. Use the existing full OCR GET endpoint for document rendering.

### Restore or select an uploaded FIR

Send the existing `conversation_id` in `session.start` to resume a conversation. Wait for `session.started` and handle the optional `fir.context` event. The server rechecks the selected record using an authenticated OCR read. If the conversation has no saved selection, only an unambiguous record from that conversation can be restored automatically. No PDF upload or OCR processing request is needed.

Example of a revalidated selection

```json
{
  "type": "fir.context",
  "ok": true,
  "verified": true,
  "document_id": "a55ce045-74b6-4da2-b60d-c90ef25ed730",
  "status": "READY",
  "fir_number": "86/2024",
  "police_station": "Station",
  "district": "District",
  "fir_date": "2024-08-19",
  "ocr_status": "completed",
  "metadata_status": "completed",
  "metadata_code": null,
  "page_count": 2,
  "text_char_count": 1520,
  "document_type": "FIR",
  "classification": "FIR",
  "qna_ready": true,
  "diary_eligible": true,
  "diary_code": null
}
```

Use `verified` for FIR classification, `qna_ready` for readable text and `diary_eligible` for the original metadata and application checks. The server rechecks the record and active case before preparing a write. A missing or temporarily unavailable document can produce just `ok: false` and a `code`. Clear stale readiness. For `OCR_PENDING` or `OCR_SERVICE_UNAVAILABLE`, retry a read later. For `OCR_METADATA_UNAVAILABLE`, explain the metadata problem. For `OCR_DOCUMENT_NOT_FOUND`, ask which record the user wants to use. No error triggers an automatic upload.

In a new conversation the user can ask for an existing FIR by number. Gemini calls `get_uploaded_firs`, `search_uploaded_fir` or `select_fir_document`. These are server tools, not WebSocket controls. List and search results appear in `tool_completed.result.firs` with `has_more` and `ambiguous`. Search accepts an FIR number such as `86/24` and optional `police_station`, `district` and `fir_date`. For `FIR_AMBIGUOUS`, let the user narrow the matches by voice before selecting. A selection updates `fir.context` and the authorized OCR response is available in `tool_completed.result.api_response`. An optional `existing_case_id` indicates a verified document link and does not bind the conversation.

Keep the active conversation ID. Discard pending confirmations on disconnect. Always require a new `confirmation_required` and explicit client approval for a new write. When a verified existing diary is returned with `diary_reused: true`, display it without announcing a new creation.

### Verified FIR for the Case Diary workflow

1. When the user asks to upload by voice, wait for `upload_required`. To start from an upload button, send `{"type":"fir.upload.request"}` and wait for the same event.
2. For `upload_kind: "fir"`, verify the emitted `conversation_id` matches the active session and that the request is for `POST /python/ocr/upload` with `file_field: "file"`. Select a PDF and send a multipart request to the configured OCR base. Include the authenticated user's access token for native or the browser cookie and CSRF pair.
3. Send the PDF as multipart field `file` and the active ID as form field `conversation_id`. Let the HTTP library generate the multipart boundary. Accept the response when `success: true`, the response conversation ID matches, and `document_id` is a UUID.
4. On success send `{"type":"upload_completed","document_id":"<returned-uuid>"}` over the existing voice socket. For HTTP 409 send `{"type":"upload_failed","reason":"conversation_conflict"}` once. Expect a nonfatal `error` with `code: "CONVERSATION_CONFLICT"` and `retryable: false`. Clear the pending file and keep the microphone and conversation active. Do not retry or switch automatically. For other failures use `cancelled`, `unsupported_file`, or `upload_error`.
5. Update the screen from `upload_completed`, `ocr_processing`, and `ocr_completed`. The server verifies OCR ownership and conversation binding. Keep the upload state associated with the current document ID so a previous document cannot update a replacement upload.

Show **upload**, **OCR status**, **metadata status**, **classification**, **document Q&A**, and **FIR diary eligibility** separately. Events can include `page_count`, `text_char_count`, `document_type`, `classification`, `qna_ready`, `diary_eligible`, and `diary_code`. A document with `qna_ready: true` supports questions. An OCR result with `classification: "NON_FIR"` or `"UNCLEAR"` can still be readable. Use `diary_code` to give guidance when generation is ineligible. Clear old eligibility indicators as soon as the user requests a replacement.

For a document viewer, fetch `GET /python/ocr/{document_id}` with the user's auth. Its `ocr_data.full_text` is the full document. `metadata.application.text`, when present with `found: true`, is the extracted original complaint/application. Render document text as data and avoid capturing it in telemetry.

## 4. Review and generate a Case Diary

The officer can say **Generate a case diary from this FIR**. When writes are enabled and the FIR and required fields validate, the Chatbot emits `confirmation_required`.

| Field | Frontend handling |
| --- | --- |
| `operation` | Set the dialog title. Supported write operations include `generate_case_diary`, `add_case_progress`, and `lock_diary`. |
| `confirmation_id` | Keep in memory for the current socket. Use once, with the same operation shown to the user. |
| `expires_in_seconds` | Start a countdown when received. Disable approval at expiry. |
| `verified_document_id` | For generation, ensure it matches `preview.fir_document` and the current verified FIR. |
| `preview` | Render the FIR metadata and complete `application.text`, preserving whitespace and line breaks. |

Enable **Approve** only on an active writable session with an unexpired proposal for the current conversation and verified FIR. Require populated `fir_number`, `police_station`, `district`, `fir_date`, `complainant_name`, `fir_document`, and `application.text`. Unavailable optional scalars are null. The four list fields use empty arrays when no entries are available. The application object follows the OCR schema. For an officer-provided verbatim application, both page fields are null.

```json
{
  "type": "confirmation_required",
  "operation": "generate_case_diary",
  "confirmation_id": "c8aff1b5-33be-44a5-a37f-32585615110b",
  "expires_in_seconds": 90,
  "verified_document_id": "c6fd99ba-1369-4f2d-89c7-dde1a93252c1",
  "preview": {
    "document_type": "FIR",
    "fir_number": "42/2026",
    "police_station": "Station",
    "district": "District",
    "case_number": null,
    "document_date": null,
    "fir_date": "2026-12-06",
    "case_type": "CRIMINAL",
    "case_status": null,
    "incident_date": null,
    "incident_date_time": null,
    "incident_location": "Market",
    "complainant_name": "Example Complainant",
    "accused_names": [],
    "witness_names": [],
    "legal_sections": ["BNS 303"],
    "investigating_officer": null,
    "application_summary": null,
    "investigation_actions_findings": [],
    "title": null,
    "application": {
      "found": true,
      "start_page": 2,
      "end_page": 2,
      "text": "I found my shop door open.\nMy laptop was missing."
    },
    "fir_document": "c6fd99ba-1369-4f2d-89c7-dde1a93252c1",
    "conversation_id": "0123456789abcdef01234567"
  }
}
```

Send the confirmation ID with the edited snake_case fields in `payload`. Omitted fields retain their reviewed values. Send null to clear an optional scalar, or an empty array to clear a list. The server binds `fir_document`, `conversation_id`, and the original application to the proposal. Send metadata edits only so the complete application stays on the server without consuming the 60,000-byte control-message limit. Omit `payload` to approve the proposal as shown or to approve progress or locking.

```json
{
  "type": "workflow.confirm",
  "confirmation_id": "c8aff1b5-33be-44a5-a37f-32585615110b",
  "payload": {
    "incident_location": "North Market",
    "legal_sections": ["BNS 303", "BNS 3(5)"]
  }
}
```

```json
{"type":"workflow.cancel","confirmation_id":"<server-issued-id>"}
```

Disable the buttons immediately after submission, dismissal, expiry, or loss of the socket. A voice utterance such as “yes” is not the confirmation control. The client uses the WebSocket confirmation flow for writes; the backend checks ownership and submits the approved payload to the Diary API.

### When the original narrative is missing

When `FIR_APPLICATION_REQUIRED` is reported, let the officer paste the verbatim original complaint and attest that they verified it. Keep the draft in memory for the session. Send this control with the verified FIR ID and the unmodified text. The text field is limited to 12,000 characters and the JSON message to 60,000 UTF-8 bytes.

```json
{"type":"fir.application.provide","document_id":"<verified-fir-uuid>","text":"<verbatim original application>","verified":true}
```

Wait for `fir.application.result` with `ok: true`, then ask the officer to request diary generation again. A fresh preview still requires approval. The original narrative comes from the extracted application or explicitly verified user input. Full FIR text, summaries, and generated prose serve different purposes and cannot substitute for the application.

### Authorized API responses

[Seven complete WebSocket examples](voice-response-examples.json) use test data. Each array element represents one JSON frame.

- Confirmed generation, progress and locking return the service JSON in `workflow.result.result.api_response`. The following operation event carries the normalized result only. When generation finds an existing diary before confirmation, the single `diary_generated` event carries `api_response` directly.
- Reads use `tool_completed.result.api_response`. A progress scan across several diaries returns an array of responses in request order. Single responses are objects. Local database results, internal verification lookups and failed operations have no API payload.
- `api_response_source` is `downstream` for an original response or `verified_existing_diary` for a current diary record. On a duplicate, use the normalized identifiers for the original action. The current record may reflect subsequent changes.
- Use the normalized PDF fields and revision for display. Treat the API payload as sensitive data, keep it out of logs and model inputs, and render text safely. Credential and diagnostic fields are filtered. If the payload exceeds 2,000,000 UTF-8 bytes or cannot be safely serialized, `api_response_omitted` reports `too_large` or `invalid_response`. The HTTP client also enforces its own 2,000,000-byte limit before validation. An unverified write returns `WRITE_OUTCOME_UNKNOWN`.

### Results and follow-up actions

- Use `workflow.result.result` and the operation event `diary_generated`, `progress_added`, or `diary_locked` for the outcome. An action can produce both events. Render one completion per action and display the returned `case_id` and `diary_id`.
- Use `case_pdf_url` for **Open PDF**. It is the Diary service's authoritative PDF for the complete case, including all of its diaries. Use `diary_pdf_url` for **Open Individual Diary** and pair it with the exact `diary_id` in the result. Use both URLs verbatim. Each link is optional and can be available independently. Hide a link when its canonical URL is null or its status is `failed` or `outdated`. The voice result's `pdf_status` describes the individual PDF and `case_pdf_status` describes the cumulative PDF. Reused diaries can return `diary_reused: true`.
- Diary REST `GET /python/api/case/{case_id}/diaries` returns the cumulative `case_pdf_url` at the top level and an individual URL on each diary row. Individual details from `GET /python/api/diary/{diary_id}` have both canonical fields. Legacy list row `pdf_url` and `download_url` refer to the individual diary. On writes, the legacy `pdf_download_url` and `download_url` refer to the cumulative PDF. Voice keeps `latest_diary_url` as an alias for `diary_pdf_url` in workflow context.
- `workflow.result.result`, `diary_generated`, `progress_added`, and `diary_locked` carry the PDF snapshot. `tool_completed.result.diary` carries the latest-diary snapshot. Case selection can arrive in `tool_completed.result` for `select_case` or in `diary.pdf.context` when another tool selects a different case. Apply the case ID, diary ID, statuses, and links together. A newer snapshot replaces both links, including explicit nulls.
- The local dashboard reads `GET /voice-test/context/{conversation_id}` when its socket starts and after `session.recovered`. The endpoint rechecks the selected case and exact saved diary against the Diary service. Compare `pdf_revision` across snapshots. Ignore older revisions and duplicate WebSocket snapshots. A fresh context response can update the same revision after changes made outside voice. Discard an in-flight context response when a newer PDF snapshot has already arrived. PDF URL fields are sent through trusted application results and are removed from Gemini tool responses and application cues.
- If a case is ambiguous, render the `case_selection_required.cases` candidates and ask the officer to identify the case by voice. Latest diary is a read. Progress requires an existing owned case and at least one generated diary. For a locked diary, explain that the progress endpoint uses or creates the next applicable diary. The progress preview's `progress_target` is `next_diary` when the latest diary is locked and `date_appropriate_diary` otherwise. Preserve the officer's progress text and require approval. The backend submits to `POST /python/api/case/{case_id}/progress` and returns the actual affected diary ID and individual PDF URL. The Diary service selects the diary for the activity date and leaves locked diaries intact. Locking is a separate operation with a separate review.
- For `WRITE_OUTCOME_UNKNOWN` or a disconnect after approval, reconcile by reading the latest diary and conversation history before offering a retry. For `FIR_CHANGED` or expired confirmation, request a new preview.

## 5. Upload and verify evidence

Keep evidence picker state separate from FIR state. Maintain the evidence request ID, selected case, files, matching categories, and outcome independently of the active FIR document ID.

Example request with spoken defaults

```json
{
  "type": "evidence.upload.request",
  "upload_kind": "evidence",
  "request_id": "b55ce045-74b6-4da2-b60d-c90ef25ed730",
  "case_id": "aaaaaaaaaaaaaaaaaaaaaaaa",
  "conversation_id": "0123456789abcdef01234567",
  "method": "POST",
  "path": "/python/api/aaaaaaaaaaaaaaaaaaaaaaaa/evidence/upload",
  "file_field": "files",
  "category_field": "evidence_category",
  "description_field": "description",
  "description": "घटनास्थल के मुख्य द्वार की तस्वीर।",
  "evidence_category": "PHOTOGRAPH"
}
```

Submit the final edited description once for the entire batch. If the user cleared it, omit it or send an empty value. The verified batch status confirms evidence addition only. Claim a description was saved only when the service confirms its actual value.

1. When the officer asks to attach evidence, the assistant resolves the existing owned case. Render any `case_selection_required` candidates and wait for selection. Handle both `upload_required` with `upload_kind: "evidence"` and `evidence.upload.request`. Both events carry the same request. Validate the active conversation and case and open **one picker per request ID**. On first receipt, prefill an editable description and category from the nullable `description` and `evidence_category` fields. Preserve edits, including an empty description, on duplicate events and reconnects. Clear defaults for a new request. Pending requests expire after ten minutes. Supported categories are `PHOTOGRAPH`, `PDF_REPORT`, `DOCUMENT`, `VIDEO`, `AUDIO` and `OTHER`. The Diary service selects or creates the applicable diary for the upload.
2. After the officer selects files and presses **Upload evidence**, send an authenticated multipart POST to the configured **Diary service**, with the current `conversation_id` form field. Repeat `files` and `evidence_category` one time per file, in the same order. `description` is optional and limited to 2,000 characters. The service allows up to 10 files per batch, 50 MiB per file and 100 MiB total. Keep the same request ID for the attempt in the app. In the development dashboard the same-origin proxy forwards this multipart request to Diary.
3. Check that the HTTP response identifies the same `case_id` and `conversation_id`, and that `evidence` contains one `evidenceId` per submitted file. A structured HTTP 502 can mean the evidence was saved but PDF publication failed. When that response includes matching IDs, submit them for verification just as for a successful response. Send `{"type":"evidence.upload.completed","request_id":"<request-uuid>","evidence_ids":["<evidenceId>"]}` to Voice. Evidence IDs are distinct from OCR document UUIDs.
4. On file selection cancellation, send `{"type":"evidence.upload.failed","request_id":"<request-uuid>","reason":"cancelled"}`. Use `upload_error` for a definitive upload error. Use `outcome_unknown` when a submitted request is interrupted, times out, or has an ambiguous response. Check the evidence list and status before attempting another upload. Disable repeat submissions while the request is in flight. Diary deduplicates identical submitted batches.
5. Wait for `evidence.upload.status`. It carries the request and case IDs, `status`, `verified`, and a status `code`. A verified batch also carries `evidence_ids`, `count`, `categories`, `diary_id`, and the upload receipt's `pdf_status` when available. Only `status: "completed"` with `verified: true` confirms the new upload. Other states are `pending`, `cancelled`, `failed`, and `unverified`. The server checks both the owned case listing and the new batch receipt in conversation history. A newly verified event includes only one PDF link, top-level `pdf_download_url` for the complete updated case diary PDF (null when unavailable). The nested `diary` snapshot contains metadata without PDF links. Apply that snapshot to the active case using its `pdf_revision`. An upload can be verified when PDF publication failed. Replayed status events carry the stored verification outcome. Use the context endpoint for current links after reconnecting.

| Category | File extensions |
| --- | --- |
| `PHOTOGRAPH` | JPG, JPEG, PNG, WebP, HEIC, HEIF, BMP |
| `PDF_REPORT` | PDF |
| `DOCUMENT` | DOC, DOCX |
| `VIDEO` | MP4, MOV, AVI, MKV, WebM, M4V, 3GP |
| `AUDIO` | MP3, WAV, AAC, M4A, OGG, FLAC, AMR |
| `OTHER` | TXT |

Use authenticated `GET /python/api/case/{case_id}/evidence` for count and file references. Render `evidenceId`, `originalFilename`, `evidenceCategory`, `diaryId`, and the returned authorized `url`. Case evidence listing includes existing records and does not confirm a newly attempted batch. For spoken questions about the latest attempt, Gemini uses `get_evidence_upload_status`. For existing evidence it uses `get_case_evidence`. Reconnect with the same conversation ID to restore pending or terminal evidence state. Request IDs expire for new submissions after ten minutes.

## 6. Existing chat screens and release checks

Use `GET /python/chat/conversations` for the conversation list and `GET /python/chat/conversations/{id}/messages` for chronological Flutter turns. Use `?format=raw` for paginated raw messages and voice transcripts, and pass `cursor` from `next_cursor` when `has_more`. `history.saved` confirms a finalized transcript write. Reuse the same conversation ID when switching between chat and voice.

Before rolling out, verify these scenarios with an approved test account and test FIR.

- Connect, speak, hear assistant audio, interrupt playback, and reconnect to the same conversation.
- Upload a non-FIR and verify that document Q&A is available while FIR diary generation stays unavailable.
- Upload a verified FIR, confirm the preview shows the original application, and reject the first proposal. Verify no diary was created.
- Request generation again and approve. Verify the returned case ID, diary ID, and PDF link. Then test progress and locking as separate confirmed actions.
- Test missing narrative, missing required fields, write permission disabled, cancelled upload, and connection loss after approval. Confirm the UI gives the applicable next step.
- Reopen history and verify that finalized voice transcripts and diary workflow entries appear for the correct user and conversation.

## 7. WebSocket schema reference

Every JSON message is an object with a string `type`. Request fields are closed. Omit optional fields or use null where permitted. Control messages over 4,096 characters are accepted only for `message.send` and `fir.application.provide`. The JSON ceiling is 60,000 UTF-8 bytes. Keep the deployment transport cap at 65,536 bytes.

| Client type | Fields beyond `type` |
| --- | --- |
| `session.start` | Optional `conversation_id: string/null`, `request_id: string/null` (1–64 letters, digits, underscores or hyphens), `csrf_token: string/null` (max 1,024 characters), `language: "auto"/"en"/"hi"/"hinglish"/"bho"/"bn"`, `extended_events: bool` and legacy `fir_upload_expected: bool`. Defaults are null, `auto` and false respectively. |
| `message.send` | Required `text: string` (1–3,000 characters). Optional `text_attachment: string/null` (1–4,000 characters) and `image: object/null` with `mime_type: "image/jpeg"` and `data: string` (standard Base64, up to 54,616 characters, no data URL prefix). Text fields must contain non-whitespace and exclude NUL. |
| `ocr.attach` | Required `conversation_id: string` (24 hex characters), `document_ids: string[]` (0–5 UUIDs). |
| `microphone.mute`, `microphone.unmute`, `audio.stream_end`, `session.end`, `fir.upload.request` | None. |
| `upload_completed`, `upload_failed` | Required `document_id` UUID for completion or `reason: "unsupported_file"/"upload_error"/"cancelled"/"conversation_conflict"` for failure. |
| `conversation_conflict` | Equivalent standalone control for an FIR upload 409. Ignored after verification begins or when no FIR upload is pending. |
| `fir.application.provide` | Required `document_id` UUID, `text: string` (1–12,000 characters) and `verified: true`. The text limit applies to manually supplied application text. |
| `workflow.confirm`, `workflow.cancel` | Required `confirmation_id` UUID issued by the server. |
| `evidence.upload.completed` | Required `request_id` UUID and `evidence_ids: string[]` (1–10 entries, 1–128 characters each). |
| `evidence.upload.failed` | Required `request_id` UUID and `reason: "cancelled"/"upload_error"/"outcome_unknown"`. |
| `metrics.playback`, `metrics.interruption` | Optional telemetry controls. When sent, require `milliseconds: number` from 0 through 10,000. |
| `fir.simulate` | No fields. Available for legacy mock clients. |

| Server type | Fields beyond `type` |
| --- | --- |
| `session.started` | `session_id` and `conversation_id` strings, `chunk_ms`, `input_rate` and `output_rate` integers, `mock_tools`, `workflow_enabled`, `workflow_writes` and `workflow_writes_configured` booleans. |
| `session.reconnecting`, `session.ended` | None. `session.ended` requires extended events. |
| `session.recovered` | `resumed: bool` indicates use of the backend's Gemini resumption handle. |
| `state.changed` | `state: "listening"/"processing"/"speaking"/"interrupted"/"reconnecting"`. |
| `speech.started`, `speech.ended` | None. Extended events produced from provider activity or transcription when available. |
| `transcript.user`, `transcript.assistant` | `text: string`, `sequence_number: int`, `is_final: bool`, `interrupted: bool`. Typed user events add `input_kind: "text"`. |
| `assistant.audio_started`, `assistant.audio_complete`, `assistant.interrupted`, `assistant.reset` | `generation: int`. Interruption and reset advance the generation. Flush both application and device playback buffers. |
| `turn.completed` | `generation: int`, `interrupted: bool`. Requires extended events. |
| `history.saved` | `sequence_number: int` from MongoDB and `role: "user"/"assistant"`. Refresh history after close if needed. |
| `ocr.attached` | `conversation_id: string`, `documents: object[]` with string fields `document_id`, `filename`, `status` and `metadata_status`. Historical records may omit status details. |
| `workflow.changed` | `state: "NO_FIR"/"FIR_UPLOADED"/"DIARY_GENERATED"`, `document_id: string/null`, `case_id: string/null`. |
| `tool_started`, `tool_completed` | `tool: string`. Completion adds `ok: bool` and `code: string/null`, with optional `document_id: string` and `result: object` for applicable workflow tools. |
| `case_selection_required` | `cases: object[]`. Each candidate includes `id` and can include display metadata such as title and FIR number. Ask the user to choose by voice or typed message. |
| `upload_required`, `evidence.upload.request` | `upload_kind: "fir"/"evidence"`, `method: "POST"`, `path`, `conversation_id` and `file_field` strings. FIR uses only `upload_required` and adds `timeout_seconds`. Evidence uses both event names with one `request_id`, `case_id`, `category_field`, `description_field`, and nullable `description` and `evidence_category` defaults. |
| `upload_completed`, `ocr_processing`, `ocr_completed` | `document_id` plus available diagnostics `ocr_status`, `metadata_status`, `metadata_code`, `document_type`, `classification` and `diary_code` strings or null, `page_count: int/null`, `text_char_count: int`, `qna_ready` and `diary_eligible` booleans. Optional `missing_fields` and `invalid_fields` string arrays. `ocr_completed` also carries `status: string` and `ready: bool`. |
| `confirmation_required` | `confirmation_id: string`, `operation: "generate_case_diary"/"add_case_progress"/"lock_diary"`, `preview: object`, `expires_in_seconds: int`, and `verified_document_id: string` for generation. |
| `workflow.result` | `operation: string/null` and `result: object` containing `ok: bool`, optional `code: string` and operation-specific details. |
| `diary_generated`, `progress_added`, `diary_locked`, `diary.pdf.context` | Operation result or refreshed case/diary snapshot. See the canonical IDs, URL fields, statuses and revision rules in section 4. |
| `fir.application.result` | `ok: bool` and optional `code: string` and `document_id: string`. |
| `evidence.upload.status` | Evidence receipt described in section 5. |
| `error` | `code: string`, `message: string`, `retryable: bool`. |

### Error handling

- `INPUT_BUSY` keeps the socket open. Keep the typed draft, wait for `state.changed` to report `listening`, then let the user submit again. `INVALID_IMAGE` keeps the socket open and calls for a new JPEG. `INVALID_MESSAGE` and `INVALID_AUDIO` can close the socket. Validate payload sizes, types and PCM frame lengths locally.
- `OCR_ATTACH_UNAVAILABLE` means at least one reference failed verification. Refresh document IDs in the current conversation. `OCR_ATTACH_BUSY` and `OCR_ATTACH_TIMEOUT` permit retry. `OCR_ATTACH_DISABLED` requires real read tools and function calling. Use the previous verified selection until a new `ocr.attached` arrives.
- `INPUT_DROPPED` means the typed input was lost before the backend accepted it. `TEXT_RESPONSE_INTERRUPTED` means the question was accepted but the reply was interrupted. Reconcile with the transcript and history before resubmitting. On `session.reconnecting`, pause capture, flush playback, and clear unconfirmed write previews. Resume capture on `session.recovered`. If the socket closes, reconnect with the same conversation ID and rebind documents.
- Opening errors can arrive as an HTTP upgrade rejection or a WebSocket error event. Use the existing application auth refresh flow for expired JWTs. Correct Origin or CSRF configuration for browser policy errors. Normal close is 1000. Policy or validation failures use 1008, transient errors use 1013, and unexpected server errors use 1011. Use bounded reconnect backoff and obey `retryable`. A write with an ambiguous outcome requires reconciliation through the existing Diary and history reads before another approval.

## Source references

- [Voice control schemas](../backend/voice/schemas.py) and [WebSocket session handler](../backend/voice/routes.py)
- [OCR and diary orchestration](../backend/voice/workflow.py) and [dashboard reference client](../static/voice/dashboard.js)
- [Conversation history HTTP routes](../backend/history_routes.py)
