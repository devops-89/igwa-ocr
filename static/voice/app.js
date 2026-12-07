const byId = id => document.getElementById(id);
const ui = Object.fromEntries(['orb', 'state', 'connection', 'dot', 'duration', 'start', 'reconnect', 'mic', 'speaker',
  'end', 'notice', 'error', 'empty', 'messages', 'upload', 'workflowState', 'confirmation', 'proposal', 'approve',
  'cancel', 'conversation', 'history', 'workflow'].map(id => [id, byId(id)]));

const base = '/python/chat/voice';
let active = null;
let transcriptFloor = 0;
let highestSequence = 0;
const messages = new Map();
const labels = { disconnected: 'Disconnected', connecting: 'Connecting', listening: 'Listening',
  processing: 'Processing', speaking: 'Speaking', interrupted: 'Interrupted', reconnecting: 'Reconnecting', error: 'Error' };

function show(element, text) {
  element.textContent = text;
  element.hidden = !text;
}

function state(value) {
  ui.state.textContent = labels[value] || value;
  ui.orb.dataset.state = value;
}

function connection(value) {
  ui.connection.textContent = value;
  ui.dot.dataset.live = String(value === 'Connected');
}

function send(session, type, fields = {}) {
  if (session.socket?.readyState === WebSocket.OPEN) session.socket.send(JSON.stringify({ type, ...fields }));
}

function captureState(session) {
  session.capture?.port.postMessage({ active: session.ready && !session.muted });
}

function orb(value) {
  ui.orb.style.setProperty('--activity', Math.min(1, value * 5));
}

function resetPlayback(session, generation = session.generation) {
  session.generation = generation;
  session.audioAt = null;
  session.audioPending = false;
  session.player?.port.postMessage({ type: 'reset', generation });
  orb(0);
}

async function prepareAudio(session) {
  session.context = new AudioContext({ latencyHint: 'interactive' });
  await session.context.resume();
  session.stream = await navigator.mediaDevices.getUserMedia({
    audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
  });
  if (active !== session) {
    session.stream.getTracks().forEach(track => track.stop());
    return;
  }
  for (const track of session.stream.getAudioTracks()) {
    track.addEventListener('ended', () => {
      if (active === session) fail(session, 'The microphone was disconnected.');
    });
  }
  await Promise.all(['capture', 'playback'].map(name =>
    session.context.audioWorklet.addModule(base + '/assets/audio-' + name + '-worklet.js')));
}

function configureAudio(session, event) {
  const { context } = session;
  session.capture = new AudioWorkletNode(context, 'igwa-capture', {
    outputChannelCount: [1], processorOptions: { inputRate: event.input_rate, chunkMs: event.chunk_ms },
  });
  session.player = new AudioWorkletNode(context, 'igwa-playback', {
    numberOfInputs: 0, outputChannelCount: [1], processorOptions: { outputRate: event.output_rate },
  });
  session.gain = context.createGain();
  session.gain.gain.value = session.speakerMuted ? 0 : 1;
  session.player.connect(session.gain).connect(context.destination);
  session.source = context.createMediaStreamSource(session.stream);
  session.source.connect(session.capture).connect(context.destination);
  for (const node of [session.capture, session.player]) {
    node.onprocessorerror = () => fail(session, 'The browser audio processor stopped unexpectedly.');
  }
  session.capture.port.onmessage = ({ data }) => {
    session.capture.port.postMessage('ack');
    if (active !== session || !session.ready || session.muted) return;
    if (ui.orb.dataset.state !== 'speaking') orb(data.rms);
    const socket = session.socket;
    if (socket?.readyState === WebSocket.OPEN && socket.bufferedAmount < event.input_rate * 2 * .16) {
      socket.send(data.buffer);
    }
  };
  session.player.port.onmessage = ({ data }) => {
    if (active !== session) return;
    if (data.type === 'ack') {
      session.posted = Math.max(0, session.posted - 1);
      return;
    }
    if (data.generation !== session.generation) return;
    if (data.type === 'reset' && session.interruptedAt !== null) {
      send(session, 'metrics.interruption', { milliseconds: Math.min(10000, performance.now() - session.interruptedAt) });
      session.interruptedAt = null;
    }
    if (data.type === 'drained') {
      session.audioPending = false;
      if (session.serverState === 'listening') {
        state('listening');
        orb(0);
      }
    }
    if (data.type === 'meter' && ui.orb.dataset.state === 'speaking') orb(session.speakerMuted ? 0 : data.rms);
    if (data.type === 'playing' && session.audioAt !== null) {
      const stamp = context.getOutputTimestamp?.();
      const estimated = stamp?.performanceTime > 0
        ? stamp.performanceTime + (data.audioTime - stamp.contextTime) * 1000 : performance.now();
      send(session, 'metrics.playback', { milliseconds: Math.min(10000, Math.max(0, estimated - session.audioAt)) });
      session.audioAt = null;
    }
  };
}

