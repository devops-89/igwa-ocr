'use strict';

const el = id => document.getElementById(id);
const put = (id, value = '') => { el(id).textContent = value; };
const base = '/voice-test';
const uuid = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
const objectId = /^[0-9a-f]{24}$/i;
let session;
let logs = [];
let renderPending = false;
let conversationCursor;
let messageCursor;
let historyRequest;
let messageRequest;

const safeMessages = {
  INVALID_INITIALIZATION: 'The dashboard initialization was rejected.',
  MOCK_TOOLS_ENABLED: 'Mock tools are enabled.',
  invalid_token: 'The access token is invalid.',
  token_expired: 'The access token has expired.',
  token_revoked: 'The access token has been revoked.',
  auth_unavailable: 'Authentication is temporarily unavailable.',
  untrusted_origin: 'The origin is not allowed.',
  MISSING_API_KEY: 'Gemini Live is not configured.',
  SESSION_INIT_TIMEOUT: 'Voice initialization timed out.',
  OCR_PENDING: 'OCR verification timed out.',
  OCR_TIMEOUT: 'OCR verification timed out.',
  FIR_UPLOAD_TIMEOUT: 'The FIR upload request expired.',
  CANCELLED: 'FIR upload cancelled.',
  UPLOAD_ERROR: 'The FIR upload failed.',
  OCR_FAILED: 'OCR extraction failed.',
  unsupported_file: 'Select a valid PDF file.',
  invalid_ocr_upload: 'OCR did not confirm the upload in this conversation.',
  document_not_ready: 'Verified OCR is unavailable.',
  upstream_http_error: 'The upstream service rejected the request.',
  service_unavailable: 'The service did not complete the request.',
  NETWORK_ERROR: 'The network request failed.',
  SOCKET_CLOSED: 'The voice socket closed.',
  AUDIO_ERROR: 'Browser audio could not start or continue.',
};
const safeIdentifier = (value, pattern) => typeof value === 'string' && pattern.test(value) ? value : undefined;
const safeName = value => safeIdentifier(value, /^[a-z][a-z0-9._-]{0,59}$/i);

function log(direction, type, event = {}, s = session) {
  const payload = event.result || event;
  const code = safeName(payload.code);
  logs.push({
    timestamp: new Date().toISOString(), direction, event: safeName(type) || 'unknown',
    tool: safeName(event.tool || event.operation), status: typeof payload.ok === 'boolean'
      ? (payload.ok ? 'ok' : 'failed') : safeName(event.status),
    http_status: Number.isInteger(event.http_status) ? event.http_status : undefined,
    duration_ms: Number.isFinite(event.duration_ms) ? Math.round(event.duration_ms) : undefined,
    conversation_id: safeIdentifier(event.conversation_id || s?.id, objectId),
    document_id: safeIdentifier(payload.document_id || s?.documentId, uuid),
    case_id: safeIdentifier(payload.case_id || s?.caseId, objectId),
    diary_id: safeIdentifier(payload.diary_id || s?.diaryId, objectId),
    pdf_url_hash: safeIdentifier(payload.diary?.pdf_url_hash || payload.pdf_url_hash, /^[0-9a-f]{64}$/),
    dashboard_pdf_hash: safeIdentifier(event.dashboard_pdf_hash, /^[0-9a-f]{64}$/),
    error_code: code,
    error_message: code && (safeMessages[code] || 'The operation reported a status code.'),
  });
  if (logs.length > 600) logs.shift();
  renderLogs();
}

function renderLogs() {
  if (renderPending) return;
  renderPending = true;
  requestAnimationFrame(() => {
    renderPending = false;
    const consoleView = el('console');
    const follow = consoleView.scrollHeight - consoleView.scrollTop - consoleView.clientHeight < 48;
    const filter = el('filter').value.toLowerCase();
    consoleView.textContent = logs.map(row => JSON.stringify(row)).filter(line => line.toLowerCase().includes(filter)).join('\n');
    if (follow) consoleView.scrollTop = consoleView.scrollHeight;
  });
}

el('filter').oninput = renderLogs;
el('clear').onclick = () => { logs = []; renderLogs(); };
el('export').onclick = () => {
  const href = URL.createObjectURL(new Blob([JSON.stringify(logs, null, 2)], { type: 'application/json' }));
  const link = document.createElement('a');
  link.href = href;
  link.download = 'igwa-voice-events.json';
  link.click();
  setTimeout(() => URL.revokeObjectURL(href), 1000);
};

async function request(name, path, { token, ...options } = {}, s = session) {
  const start = performance.now();
  let httpStatus;
  try {
    const headers = { ...options.headers };
    if (token) headers.Authorization = 'Bearer ' + token;
    const response = await fetch(base + path, { ...options, headers, cache: 'no-store', credentials: 'omit' });
    httpStatus = response.status;
    const data = await response.json();
    if (!response.ok) {
      throw Object.assign(new Error(data.message || 'The service rejected the request.'), { code: data.code });
    }
    log('HTTP', name, { http_status: httpStatus, duration_ms: performance.now() - start, ok: true }, s);
    return data;
  } catch (error) {
    if (error.name !== 'AbortError') {
      log('HTTP', name, { http_status: httpStatus, code: error.code || 'NETWORK_ERROR',
        duration_ms: performance.now() - start, ok: false }, s);
    }
    throw error;
  }
}

function send(s, type, fields = {}) {
  if (s.socket.readyState !== WebSocket.OPEN) return false;
  s.socket.send(JSON.stringify({ type, ...fields }));
  log('client → server', type, fields, s);
  return true;
}

function controls() {
  const s = session;
  const ready = s?.ready && !s.ending;
  el('token').readOnly = Boolean(s);
  for (const id of ['conversation', 'language', 'writes', 'connect']) el(id).disabled = Boolean(s);
  el('disconnect').disabled = !s || s.ending;
  el('new').disabled = Boolean(s?.ending);
  el('mic-start').disabled = !ready || Boolean(s?.stream || s?.askingMic);
  el('mic-stop').disabled = !s?.stream;
  el('mic-mute').disabled = !ready || !s?.stream;
  el('mic-mute').textContent = s?.muted ? 'Unmute microphone' : 'Mute microphone';
  el('mic-mute').setAttribute('aria-pressed', String(Boolean(s?.muted)));
  el('speaker').disabled = !ready;
  el('speaker').textContent = s?.speakerMuted ? 'Unmute speaker' : 'Mute speaker';
  el('speaker').setAttribute('aria-pressed', String(Boolean(s?.speakerMuted)));
  const busy = Boolean(s?.uploadRequested === true || s?.uploading || s?.pendingDocument);
  el('file').disabled = Boolean(s?.uploading || s?.pendingDocument);
  el('upload').disabled = !ready || !s?.workflow || !el('file').files.length
    || Boolean(s.uploadRequested === true || s.uploading || s.pendingDocument);
  el('upload-progress').hidden = !busy;
  evidenceControls();
  el('cancel-upload').disabled = !s?.id || s.ending || !(s.uploadRequested || s.uploading || s.pendingDocument);
  if (s?.confirmation) reviewControls(s);
  el('history-connect').disabled = !el('history-select').value || Boolean(s?.ending);
}

