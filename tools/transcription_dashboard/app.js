'use strict'
const ui = Object.fromEntries([...document.querySelectorAll('[id]')].map(el => [el.id, el]))
let socket, mic, context, node, timer, connectedAt, audioAt, phase, newSegment
const now = () => performance.now()
const elapsed = t => Math.round(now() - t) + ' ms'

function log(name) {
  const entry = document.createElement('li')
  const stamp = document.createElement('time')
  stamp.textContent = new Date().toTimeString().slice(0, 8)
  entry.append(stamp, name)
  ui.events.append(entry)
  if (ui.events.children.length > 100) ui.events.firstChild.remove()
  ui.events.scrollTop = ui.events.scrollHeight
}

function controls() {
  ui.copy.disabled = !ui.final.textContent
  ui.clear.disabled = !(ui.final.textContent || ui.interim.textContent)
}
function state(name) {
  phase = name
  ui.status.textContent = name
  ui.status.dataset.live = !!socket
  ui.language.disabled = ui.token.disabled = !!socket
  ui.connect.disabled = !!socket
  ui.disconnect.disabled = !socket || ['Draining', 'Finalizing'].includes(name)
  ui.start.disabled = name !== 'Ready'
  ui.stop.disabled = name !== 'Recording'
  controls()
}
function release() {
  if (node) {
    node.port.onmessage = null
    node.disconnect()
  }
  mic?.getTracks().forEach(track => track.stop())
  context?.close().catch(() => {})
  mic = context = node = null
}
function finish(name, error = '') {
  clearTimeout(timer)
  const old = socket
  socket = null
  release()
  old?.close()
  ui.error.textContent = error
  state(name)
  log(name)
}
function fail(message) {
  finish('Error', message)
}
function deadline(ms, reason) {
  clearTimeout(timer)
  timer = setTimeout(() => fail(reason), ms)
}
function send(type, fields = {}) {
  if (socket?.readyState !== WebSocket.OPEN) return fail('Connection lost.')
  socket.send(JSON.stringify({type, ...fields}))
  log('↑ ' + type)
}
function handle(event) {
  let msg
  try { msg = JSON.parse(event.data) } catch { return fail('Invalid response.') }
  log('↓ ' + msg.type)
  switch (msg.type) {
    case 'relay.connected':
      send('session.start', {language: ui.language.value})
      break
    case 'session.started':
      clearTimeout(timer)
      ui.setup.textContent = elapsed(connectedAt)
      state('Ready')
      break
    case 'transcript.interim':
    case 'transcript.final':
      if (audioAt != null && ui.first.textContent === '—') ui.first.textContent = elapsed(audioAt)
      if (msg.type === 'transcript.final') {
        if (ui.final.textContent && newSegment) ui.final.textContent += '\n'
        newSegment = false
        ui.final.textContent += msg.text
        ui.interim.textContent = ''
      } else ui.interim.textContent = msg.text
      controls()
      break
    case 'session.completed':
      ui.interim.textContent = ''
      finish('Completed')
      break
    case 'error':
      fail(msg.code + ' — ' + msg.message)
      break
    default:
      fail('Unexpected server event.')
  }
}
ui.connect.onclick = () => {
  if (!ui.token.value.trim()) return fail('Enter an access token.')
  ui.error.textContent = ui.interim.textContent = ui.events.textContent = ''
  ui.setup.textContent = ui.first.textContent = '—'
  newSegment = true
  audioAt = null
  connectedAt = now()
  const ws = socket = new WebSocket('ws://127.0.0.1:8765/python/chat/voice/transcribe')
  state('Connecting')
  log('Connecting')
  deadline(35000, 'Setup timed out.')
  ws.onopen = () => {
    if (socket === ws) ws.send(ui.token.value.trim().replace(/^Bearer\s+/i, ''))
  }
  ws.onmessage = event => { if (socket === ws) handle(event) }
  ws.onerror = () => { if (socket === ws) log('Socket error') }
  ws.onclose = event => {
    if (socket === ws) fail(event.reason || 'Connection closed before completion (' + event.code + ').')
  }
}
ui.disconnect.onclick = () => finish('Disconnected')
ui.start.onclick = async () => {
  const current = socket
  state('Requesting microphone')
  try {
    const ctx = context = new AudioContext({sampleRate: 16000})
    await ctx.resume()
    if (current !== socket) return
    await ctx.audioWorklet.addModule('/pcm.js')
    if (current !== socket) return
    const input = await navigator.mediaDevices.getUserMedia({audio: {channelCount: 1}})
    if (current !== socket) return input.getTracks().forEach(t => t.stop())
    mic = input
    if (ctx.sampleRate !== 16000) throw Error()
    node = new AudioWorkletNode(ctx, 'pcm', {channelCount: 1, channelCountMode: 'explicit'})
    node.port.onmessage = ({data}) => {
      if (socket !== current) return
      if (data === 'drained') {
        release()
        state('Finalizing')
        send('audio.stream_end')
        deadline(45000, 'No completion received. Text may be incomplete.')
        return
      }
      if (current.readyState !== WebSocket.OPEN || current.bufferedAmount > 32000)
        return fail('Audio delivery interrupted. Reconnect to try again.')
      if (audioAt == null) {
        audioAt = now()
        log('↑ First PCM frame')
      }
      current.send(data)
    }
    node.onprocessorerror = () => { if (current === socket) fail('Audio processing failed.') }
    input.getAudioTracks()[0].onended = () => {
      if (current === socket && phase === 'Recording') ui.stop.click()
    }
    ctx.createMediaStreamSource(input).connect(node).connect(ctx.destination)
    state('Recording')
    log('Microphone started')
  } catch {
    if (current === socket) fail('Check microphone permission and Web Audio support, then reconnect.')
  }
}
ui.stop.onclick = () => {
  state('Draining')
  node.port.postMessage('stop')
  deadline(3000, 'Microphone did not finish. Text may be incomplete.')
}
ui.copy.onclick = async () => {
  try {
    await navigator.clipboard.writeText(ui.final.textContent)
    log('Copied committed text')
  } catch { ui.error.textContent = 'Clipboard access denied. Select and copy the text manually.' }
}
ui.clear.onclick = () => {
  ui.interim.textContent = ui.final.textContent = ''
  controls()
}
window.addEventListener('pagehide', () => {
  finish('Disconnected')
  ui.token.value = ui.final.textContent = ui.interim.textContent = ''
})
state('Disconnected')