function clearTranscript() {
  transcriptFloor = highestSequence;
  messages.clear();
  ui.messages.replaceChildren();
  ui.empty.hidden = false;
}

function transcript(event) {
  highestSequence = Math.max(event.sequence_number, highestSequence);
  if (event.sequence_number <= transcriptFloor) return;
  let item = messages.get(event.sequence_number);
  const follow = ui.messages.scrollHeight - ui.messages.scrollTop - ui.messages.clientHeight < 64;
  if (!item) {
    item = document.createElement('li');
    item.dataset.role = event.type.endsWith('user') ? 'user' : 'assistant';
    item.append(document.createElement('strong'), document.createElement('span'));
    const later = Math.min(...[...messages.keys()].filter(key => key > event.sequence_number));
    ui.messages.insertBefore(item, messages.get(later) || null);
    messages.set(event.sequence_number, item);
    if (messages.size > 200) {
      const oldest = Math.min(...messages.keys());
      messages.get(oldest).remove();
      messages.delete(oldest);
      transcriptFloor = Math.max(transcriptFloor, oldest);
    }
  }
  item.firstChild.textContent = (item.dataset.role === 'user' ? 'You' : 'IGWA') + (event.interrupted ? ' · Interrupted' : '');
  item.lastChild.textContent = event.text;
  ui.empty.hidden = true;
  if (follow) ui.messages.scrollTop = ui.messages.scrollHeight;
}

function workflow(session, event) {
  if (event.type === 'workflow.changed') {
    session.workflow = event.state;
    ui.workflowState.textContent = { NO_FIR: 'No demo FIR', FIR_UPLOADED: 'Demo FIR uploaded',
      DIARY_GENERATED: 'Demo diary generated' }[event.state];
    ui.upload.disabled = !session.ready || !session.mockTools || event.state !== 'NO_FIR';
  } else if (event.type === 'workflow.confirmation') {
    session.confirmation = event.confirmation_id;
    show(ui.proposal, event.operation === 'generate_case_diary'
      ? 'Generate the demo diary for ' + event.arguments.document_id + '?'
      : 'Add this demo progress to ' + event.arguments.case_id + '?\n\n' + event.arguments.progress_text);
    ui.confirmation.hidden = false;
  } else {
    ui.confirmation.hidden = true;
    session.confirmation = null;
    show(ui.notice, event.result.ok ? 'Demo operation completed.' : 'Demo operation status: ' + event.result.code);
  }
}

function ready(session) {
  session.ready = true;
  session.retries = 0;
  connection('Connected');
  captureState(session);
  ui.upload.disabled = !session.mockTools || session.workflow !== 'NO_FIR';
  if (session.muted) send(session, 'microphone.mute');
}