async function audio(s) {
  if (!s.audio) {
    if (!window.AudioWorkletNode || !window.AudioContext) throw new Error('Use a browser with AudioWorklet support.');
    s.context = new AudioContext({ latencyHint: 'interactive' });
    s.context.resume().catch(() => {});
    const context = s.context;
    s.audio = Promise.all(['capture', 'playback'].map(name =>
      context.audioWorklet.addModule(base + '/assets/audio-' + name + '-worklet.js')));
    // The session may close before receiving an audio format.
    s.audio.catch(() => {});
  }
  await s.audio;
}

async function player(s) {
  await audio(s);
  if (session !== s || s.ending || s.player) return;
  const context = s.context;
  s.player = new AudioWorkletNode(context, 'igwa-playback', {
    numberOfInputs: 0, outputChannelCount: [1], processorOptions: { outputRate: s.format.output_rate },
  });
  s.gain = context.createGain();
  s.gain.gain.value = s.speakerMuted ? 0 : 1;
  s.player.connect(s.gain).connect(context.destination);
  s.player.onprocessorerror = () => {
    s.player.disconnect();
    s.player = null;
    s.posted = 0;
    audioError('The speaker audio processor stopped. Use the speaker button to resume.');
  };
  s.player.port.onmessage = ({ data }) => {
    if (session !== s) return;
    if (data.type === 'ack') s.posted = Math.max(0, s.posted - 1);
    if (data.type === 'meter' && data.generation === s.generation && s.voiceState === 'speaking') {
      meter(s.speakerMuted ? 0 : data.rms);
    }
  };
  resetAudio(s, s.generation);
}

function meter(rms) {
  el('level').value = Math.min(1, rms * 4);
}

function resetAudio(s, generation = s.generation) {
  s.generation = generation;
  s.player?.port.postMessage({ type: 'reset', generation });
  meter(0);
}

function audioError(message) {
  put('audio-error', message);
  log('browser', 'audio.error', { code: 'AUDIO_ERROR' });
}

function syncCapture(s) {
  s.capture?.port.postMessage({ active: s.ready && !s.muted && !s.ending });
}

function stopMic(s, notify = true) {
  s.capture?.disconnect();
  s.source?.disconnect();
  s.stream?.getTracks().forEach(track => track.stop());
  s.capture = s.source = s.stream = null;
  s.muted = false;
  if (notify && s.ready) send(s, 'microphone.mute');
  meter(0);
  controls();
}

el('mic-start').onclick = async () => {
  const s = session;
  if (!s?.ready || s.askingMic) return;
  s.askingMic = true;
  put('audio-error');
  controls();
  try {
    if (!navigator.mediaDevices?.getUserMedia) throw new Error('The microphone requires a secure browser context.');
    const setup = audio(s);
    await s.context.resume();
    await setup;
    if (session !== s || s.ending) return;
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
    });
    if (session !== s || s.ending) {
      stream.getTracks().forEach(track => track.stop());
      return;
    }
    s.stream = stream;
    s.capture = new AudioWorkletNode(s.context, 'igwa-capture', {
      outputChannelCount: [1], processorOptions: { inputRate: s.format.input_rate, chunkMs: s.format.chunk_ms },
    });
    s.source = s.context.createMediaStreamSource(stream);
    s.source.connect(s.capture).connect(s.context.destination);
    s.capture.onprocessorerror = () => {
      stopMic(s);
      audioError('The microphone audio processor stopped.');
    };
    for (const track of stream.getTracks()) track.onended = () => {
      if (s.stream !== stream) return;
      stopMic(s);
      audioError('The microphone was disconnected.');
    };
    const capture = s.capture;
    capture.port.onmessage = ({ data }) => {
      capture.port.postMessage('ack');
      if (session !== s || s.capture !== capture || !s.ready || s.muted || s.ending) return;
      if (s.voiceState !== 'speaking') meter(data.rms);
      if (s.socket.readyState === WebSocket.OPEN && s.socket.bufferedAmount < s.format.input_rate * .32) {
        s.socket.send(data.buffer);
      }
    };
    if (s.ready) send(s, 'microphone.unmute');
    syncCapture(s);
  } catch (error) {
    if (session !== s || s.ending) return;
    stopMic(s, false);
    const messages = { NotAllowedError: 'Allow microphone access in your browser or Windows settings.',
      NotFoundError: 'No microphone was found.', NotReadableError: 'The microphone is unavailable.' };
    audioError(messages[error.name] || 'The microphone could not start.');
  } finally {
    s.askingMic = false;
    controls();
  }
};
el('mic-stop').onclick = () => stopMic(session);
el('mic-mute').onclick = () => {
  const s = session;
  s.muted = !s.muted;
  send(s, s.muted ? 'microphone.mute' : 'microphone.unmute');
  syncCapture(s);
  meter(0);
  controls();
};
el('speaker').onclick = async () => {
  const s = session;
  try {
    const setup = audio(s);
    const suspended = s.context.state !== 'running';
    await s.context.resume();
    await setup;
    await player(s);
    if (session !== s || s.ending) return;
    s.speakerMuted = suspended ? false : !s.speakerMuted;
    s.gain.gain.value = s.speakerMuted ? 0 : 1;
    controls();
  } catch {
    if (session === s && !s.ending) audioError('The browser could not start speaker playback.');
  }
};

function addMessage(container, role, text, existing) {
  const item = existing || document.createElement('li');
  const heading = document.createElement('strong');
  heading.textContent = role;
  item.replaceChildren(heading, document.createTextNode(text));
  if (!existing) container.append(item);
  return item;
}

function transcript(s, event) {
  const list = el('transcript');
  const follow = list.scrollHeight - list.scrollTop - list.clientHeight < 48;
  const role = event.type === 'transcript.user' ? 'You' : 'Assistant';
  const key = event.sequence_number;
  const existing = s.messages.get(key);
  const item = addMessage(list, role + (event.is_final ? '' : ' · live')
    + (event.interrupted ? ' · interrupted' : ''), event.text, existing);
  if (!existing) {
    const next = [...s.messages.keys()].filter(sequence => sequence > key).sort((a, b) => a - b)[0];
    if (next !== undefined) list.insertBefore(item, s.messages.get(next));
    s.messages.set(key, item);
    if (s.messages.size > 250) {
      const first = Math.min(...s.messages.keys());
      s.messages.get(first).remove();
      s.messages.delete(first);
    }
  }
  if (follow) list.scrollTop = list.scrollHeight;
}

