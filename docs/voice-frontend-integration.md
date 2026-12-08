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
  'language': 'hinglish', // auto, en, hi, hinglish
  'request_id': startRequestId, // optional, stable for retries of this start
}));
```

Wait for `session.started` before streaming microphone frames. Store its `conversation_id` as the active conversation and read `input_rate`, `output_rate`, `chunk_ms`, `workflow_enabled`, and `workflow_writes`. The last two flags are the source of truth for enabling workflow and write controls in this session. The app does not send an `allow_writes` field on the public socket.

- Capture mono signed PCM16 little-endian. Resample as needed and send binary frames of `input_rate * chunk_ms * 2 / 1000` bytes. With 16 kHz and 20 ms, each frame is 640 bytes. Use raw samples without WAV headers or Base64.
- Play incoming binary frames as mono PCM16 little-endian at `output_rate`, currently 24 kHz. Bound the playback queue and flush it on `assistant.interrupted`, `assistant.reset`, or disconnect. Use `assistant.audio_started` and `assistant.audio_complete` to track playback generations.
- Upsert `transcript.user` and `transcript.assistant` by `sequence_number` within a connection. Replace the existing caption with `text` and use `is_final` to mark it final. The socket accepts spoken input through audio frames.
- Send `microphone.mute` and `microphone.unmute` as JSON controls. Pause capture during `session.reconnecting` and resume after `session.recovered`. On a fresh socket, send the previous `conversation_id` in a new `session.start`. If startup failed before returning an ID, reuse the original `request_id` for that same start.
- To end the session, send `{"type":"session.end"}`, release audio resources, and let the server close the socket after its history flush. Clear socket-local previews on disconnect.

## 3. Upload a PDF and show OCR status

1. When the user asks to upload by voice, wait for `upload_required`. To start from an upload button, send `{"type":"fir.upload.request"}` and wait for the same event.
2. For `upload_kind: "fir"`, verify the emitted `conversation_id` matches the active session and that the request is for `POST /python/ocr/upload` with `file_field: "file"`. Select a PDF and send a multipart request to the configured OCR base. Include the authenticated user's access token for native or the browser cookie and CSRF pair.
3. Send the PDF as multipart field `file` and the active ID as form field `conversation_id`. Let the HTTP library generate the multipart boundary. Accept the response when `success: true`, the response conversation ID matches, and `document_id` is a UUID.
4. Send `{"type":"upload_completed","document_id":"<returned-uuid>"}` over the existing voice socket. On cancellation or failure, send `upload_failed` with `reason` set to `cancelled`, `unsupported_file`, or `upload_error`.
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
| `verified_document_id` | For generation, ensure it matches `preview.firDocument` and the current verified FIR. |
| `preview` | For generation, display the exact payload, including `application`, `conversation_id`, FIR fields, and the optional `caseNumber` and `summary`. Preserve the narrative's line breaks and allow scrolling. |

Enable **Approve** only with an active writable session, an unexpired proposal for the same conversation and verified FIR, and a complete generation preview. Require populated `firNumber`, `policeStation`, `district`, `fIRDate`, `complaintName`, `firDocument`, and `application`. Optional `caseNumber` and `summary` can be null. Use only the server's proposal text in the review and send only the confirmation ID when the user acts.

```json
{"type":"workflow.confirm","confirmation_id":"<server-issued-id>"}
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

1. When the officer asks to attach evidence, the assistant resolves the existing owned case. Render any `case_selection_required` candidates and wait for selection. The server then sends `upload_required` with `upload_kind: "evidence"`, `request_id` (UUID), `case_id`, `conversation_id`, `method: "POST"`, `path: "/python/api/{case_id}/evidence/upload"`, `file_field: "files"`, `category_field: "evidence_category"`, and `description_field: "description"`. The Diary service selects or creates the applicable diary for the upload.
2. After the officer selects files and presses **Upload evidence**, send an authenticated multipart POST to the configured **Diary service**, with the current `conversation_id` form field. Repeat `files` and `evidence_category` one time per file, in the same order. `description` is optional and limited to 2,000 characters. The service allows up to 10 files per batch, 50 MiB per file and 100 MiB total. Keep the same request ID for the attempt in the app. In the development dashboard the same-origin proxy forwards this multipart request to Diary.
3. Check that the HTTP response identifies the same `case_id` and `conversation_id`, and that `evidence` contains one `evidenceId` per submitted file. A structured HTTP 502 can mean the evidence was saved but PDF publication failed. When that response includes matching IDs, submit them for verification just as for a successful response. Send `{"type":"evidence.upload.completed","request_id":"<request-uuid>","evidence_ids":["<evidenceId>"]}` to Voice. Evidence IDs are distinct from OCR document UUIDs.
4. On file selection cancellation, send `{"type":"evidence.upload.failed","request_id":"<request-uuid>","reason":"cancelled"}`. Use `upload_error` for a definitive upload error. Use `outcome_unknown` when a submitted request is interrupted, times out, or has an ambiguous response. Check the evidence list and status before attempting another upload. Disable repeat submissions while the request is in flight. Diary deduplicates identical submitted batches.
5. Wait for `evidence.upload.status`. It carries the request and case IDs, `status`, `verified`, and a status `code`. A verified batch also carries `evidence_ids`, `count`, `categories`, `diary_id`, and the upload receipt's `pdf_status` when available. Only `status: "completed"` with `verified: true` confirms the new upload. Other states are `pending`, `cancelled`, `failed`, and `unverified`. The server checks both the owned case listing and the new batch receipt in conversation history. A newly verified event includes the refreshed canonical URLs and a nested `diary` snapshot. Apply that snapshot to the active case using its `pdf_revision`. An upload can be verified when PDF publication failed. Replayed status events carry the stored verification outcome. Use the context endpoint for current links after reconnecting.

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

## Source references

- [Voice control schemas](../backend/voice/schemas.py) and [WebSocket session handler](../backend/voice/routes.py)
- [OCR and diary orchestration](../backend/voice/workflow.py) and [dashboard reference client](../static/voice/dashboard.js)
- [Conversation history HTTP routes](../backend/history_routes.py)