function receive(session, event) {
  switch (event.type) {
    case 'session.started': {
      const fresh = Boolean(session.player);
      if (!fresh) configureAudio(session, event);
      if (fresh) {
        resetPlayback(session, 0);
        session.sequenceOffset = highestSequence;
        show(ui.notice, 'Voice connection restored.');
      }
      session.conversationId = event.conversation_id;
      ui.conversation.value = event.conversation_id;
      ui.workflow.hidden = !event.mock_tools;
      if (ui.history.hidden) show(ui.history, 'Waiting for saved transcripts.');
      session.mockTools = event.mock_tools;
      session.workflow = 'NO_FIR';
      session.started = performance.now();
      ready(session);
      break;
    }
    case 'session.recovered':
      ready(session);
      show(ui.notice, event.resumed ? 'Voice connection restored.' : 'Voice connection restored using saved conversation history.');
      break;
    case 'session.reconnecting':
      session.ready = false;
      captureState(session);
      connection('Reconnecting');
      ui.upload.disabled = true;
      ui.confirmation.hidden = true;
      session.confirmation = null;
      break;
    case 'state.changed':
      session.serverState = event.state;
      if (event.state === 'listening' && session.audioPending) break;
      state(event.state);
      if (event.state !== 'speaking') orb(0);
      break;
    case 'transcript.user':
    case 'transcript.assistant':
      transcript({ ...event, sequence_number: event.sequence_number + session.sequenceOffset });
      break;
    case 'history.saved':
      show(ui.history, 'Saved ' + event.role + ' transcript (' + event.sequence_number + ').');
      break;
    case 'assistant.audio_started':
      resetPlayback(session, event.generation);
      break;
    case 'assistant.audio_complete':
      session.player?.port.postMessage({ type: 'complete', generation: event.generation });
      break;
    case 'assistant.interrupted': {
      session.interruptedAt = performance.now();
      resetPlayback(session, event.generation);
      break;
    }
    case 'assistant.reset':
      resetPlayback(session, event.generation);
      break;
    case 'workflow.changed':
    case 'workflow.confirmation':
    case 'workflow.result':
      workflow(session, event);
      break;
    case 'error':
      session.serverError = event;
      show(ui.error, event.message);
      break;
  }
}

function openSocket(session) {
  const socket = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + base + '/live');
  socket.binaryType = 'arraybuffer';
  session.socket = socket;
  session.serverError = null;
  socket.onopen = () => send(session, 'session.start', {
    language: 'auto', conversation_id: session.conversationId, request_id: session.requestId,
    csrf_token: session.csrfToken,
  });
  socket.onmessage = ({ data }) => {
    if (active !== session || socket !== session.socket) return;
    try {
      if (typeof data === 'string') receive(session, JSON.parse(data));
      else if (session.player && session.ready && session.posted < 32) {
        session.audioAt ??= performance.now();
        session.audioPending = true;
        session.posted++;
        session.player.port.postMessage({ type: 'audio', generation: session.generation, buffer: data }, [data]);
      }
    } catch (error) {
      fail(session, 'Unable to initialize or play voice audio.');
    }
  };
  socket.onclose = () => {
    if (active !== session || socket !== session.socket) return;
    session.ready = false;
    captureState(session);
    resetPlayback(session);
    ui.upload.disabled = true;
    ui.confirmation.hidden = true;
    session.confirmation = null;
    if ((session.serverError && !session.serverError.retryable) || session.retries >= 3) {
      fail(session, session.serverError?.message || 'The voice connection could not be restored.');
      return;
    }
    state('reconnecting');
    connection('Reconnecting');
    show(ui.notice, 'Reconnecting to the saved conversation.');
    session.retryTimer = setTimeout(() => {
      if (active === session) openSocket(session);
    }, 400 * 2 ** session.retries++);
  };
}

function controls(running) {
  ui.start.hidden = running;
  ui.conversation.disabled = running;
  ui.end.hidden = ui.mic.hidden = ui.speaker.hidden = !running;
}