function showOcr(s, status, event = {}) {
  put('ocr-status', status);
  put('document-id', s.documentId || '—');
  put('page-count', event.page_count ?? '—');
  put('char-count', event.text_char_count ?? '—');
  describeOcr(event);
  put('ocr-text');
  put('ocr-metadata');
}

function describeOcr(event) {
  const labels = { FIR: 'Verified FIR', NON_FIR: 'Non-FIR', UNCLEAR: 'FIR status unclear' };
  const reasons = {
    NON_FIR_DOCUMENT: 'A verified FIR is required for diary generation.',
    FIR_CLASSIFICATION_UNCLEAR: 'FIR status is unclear. Upload the original FIR for diary generation.',
    OCR_METADATA_UNAVAILABLE: 'Structured metadata is unavailable.',
    FIR_METADATA_REQUIRED: 'Required FIR fields are missing.',
    FIR_METADATA_INVALID: 'A required FIR field is invalid.',
    FIR_APPLICATION_REQUIRED: 'Provide the verified original complaint/application.',
    OCR_PENDING: 'Verification pending.',
    OCR_FAILED: 'OCR did not produce readable text.',
  };
  put('ocr-extraction', event.ocr_status || '—');
  put('ocr-structured', event.metadata_status || '—');
  put('ocr-classification', [event.document_type, labels[event.classification]].filter(Boolean).join(' · ') || '—');
  put('ocr-qna', event.qna_ready === undefined ? '—' : event.qna_ready ? 'Available' : 'Unavailable');
  const fields = event.missing_fields || event.invalid_fields || [];
  const reason = reasons[event.diary_code];
  put('ocr-diary', event.diary_eligible ? 'Eligible · approval required' :
    reason ? reason + (fields.length ? ' ' + fields.join(', ') : '') : '—');
}

function clearApplicationEntry() {
  el('application-entry').hidden = true;
  el('application-text').value = '';
  el('application-verified').checked = false;
  el('save-application').disabled = true;
  put('application-status');
}

function offerApplication(s, documentId) {
  if (s.writes && uuid.test(documentId) && (!s.documentId || s.documentId === documentId)
      && s.applicationDocument !== documentId) {
    s.applicationTarget = documentId;
    el('application-entry').hidden = false;
  }
}

function applicationControls() {
  el('save-application').disabled = !session?.writes || !session.ready || !session.applicationTarget
    || !el('application-verified').checked || !el('application-text').value.trim();
}

el('application-text').oninput = el('application-verified').onchange = applicationControls;
el('save-application').onclick = () => {
  applicationControls();
  if (el('save-application').disabled) return;
  const text = el('application-text').value;
  const fields = { document_id: session.applicationTarget, text, verified: true };
  if (new TextEncoder().encode(JSON.stringify({ type: 'fir.application.provide', ...fields })).length > 60000) {
    put('application-status', 'The application is too long for manual entry. Upload a PDF containing the original application.');
    return;
  }
  if (send(session, 'fir.application.provide', fields)) {
    el('save-application').disabled = true;
    put('application-status', 'Verifying the selected FIR…');
  }
};

async function ocrDetails(s, id) {
  const revision = s.ocrDetailsRevision = (s.ocrDetailsRevision || 0) + 1;
  try {
    const data = await request('ocr.document', '/ocr/' + s.id + '/' + id,
      { token: s.token, signal: s.abort.signal }, s);
    if (session !== s || s.ending || s.verifiedDocument !== id || s.ocrDetailsRevision !== revision) return;
    describeOcr(data);
    if (data.diary_code === 'FIR_APPLICATION_REQUIRED') offerApplication(s, id);
    put('ocr-status', 'Document ready for questions.');
    put('page-count', data.page_count);
    put('char-count', [...data.text].length);
    put('ocr-text', data.text);
    put('ocr-metadata', JSON.stringify(data.metadata, null, 2));
    if (s.confirmation) reviewControls(s);
  } catch (error) {
    if (session === s && !s.ending && s.verifiedDocument === id && s.ocrDetailsRevision === revision) {
      put('ocr-text', 'Verified OCR details could not be loaded. ' + error.message);
    }
  }
}

function resetUpload(s, status) {
  clearTimeout(s.uploadTimer);
  s.uploadAbort?.abort();
  s.uploadAbort = null;
  s.uploadRequested = s.uploading = s.pendingDocument = null;
  s.verifiedDocument = s.documentId = null;
  s.applicationTarget = null;
  clearApplicationEntry();
  s.uploadRevision++;
  showOcr(s, status);
  controls();
}

function cancelUpload(s) {
  if (!s || s.ending || !(s.uploadRequested || s.uploading || s.pendingDocument)) return;
  send(s, 'upload_failed', { reason: 'cancelled' });
  resetUpload(s, 'FIR upload cancelled.');
}

function requestUpload(s) {
  if (!s?.ready || !s.workflow || s.ending || s.uploadRequested || s.uploading || s.pendingDocument) return;
  if (!el('file').files.length) return;
  resetUpload(s, 'Requesting an FIR upload…');
  if (!send(s, 'fir.upload.request')) return;
  s.uploadRequested = true;
  s.uploadTimer = setTimeout(() => {
    if (session !== s || s.ending || s.uploadRequested !== true) return;
    send(s, 'upload_failed', { reason: 'cancelled' });
    resetUpload(s, 'The voice server did not accept the upload request.');
  }, 15000);
  controls();
}

function maybeAutoUpload() {
  const s = session;
  if (!el('auto-upload').checked || !el('file').files.length || !s?.ready || s.ending) return;
  if (typeof s.uploadRequested === 'object' && s.uploadRequested) startUpload(s);
  else if (s.lastFile !== el('file').files[0]) requestUpload(s);
}

async function startUpload(s) {
  const event = s.uploadRequested;
  const file = el('file').files[0];
  if (!event || event === true || !file || !s.ready || s.ending || s.uploading) return;
  if (!file.name.toLowerCase().endsWith('.pdf') || file.size > 20 * 1024 * 1024 || !file.size) {
    send(s, 'upload_failed', { reason: 'unsupported_file' });
    resetUpload(s, 'Select a non-empty PDF up to 20 MiB.');
    return;
  }
  s.uploadRequested = null;
  s.uploading = true;
  const upload = s.uploadAbort = new AbortController();
  s.lastFile = file;
  showOcr(s, 'Uploading PDF and running OCR…');
  controls();
  try {
    const data = await request('ocr.upload', '/ocr/' + s.id, {
      token: s.token, signal: upload.signal, method: 'POST', body: file,
      headers: { 'Content-Type': 'application/pdf', 'X-PDF-Name': encodeURIComponent(file.name) },
    }, s);
    if (session !== s || s.ending || s.uploadAbort !== upload) return;
    s.uploading = false;
    s.documentId = s.pendingDocument = data.document_id;
    showOcr(s, 'Upload accepted. Verifying OCR…');
    send(s, 'upload_completed', { document_id: data.document_id });
    s.uploadTimer = setTimeout(() => {
      if (session !== s || s.ending || s.pendingDocument !== data.document_id) return;
      // The server may still be processing the document. Do not start a second upload.
      showOcr(s, 'Verification has exceeded its expected duration. Wait for the server outcome or reconnect.');
    }, 1000 * (2 * event.timeout_seconds + 15));
    controls();
  } catch (error) {
    if (session !== s || s.ending || s.uploadAbort !== upload) return;
    if (error.code === 'conversation_conflict') {
      s.lastFile = null;
      el('file').value = '';
      put('file-info', 'Choose a PDF up to 20 MiB.');
      send(s, 'upload_failed', { reason: 'conversation_conflict' });
    } else {
      send(s, 'upload_failed', { reason: 'upload_error' });
    }
    resetUpload(s, 'Upload failed. ' + error.message);
  }
}