async function start() {
  if (active) return;
  clearTranscript();
  transcriptFloor = highestSequence = 0;
  const session = { ready: false, muted: false, speakerMuted: false, generation: 0, retries: 0, posted: 0,
    conversationId: ui.conversation.value.trim() || null, requestId: crypto.randomUUID(), sequenceOffset: 0,
    workflow: 'NO_FIR', audioAt: null, interruptedAt: null };
  active = session;
  controls(true);
  ui.reconnect.hidden = true;
  show(ui.error, '');
  show(ui.notice, '');
  show(ui.history, '');
  ui.workflow.hidden = true;
  state('connecting');
  connection('Connecting');
  ui.duration.textContent = '00:00';
  ui.workflowState.textContent = 'No demo FIR';
  ui.mic.textContent = 'Mute microphone';
  ui.speaker.textContent = 'Mute speaker';
  ui.mic.setAttribute('aria-pressed', 'false');
  ui.speaker.setAttribute('aria-pressed', 'false');
  try {
    if (!navigator.mediaDevices?.getUserMedia || !window.AudioWorkletNode) {
      throw new Error('AudioWorklet unavailable');
    }
    await prepareAudio(session);
    if (active !== session) return;
    const response = await fetch(base + '/demo/settings', { credentials: 'same-origin', cache: 'no-store' });
    if (!response.ok) {
      fail(session, 'Sign in to IGWA on this origin before starting voice chat.');
      return;
    }
    const { csrf_cookie: cookieName } = await response.json();
    const cookies = document.cookie.split(';').map(value => value.trim())
      .filter(value => value.startsWith(cookieName + '='));
    if (cookies.length !== 1) {
      fail(session, 'The IGWA CSRF cookie is missing or ambiguous. Sign in again.');
      return;
    }
    session.csrfToken = decodeURIComponent(cookies[0].slice(cookieName.length + 1));
    if (active !== session) return;
    openSocket(session);
    session.clock = setInterval(() => {
      const seconds = session.started ? Math.floor((performance.now() - session.started) / 1000) : 0;
      ui.duration.textContent = [Math.floor(seconds / 60), seconds % 60].map(n => String(n).padStart(2, '0')).join(':');
    }, 250);
  } catch (error) {
    if (active !== session) return;
    const messages = { NotAllowedError: 'Allow microphone access to start a conversation.',
      NotFoundError: 'No microphone was found.', NotReadableError: 'The microphone is unavailable.' };
    fail(session, messages[error.name] || 'Browser audio could not start. Use Chrome or Edge on localhost.');
  }
}

function stop(session) {
  if (active !== session) return;
  active = null;
  clearInterval(session.clock);
  clearTimeout(session.retryTimer);
  send(session, 'session.end');
  session.socket?.close();
  session.stream?.getTracks().forEach(track => track.stop());
  if (session.context && session.context.state !== 'closed') session.context.close().catch(() => {});
  controls(false);
  ui.upload.disabled = true;
  ui.confirmation.hidden = true;
  connection('Disconnected');
  state('disconnected');
  orb(0);
}

function fail(session, message) {
  if (active !== session) return;
  stop(session);
  state('error');
  show(ui.notice, '');
  show(ui.error, message);
  ui.reconnect.hidden = false;
  ui.start.hidden = true;
}

ui.start.onclick = ui.reconnect.onclick = start;
ui.end.onclick = () => { if (active) stop(active); };
ui.clear.onclick = clearTranscript;
ui.upload.onclick = () => { if (active?.ready) send(active, 'fir.simulate'); };
ui.mic.onclick = () => {
  const session = active;
  if (!session) return;
  session.muted = !session.muted;
  ui.mic.textContent = session.muted ? 'Unmute microphone' : 'Mute microphone';
  ui.mic.setAttribute('aria-pressed', String(session.muted));
  captureState(session);
  if (session.ready) send(session, session.muted ? 'microphone.mute' : 'microphone.unmute');
  if (session.muted) orb(0);
};
ui.speaker.onclick = async () => {
  const session = active;
  if (!session) return;
  try {
    await session.context?.resume();
    if (active !== session) return;
    session.speakerMuted = !session.speakerMuted;
    if (session.gain) session.gain.gain.value = session.speakerMuted ? 0 : 1;
    ui.speaker.textContent = session.speakerMuted ? 'Unmute speaker' : 'Mute speaker';
    ui.speaker.setAttribute('aria-pressed', String(session.speakerMuted));
  } catch (error) {
    fail(session, 'The browser could not resume audio playback.');
  }
};
for (const [button, type] of [[ui.approve, 'workflow.confirm'], [ui.cancel, 'workflow.cancel']]) {
  button.onclick = () => {
    if (!active?.confirmation || !active.ready) return;
    send(active, type, { confirmation_id: active.confirmation });
    ui.confirmation.hidden = true;
    active.confirmation = null;
  };
}
window.addEventListener('pagehide', () => { if (active) stop(active); });