el('file').onchange = () => {
  const file = el('file').files[0];
  put('file-info', file ? file.name + ' · ' + new Intl.NumberFormat().format(file.size) + ' bytes' : 'Choose a PDF up to 20 MiB.');
  controls();
  maybeAutoUpload();
};
el('file').addEventListener('cancel', () => {
  if (!el('file').files.length && session?.uploadRequested) cancelUpload(session);
});
el('cancel-upload').onclick = () => cancelUpload(session);
el('auto-upload').onchange = maybeAutoUpload;
el('upload').onclick = () => {
  const s = session;
  if (s?.uploadRequested && s.uploadRequested !== true) startUpload(s);
  else requestUpload(s);
};

const evidenceTypes = {
  PHOTOGRAPH: '.jpg,.jpeg,.png,.webp,.heic,.heif,.bmp', PDF_REPORT: '.pdf',
  DOCUMENT: '.doc,.docx', VIDEO: '.mp4,.mov,.avi,.mkv,.webm,.m4v,.3gp',
  AUDIO: '.mp3,.wav,.aac,.m4a,.ogg,.flac,.amr', OTHER: '.txt',
};

function evidenceControls() {
  const s = session;
  const pending = s?.evidence?.status === 'pending';
  const busy = Boolean(s?.evidenceOperation);
  el('evidence-files').disabled = !s?.ready || !s.writes || !pending || busy;
  el('evidence-description').disabled = el('evidence-files').disabled;
  el('evidence-category').disabled = el('evidence-files').disabled;
  el('evidence-send').disabled = el('evidence-files').disabled || !el('evidence-files').files?.length;
  el('evidence-cancel').disabled = !s?.ready || !s.writes || !pending;
  el('evidence-refresh').disabled = !s?.ready || !(s.evidence?.case_id || s.caseId);
  el('evidence-progress').hidden = !busy;
}

function evidenceDefaults(update = {}) {
  const category = Object.hasOwn(evidenceTypes, update.evidence_category) ? update.evidence_category : 'PHOTOGRAPH';
  el('evidence-category').value = category;
  el('evidence-files').accept = evidenceTypes[category];
  el('evidence-description').value = typeof update.description === 'string' ? update.description : '';
}

function evidenceState(s, update) {
  if (!update?.request_id) return;
  const previous = s.evidence;
  if (previous?.request_id !== update.request_id) {
    s.evidenceOperation?.abort();
    s.evidenceOperation = null;
    el('evidence-files').value = '';
    evidenceDefaults(update);
    el('evidence-list').replaceChildren();
    put('evidence-count', '—');
  }
  s.evidence = update;
  put('evidence-case', update.case_id || '—');
  const status = {
    pending: 'Choose evidence files and select Upload evidence.',
    completed: (update.count || 0) + ' evidence file(s) verified'
      + (update.pdf_status === 'failed' ? ' ? PDF publishing failed' : ''),
    cancelled: 'Evidence upload cancelled.',
    failed: 'Evidence upload failed. Check the file type and category.',
    unverified: 'Evidence outcome is unverified. Check the case evidence list before retrying.',
  };
  put('evidence-status', status[update.status] || 'Evidence status unavailable.');
  evidenceControls();
}

async function refreshEvidence(s = session) {
  const caseId = s?.evidence?.case_id || s?.caseId;
  if (!s || !objectId.test(caseId)) return;
  const version = s.evidenceListVersion = (s.evidenceListVersion || 0) + 1;
  try {
    const result = await request('evidence.list', '/evidence/' + s.id + '/' + caseId,
      { token: s.token, signal: s.abort.signal }, s);
    if (session !== s || s.ending || version !== s.evidenceListVersion
        || (s.evidence?.case_id || s.caseId) !== caseId || result.case_id !== caseId) return;
    const list = el('evidence-list');
    list.replaceChildren();
    put('evidence-case', caseId);
    put('evidence-count', result.count);
    for (const row of result.evidence) {
      const item = document.createElement('li');
      item.textContent = [row.originalFilename, row.evidenceCategory, row.evidenceId].filter(Boolean).join(' ? ');
      try {
        const url = new URL(row.url);
        if (url.protocol === 'https:' && !url.username && !url.password && !url.hash) {
          const link = document.createElement('a');
          link.textContent = 'Open file';
          link.href = row.url;
          link.target = '_blank';
          link.rel = 'noopener noreferrer';
          item.append(' ? ', link);
        }
      } catch { /* No validated file reference. */ }
      list.append(item);
    }
  } catch {
    if (session === s && !s.ending && version === s.evidenceListVersion) put('evidence-count', 'Unavailable');
  }
}

async function uploadEvidence() {
  const s = session;
  const state = s?.evidence;
  const files = [...el('evidence-files').files];
  if (!s?.ready || !s.writes || state?.status !== 'pending' || s.evidenceOperation || files.length === 0) return;
  if (files.length > 10 || files.some(file => file.size > 50 * 1024 * 1024)
      || files.reduce((size, file) => size + file.size, 0) > 100 * 1024 * 1024) {
    put('evidence-status', 'Select up to 10 files, 50 MiB each and 100 MiB total.');
    return;
  }
  const operation = s.evidenceOperation = new AbortController();
  const body = new FormData();
  for (const file of files) {
    body.append('files', file, file.name);
    body.append('evidence_category', el('evidence-category').value);
  }
  body.append('description', el('evidence-description').value);
  body.append('conversation_id', s.id);
  put('evidence-status', 'Uploading evidence?');
  evidenceControls();
  let verifying = false;
  try {
    const response = await fetch(base + '/evidence/' + s.id + '/' + state.case_id + '/' + state.request_id, {
      method: 'POST', headers: { Authorization: 'Bearer ' + s.token }, body,
      cache: 'no-store', credentials: 'omit', signal: operation.signal,
    });
    const data = await response.json();
    log('HTTP', 'evidence.upload', { http_status: response.status, case_id: state.case_id }, s);
    if (session !== s || s.evidenceOperation !== operation) return;
    const ids = data.evidence?.map(row => row.evidenceId) || [];
    if ((response.ok || response.status === 502) && data.conversation_id === s.id && data.case_id === state.case_id
        && ids.length === files.length && ids.every(id => typeof id === 'string' && id.length <= 128)) {
      verifying = send(s, 'evidence.upload.completed', { request_id: state.request_id, evidence_ids: ids });
      if (verifying) put('evidence-status', 'Verifying with the Diary service?');
    } else {
      const reason = response.status >= 500 || response.status === 409 ? 'outcome_unknown' : 'upload_error';
      send(s, 'evidence.upload.failed', { request_id: state.request_id, reason });
      evidenceState(s, { ...state, status: reason === 'upload_error' ? 'failed' : 'unverified' });
    }
  } catch {
    if (session === s && s.evidenceOperation === operation) {
      send(s, 'evidence.upload.failed', { request_id: state.request_id, reason: 'outcome_unknown' });
      evidenceState(s, { ...state, status: 'unverified' });
    }
  } finally {
    if (!verifying && s.evidenceOperation === operation) s.evidenceOperation = null;
    if (session === s) evidenceControls();
  }
}

el('evidence-files').onchange = evidenceControls;
el('evidence-category').onchange = () => { el('evidence-files').accept = evidenceTypes[el('evidence-category').value]; };
el('evidence-files').accept = evidenceTypes.PHOTOGRAPH;
el('evidence-send').onclick = uploadEvidence;
el('evidence-refresh').onclick = () => refreshEvidence();
el('evidence-cancel').onclick = () => {
  const s = session;
  if (!s?.writes || s.evidence?.status !== 'pending') return;
  const reason = s.evidenceOperation ? 'outcome_unknown' : 'cancelled';
  s.evidenceOperation?.abort();
  s.evidenceOperation = null;
  send(s, 'evidence.upload.failed', { request_id: s.evidence.request_id, reason });
  evidenceState(s, { ...s.evidence, status: reason === 'cancelled' ? 'cancelled' : 'unverified' });
};

function validatedPdfUrl(value) {
  if (typeof value !== 'string' || value.length > 2048 || /[\s\u0000-\u0020\u007f\\]/.test(value)
      || !/^https:\/\/[^/?#@]+(?:[/?#]|$)/i.test(value)) return undefined;
  try {
    const url = new URL(value);
    if (url.protocol === 'https:' && url.hostname && !url.username && !url.password) return value;
  } catch { /* Invalid links are unavailable. */ }
  return undefined;
}

function traceDiaryPdf(s, address, expectedHash) {
  if (!address || !globalThis.crypto?.subtle) return;
  const ids = { case_id: s.caseId, diary_id: s.diaryId };
  crypto.subtle.digest('SHA-256', new TextEncoder().encode(address)).then(value => {
    const hash = Array.from(new Uint8Array(value), byte => byte.toString(16).padStart(2, '0')).join('');
    log('browser', 'diary.pdf.rendered', { ...ids, pdf_url_hash: expectedHash, dashboard_pdf_hash: hash }, s);
  }).catch(() => {});
}

function diary(s, result) {
  const row = result.diary || result;
  const caseId = row.case_id ?? result.case_id ?? null;
  const diaryId = row.diary_id ?? null;
  const matches = (!result.diary || ((!result.case_id || result.case_id === caseId)
    && (!result.diary_id || result.diary_id === diaryId))) && Boolean(caseId && diaryId);
  const status = matches ? row.pdf_status ?? null : null;
  // A present canonical field (including null) wins. Write aliases for the
  // cumulative case PDF must never appear under the individual diary link.
  let address;
  if (matches && status !== 'failed' && status !== 'outdated') {
    if (Object.hasOwn(row, 'diary_pdf_url')) address = validatedPdfUrl(row.diary_pdf_url);
    else if (Object.hasOwn(row, 'latest_diary_url')) address = validatedPdfUrl(row.latest_diary_url);
    else address = validatedPdfUrl(row.pdf_url) || (result.diary && validatedPdfUrl(row.download_url));
  }
  const caseStatus = row.case_pdf_status ?? result.case_pdf_status ?? null;
  const caseAddress = caseId && (!result.case_id || result.case_id === caseId)
    && !['failed', 'outdated'].includes(caseStatus)
    ? validatedPdfUrl(Object.hasOwn(row, 'case_pdf_url') ? row.case_pdf_url : result.case_pdf_url)
    : undefined;
  Object.assign(s, {
    caseId, diaryId: matches ? diaryId : null, pdfStatus: status === 'current' && !address ? 'outdated' : status,
    diaryStatus: matches ? row.diary_status || row.status || (row.is_locked === true ? 'LOCKED' : null) : null,
    pdfUrl: caseAddress,
  });
  put('case-id', s.caseId || '?');
  put('diary-id', s.diaryId || '?');
  put('diary-status', s.diaryStatus || '?');
  put('pdf-status', caseStatus || (caseAddress ? 'Available' : '—'));
  for (const [id, url] of [['pdf', caseAddress], ['individual-pdf', address]]) {
    const link = el(id);
    link.hidden = !url;
    if (url) link.setAttribute('href', url);
    else link.removeAttribute('href');
  }
  put('pdf-address', caseAddress || '');
  traceDiaryPdf(s, el('individual-pdf').getAttribute('href'), row.pdf_url_hash);
}

function applyPdfSnapshot(s, result, fromContext = false) {
  const revision = result.diary?.pdf_revision ?? result.pdf_revision;
  if (Number.isSafeInteger(revision)) {
    if (revision < (s.pdfRevision ?? 0) || (!fromContext && revision === s.pdfRevision)) return false;
    s.pdfRevision = revision;
  } else if (s.pdfRevision != null && !fromContext) {
    return false;
  }
  if (!fromContext) s.contextVersion++;
  diary(s, result);
  return true;
}

async function refreshContext(s, restoreOcr = false) {
  const revision = s.uploadRevision;
  const contextVersion = ++s.contextVersion;
  try {
    const data = await request('voice.context', '/context/' + s.id, { token: s.token, signal: s.abort.signal }, s);
    if (session !== s || s.ending) return;
    if (contextVersion === s.contextVersion) {
      applyPdfSnapshot(s, data, true);
      if (!s.evidence && data.evidence_upload?.request_id) {
        evidenceState(s, data.evidence_upload);
        refreshEvidence(s);
      }
      evidenceControls();
    }
    if (restoreOcr && revision === s.uploadRevision
        && ['processing', 'READY', 'UNSUPPORTED_DOCUMENT', 'OCR_METADATA_UNAVAILABLE'].includes(data.ocr_status)
        && uuid.test(data.document_id)) {
      s.documentId = s.verifiedDocument = data.document_id;
      showOcr(s, 'Restoring uploaded document…');
      ocrDetails(s, data.document_id);
    }
  } catch (error) {
    if (session === s && !s.ending && contextVersion === s.contextVersion) {
      diary(s, { case_id: s.caseId, diary_id: s.diaryId, diary_status: s.diaryStatus });
      put('diary-result', 'Could not load saved workflow context. ' + error.message);
    }
  }
}

function clearReview(s) {
  clearTimeout(s.reviewTimer);
  s.confirmation = null;
  el('confirmation').close();
  el('preview').value = '';
  el('approve').disabled = true;
}

function authorizedReview(s, event, body = event.preview) {
  if (!s.writes || !s.ready || s.ending || performance.now() >= event.deadline) return false;
  if (event.operation !== 'generate_case_diary') return true;
  if (!body || s.uploadRequested || s.uploading || s.pendingDocument) return false;

  const { fir_document, conversation_id, application, case_number } = body;
  const narrative = application?.text;
  // Validate the review payload before the server maps it to the Diary API request.
  return uuid.test(event.verified_document_id) && fir_document === event.verified_document_id
    && (!s.documentId || s.documentId === fir_document)
    && conversation_id === s.id
    && ['fir_number', 'police_station', 'district', 'fir_date', 'complainant_name']
      .every(key => typeof body[key] === 'string' && body[key].trim())
    && ((application === null && event.preview.application === null)
      || (application?.found === true && typeof narrative === 'string' && narrative.trim().length > 0))
    && (case_number == null || typeof case_number === 'string');
}

function reviewEdits(event) {
  if (event.operation !== 'generate_case_diary') return {};
  try {
    const body = JSON.parse(el('preview').value);
    const original = event.preview;
    if (!body || Object.keys(body).length !== Object.keys(original).length
        || Object.keys(body).some(key => !Object.hasOwn(original, key))) return null;
    const edits = Object.fromEntries(Object.entries(body)
      .filter(([key, value]) => JSON.stringify(value) !== JSON.stringify(original[key])));
    if (['fir_document', 'conversation_id', 'application'].some(key => Object.hasOwn(edits, key))) return null;
    const lists = ['legal_sections', 'accused_names', 'witness_names', 'investigation_actions_findings'];
    for (const [key, value] of Object.entries(edits)) {
      if (lists.includes(key) ? !Array.isArray(value) || !value.every(item => typeof item === 'string' && item.trim())
        : value !== null && (typeof value !== 'string' || !value.trim())) return null;
    }
    return edits;
  } catch {
    return null;
  }
}

function finishReview(approve) {
  const s = session;
  const event = s?.confirmation;
  if (!event) return;
  const fields = { confirmation_id: event.confirmation_id };
  if (approve) {
    const edits = reviewEdits(event);
    if (!edits || !authorizedReview(s, event, { ...event.preview, ...edits })) return;
    if (Object.keys(edits).length) fields.payload = edits;
  }
  if (!s.ending) send(s, approve ? 'workflow.confirm' : 'workflow.cancel', fields);
  clearReview(s);
}

function reviewControls(s) {
  const event = s.confirmation;
  const edits = reviewEdits(event);
  const allowed = edits && authorizedReview(s, event, { ...event.preview, ...edits });
  put('approval-status', !s.writes ? 'Writes are disabled for this connection.'
    : !s.ready ? 'Waiting for the voice connection.'
    : !edits ? 'Enter valid JSON and preserve the application and linkage fields.'
    : allowed ? (event.operation === 'generate_case_diary'
      ? 'Review and edit the metadata before approving.' : 'Review the proposed fields before approving.')
    : 'Approval requires a valid verified FIR preview.');
  el('approve').disabled = !allowed;
}

function renderReview(s) {
  const event = s.confirmation;
  const generation = event.operation === 'generate_case_diary';
  el('preview').value = JSON.stringify(generation ? event.preview : { ...event.preview, conversation_id: s.id }, null, 2);
  el('preview').readOnly = !generation;
  reviewControls(s);
}

el('preview').oninput = () => {
  if (session?.confirmation) reviewControls(session);
};

function review(s, event) {
  clearReview(s);
  s.confirmation = { ...event, deadline: performance.now() + event.expires_in_seconds * 1000 };
  put('operation', event.operation);
  renderReview(s);
  el('confirmation').showModal();
  s.reviewTimer = setTimeout(() => {
    if (session !== s || !s.confirmation) return;
    finishReview(false);
    put('diary-result', 'The confirmation expired.');
  }, event.expires_in_seconds * 1000);
}

el('approve').onclick = () => finishReview(true);
el('reject').onclick = () => finishReview(false);
el('confirmation').oncancel = event => { event.preventDefault(); finishReview(false); };

function receive(s, event) {
  const type = event.type;
  if (type === 'tool_started') {
    const pending = s.tools.get(event.tool) || [];
    pending.push(performance.now());
    s.tools.set(event.tool, pending);
  } else if (type === 'tool_completed') {
    const start = s.tools.get(event.tool)?.shift();
    if (start !== undefined) event.duration_ms = performance.now() - start;
  }
  log('server → client', type, event, s);
  switch (type) {
    case 'session.started':
      s.ready = true;
      s.format = event;
      s.id = event.conversation_id;
      s.workflow = event.workflow_enabled;
      s.writes = s.allowWrites && event.workflow_writes;
      put('active-id', s.id);
      put('connection', 'Connected');
      put('write-status', s.writes ? 'Writes enabled · review required'
        : event.workflow_writes_configured
          ? 'Server writes enabled. Reconnect with “Allow reviewed Diary writes” checked.'
          : 'Server writes disabled. Check the voice workflow configuration.');
      if (!s.workflow) put('ocr-status', 'FIR workflow is disabled on this server.');
      put('session-error');
      player(s).catch(() => { if (session === s && !s.ending) audioError('Speaker setup failed.'); });
      refreshContext(s, true);
      controls();
      maybeAutoUpload();
      break;
    case 'session.reconnecting':
      s.ready = false;
      syncCapture(s);
      resetAudio(s);
      put('connection', 'Reconnecting');
      controls();
      break;
    case 'session.recovered':
      s.ready = true;
      syncCapture(s);
      put('connection', 'Connected');
      controls();
      refreshContext(s);
      maybeAutoUpload();
      break;
    case 'transcript.user':
    case 'transcript.assistant':
      transcript(s, event);
      break;
    case 'state.changed':
      s.voiceState = event.state;
      put('voice-state', event.state);
      if (event.state !== 'speaking') meter(0);
      break;
    case 'assistant.audio_started':
    case 'assistant.interrupted':
    case 'assistant.reset':
      resetAudio(s, event.generation);
      break;
    case 'assistant.audio_complete':
      s.player?.port.postMessage({ type: 'complete', generation: event.generation });
      break;
    case 'evidence.upload.request':
    case 'upload_required':
      if (event.upload_kind === 'evidence') {
        if (event.conversation_id === s.id && objectId.test(event.case_id) && uuid.test(event.request_id)
            && event.method === 'POST' && event.path === '/python/api/' + event.case_id + '/evidence/upload'
            && event.file_field === 'files' && event.category_field === 'evidence_category'
            && s.evidence?.request_id !== event.request_id) {
          evidenceState(s, { ...event, status: 'pending' });
        }
        break;
      }
      if (event.upload_kind !== 'fir') break;
      if (event.conversation_id !== s.id || event.method !== 'POST' || event.path !== '/python/ocr/upload'
          || event.file_field !== 'file' || s.uploading || s.pendingDocument) break;
      resetUpload(s, 'Upload requested. Select a PDF and click Upload PDF.');
      s.uploadRequested = event;
      controls();
      maybeAutoUpload();
      break;
    case 'fir.context':
      if (s.documentId !== event.document_id) s.applicationDocument = null;
      resetUpload(s, 'Checking FIR');
      s.documentId = uuid.test(event.document_id) ? event.document_id : null;
      s.verifiedDocument = event.qna_ready ? s.documentId : null;
      showOcr(s, event.code || event.status, event);
      if (s.verifiedDocument) ocrDetails(s, s.verifiedDocument);
      controls();
      break;
    case 'upload_completed':
    case 'ocr_processing':
    case 'ocr_completed':
      if (event.document_id !== s.pendingDocument) break;
      showOcr(s, type === 'ocr_completed' && event.ready === true ? 'Document ready for questions.'
        : (event.status || event.ocr_status || 'Processing'), event);
      if (event.qna_ready) s.verifiedDocument = event.document_id;
      if (event.qna_ready) ocrDetails(s, s.verifiedDocument);
      if (type === 'ocr_completed') {
        clearTimeout(s.uploadTimer);
        s.pendingDocument = null;
        controls();
      }
      break;
    case 'evidence.upload.status':
      if (event.request_id === s.evidence?.request_id
          || (!s.evidence && uuid.test(event.request_id) && objectId.test(event.case_id))) {
        s.evidenceOperation = null;
        evidenceState(s, { ...s.evidence, ...event, status: event.status || 'unverified' });
        if (event.verified) {
          refreshEvidence(s);
          if (event.diary?.pdf_revision != null && (!s.caseId || event.case_id === s.caseId)) {
            applyPdfSnapshot(s, { ...event, case_pdf_url: event.pdf_download_url });
          }
        }
      }
      break;
    case 'case_selection_required': {
      const results = el('cases');
      results.replaceChildren();
      for (const row of event.cases) {
        const item = document.createElement('li');
        item.textContent = [row.title, row.firNumber, row.id].filter(Boolean).join(' · ');
        results.append(item);
      }
      put('case-status', 'Say “Select case” and give one of the listed IDs or identify the case by name.');
      break;
    }
    case 'tool_completed':
      if (event.tool === 'generate_case_diary' && event.code === 'FIR_APPLICATION_REQUIRED') {
        offerApplication(s, event.document_id || s.verifiedDocument);
        put('diary-result', 'Verify and provide the verbatim original application, then request a new review.');
      }
      if (event.result && ['select_case', 'get_latest_diary'].includes(event.tool)) {
        if (event.tool === 'select_case') { put('case-status', 'Case selected'); el('cases').replaceChildren(); }
        applyPdfSnapshot(s, event.result);
      }
      break;
    case 'diary.pdf.context':
      applyPdfSnapshot(s, event);
      break;
    case 'fir.application.result':
      if (event.ok && event.document_id === s.applicationTarget) {
        s.applicationDocument = event.document_id;
        s.applicationTarget = null;
        clearApplicationEntry();
        put('diary-result', 'Original application accepted for this session. Ask to generate the diary again.');
      } else {
        put('application-status', 'Application was not accepted for the current FIR. ' + (event.code || ''));
        applicationControls();
      }
      break;
    case 'confirmation_required':
      review(s, event);
      break;
    case 'workflow.result':
    case 'diary_generated':
    case 'progress_added':
    case 'diary_locked': {
      const result = event.result || event;
      if (result.ok) applyPdfSnapshot(s, result);
      if (result.code === 'WRITE_OUTCOME_UNKNOWN') {
        diary(s, { case_id: s.caseId, diary_id: s.diaryId, diary_status: s.diaryStatus });
        refreshContext(s);
      }
      put('diary-result', (event.operation || type) + ' · ' + (result.code || (result.ok ? 'completed' : 'failed')));
      break;
    }
    case 'error':
      s.reportedError = true;
      put('session-error', event.code + ' · ' + event.message);
      if ((s.uploadRequested || s.uploading || s.pendingDocument) && ['OCR_TIMEOUT', 'FIR_UPLOAD_TIMEOUT',
        'CANCELLED', 'UPLOAD_ERROR', 'UNSUPPORTED_FILE', 'OCR_PENDING', 'RESOURCE_NOT_FOUND', 'UPLOAD_REPLACED', 'TOOL_TIMEOUT',
        'WORKFLOW_FAILED', 'WORKFLOW_BUSY', 'INVALID_TOKEN', 'CONVERSATION_NOT_FOUND', 'AUTH_UNAVAILABLE',
        'TOKEN_REVOKED', 'TOKEN_EXPIRED', 'TOOL_UNAVAILABLE', 'TOOL_RESULT_TOO_LARGE'].includes(event.code)) {
        if (s.verifiedDocument && ['OCR_PENDING', 'OCR_TIMEOUT'].includes(event.code)) {
          clearTimeout(s.uploadTimer);
          s.pendingDocument = null;
          put('ocr-status', 'Document text available. Metadata verification timed out.');
          controls();
        } else resetUpload(s, event.message);
      }
      break;
  }
}

function release(s) {
  s.evidenceOperation?.abort();
  evidenceDefaults();
  clearApplicationEntry();
  s.abort.abort();
  s.uploadAbort?.abort();
  clearTimeout(s.uploadTimer);
  clearReview(s);
  stopMic(s, false);
  s.player?.disconnect();
  s.player = null;
  if (s.context && s.context.state !== 'closed') s.context.close().catch(() => {});
  s.token = '';
}

function disconnect(s, next) {
  if (!s || s.ending) return;
  s.next = next;
  s.ending = true;
  put('connection', 'Disconnecting');
  const sent = s.socket.readyState === WebSocket.OPEN && s.id && send(s, 'session.end');
  release(s);
  controls();
  if (sent) s.closeTimer = setTimeout(() => s.socket.close(), 17000);
  else s.socket.close();
}

function connect(id = el('conversation').value.trim()) {
  if (session) return;
  const token = el('token').value.trim();
  if (!token) { put('session-error', 'Enter an IGWA access token.'); return; }
  if (id && !objectId.test(id)) { put('session-error', 'Enter a 24-character conversation ID.'); return; }
  const socket = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + base + '/live');
  const s = { socket, token, abort: new AbortController(), allowWrites: el('writes').checked,
    generation: 0, posted: 0, messages: new Map(), tools: new Map(), uploadRevision: 0, contextVersion: 0 };
  session = s;
  socket.binaryType = 'arraybuffer';
  put('connection', 'Connecting');
  put('active-id', 'None');
  for (const target of ['voice-state', 'session-error', 'audio-error', 'case-status', 'diary-result']) put(target);
  el('transcript').replaceChildren();
  el('cases').replaceChildren();
  diary(s, {});
  el('evidence-files').value = '';
  evidenceDefaults();
  el('evidence-list').replaceChildren();
  put('evidence-case', '—');
  put('evidence-count', '—');
  put('evidence-status', 'Ask the assistant to upload evidence for a case.');
  showOcr(s, 'Waiting for an FIR');
  controls();
  audio(s).catch(() => { if (session === s && !s.ending) audioError('Browser audio could not initialize.'); });
  socket.onopen = () => {
    if (s.ending) return;
    const start = {
      type: 'session.start', conversation_id: id || null, language: el('language').value, request_id: crypto.randomUUID(),
      fir_upload_expected: el('auto-upload').checked && Boolean(el('file').files.length),
    };
    socket.send(JSON.stringify({ token: s.token, allow_writes: s.allowWrites, start }));
    log('client → server', start.type, start, s);
  };
  socket.onmessage = ({ data }) => {
    if (session !== s || s.ending) return;
    if (typeof data === 'string') receive(s, JSON.parse(data));
    else if (s.ready && s.player && s.posted < 32 && data.byteLength % 2 === 0) {
      s.posted++;
      s.player.port.postMessage({ type: 'audio', generation: s.generation, buffer: data }, [data]);
    }
  };
  socket.onclose = event => {
    const ending = s.ending;
    s.ending = true;
    s.ready = false;
    clearTimeout(s.closeTimer);
    log('browser', 'socket.closed', { code: ending ? undefined : 'SOCKET_CLOSED' }, s);
    if (!ending && !s.reportedError) put('session-error', 'Voice socket closed (code ' + event.code + ').');
    if (!ending) release(s);
    session = null;
    put('connection', 'Disconnected');
    put('active-id', 'None');
    put('voice-state');
    put('write-status', 'Connect to check the server and session write permissions.');
    put('ocr-status', 'Disconnected');
    el('writes').checked = false;
    controls();
    if (s.next) s.next();
  };
}

el('connect').onclick = () => connect();
el('disconnect').onclick = () => disconnect(session);
el('new').onclick = () => {
  const start = () => { el('conversation').value = ''; connect(''); };
  if (session) disconnect(session, start);
  else start();
};
window.addEventListener('pagehide', () => { if (session) disconnect(session); });

async function health() {
  try {
    const result = await request('health.check', '/health');
    el('health').replaceChildren();
    for (const [service, status] of Object.entries(result)) {
      const item = document.createElement('span');
      item.dataset.up = String(status >= 200 && status < 300);
      item.textContent = service + ' · ' + (status ?? 'unreachable');
      el('health').append(item);
      log('HTTP', 'health.' + service.toLowerCase(), { http_status: status, ok: item.dataset.up === 'true' });
    }
  } catch {
    put('health', 'Service health unavailable');
  }
}

async function loadConversations(more = false) {
  historyRequest?.abort();
  const controller = historyRequest = new AbortController();
  const token = el('token').value.trim();
  if (!token) { put('history-status', 'Enter an access token to load history.'); return; }
  if (!more) {
    conversationCursor = undefined;
    el('history-select').options.length = 1;
    loadMessages();
  }
  el('history-next').disabled = true;
  put('history-status', 'Loading conversations…');
  const suffix = more ? '?cursor=' + encodeURIComponent(conversationCursor) : '';
  try {
    const { data } = await request('history.conversations', '/history' + suffix, { token, signal: controller.signal });
    if (controller.signal.aborted) return;
    for (const row of data.conversations) {
      el('history-select').add(new Option(row.title + ' · ' + row.conversation_id, row.conversation_id));
    }
    conversationCursor = data.next_cursor;
    el('history-next').disabled = !conversationCursor;
    put('history-status', el('history-select').options.length > 1 ? 'Select a conversation to load its messages.' : 'No saved conversations.');
  } catch (error) {
    if (!controller.signal.aborted) put('history-status', error.message);
  }
}

async function loadMessages(more = false) {
  messageRequest?.abort();
  const controller = messageRequest = new AbortController();
  const id = el('history-select').value;
  const target = el('history-messages');
  if (!more) { target.replaceChildren(); messageCursor = undefined; }
  el('messages-next').disabled = true;
  controls();
  if (!id) return;
  put('history-status', 'Loading messages…');
  const suffix = more ? '?cursor=' + encodeURIComponent(messageCursor) : '';
  try {
    const { data } = await request('history.messages', '/history/' + id + '/messages' + suffix,
      { token: el('token').value.trim(), signal: controller.signal }, { id });
    if (controller.signal.aborted) return;
    const entries = document.createDocumentFragment();
    for (const row of data.messages.sort((a, b) => a.sequence_number - b.sequence_number)) {
      addMessage(entries, row.role + ' · ' + row.source + ' · ' + row.status, row.content);
    }
    target.prepend(entries);
    messageCursor = data.next_cursor;
    el('messages-next').disabled = !messageCursor;
    put('history-status', target.children.length ? 'Saved messages for ' + id : 'This conversation has no saved messages.');
  } catch (error) {
    if (!controller.signal.aborted) put('history-status', error.message);
  }
}

el('token').oninput = () => {
  historyRequest?.abort();
  messageRequest?.abort();
  el('history-select').options.length = 1;
  el('history-next').disabled = true;
  el('history-messages').replaceChildren();
  el('messages-next').disabled = true;
  put('history-status');
  controls();
};
el('show-token').onclick = () => {
  const show = el('token').type === 'password';
  el('token').type = show ? 'text' : 'password';
  el('show-token').textContent = show ? 'Hide' : 'Show';
  el('show-token').setAttribute('aria-pressed', String(show));
};
el('check-health').onclick = health;
el('history-refresh').onclick = () => loadConversations();
el('history-next').onclick = () => loadConversations(true);
el('history-select').onchange = () => loadMessages();
el('messages-next').onclick = () => loadMessages(true);
el('history-connect').onclick = () => {
  const id = el('history-select').value;
  const start = () => { el('conversation').value = id; connect(id); };
  if (session) disconnect(session, start);
  else start();
};
health();
