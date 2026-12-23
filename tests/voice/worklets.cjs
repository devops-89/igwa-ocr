const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

function load(name, sampleRate) {
  let worklet;
  const context = {
    currentTime: 0,
    sampleRate,
    AudioWorkletProcessor: class {
      constructor() {
        this.port = { messages: [], postMessage(data) { this.messages.push(data); } };
      }
    },
    registerProcessor(_name, cls) { worklet = cls; },
  };
  vm.runInNewContext(fs.readFileSync('static/voice/audio-' + name + '-worklet.js', 'utf8'), context);
  return worklet;
}

for (const rate of [44100, 48000, 8000]) {
  const Capture = load('capture', rate);
  const capture = new Capture({ processorOptions: { inputRate: 16000, chunkMs: 20 } });
  capture.port.onmessage({ data: { active: true } });
  const sample = new Float32Array(rate / 10).fill(-.5);
  for (let offset = 0; offset < sample.length; offset += 127) {
    capture.process([[sample.subarray(offset, offset + 127)]]);
  }
  assert.equal(capture.port.messages.length, 5);
  for (const { buffer, rms } of capture.port.messages) {
    assert.equal(buffer.byteLength, 640);
    assert.ok(Math.abs(rms - .5) < 1e-6);
    const pcm = new DataView(buffer);
    for (let offset = 0; offset < 640; offset += 2) assert.equal(pcm.getInt16(offset, true), -16384);
  }
}

const Playback = load('playback', 48000);
const player = new Playback({ processorOptions: { outputRate: 24000 } });
const audio = new ArrayBuffer(1600);
const frame = new DataView(audio);
for (let i = 0; i < audio.byteLength; i += 2) frame.setInt16(i, 16384, true);
function send(data) { player.port.onmessage({ data }); }
function render() {
  const output = new Float32Array(128);
  player.process([], [[output]]);
  return output;
}
// An incomplete turn waits for 160 ms of audio before starting.
for (let i = 0; i < 5; i++) send({ type: 'audio', generation: 0, buffer: audio });
assert.equal(render()[0], .5);
send({ type: 'reset', generation: 1 });
send({ type: 'audio', generation: 0, buffer: audio });
assert.ok(render().every(sample => sample === 0));
send({ type: 'audio', generation: 1, buffer: audio.slice(0, 100) });
assert.equal(render()[0], 0);
send({ type: 'complete', generation: 1 });
assert.equal(render()[0], .5);
assert.ok(player.port.messages.some(message => message.type === 'drained'));

// Stream 96 seconds in 80 ms blocks with a half-second lead.
const block = new Int16Array(1920).fill(16384).buffer;
const enqueue = () => send({ type: 'audio', generation: 1, buffer: block });
player.port.messages.length = 0;
for (let i = 0; i < 6; i++) enqueue();
for (let i = 0; i < 1200; i++) {
  if (i < 1194) enqueue();
  if (i === 1193) send({ type: 'complete', generation: 1 });
  for (let j = 0; j < 30; j++) assert.ok(render().every(sample => sample === .5));
}
assert.ok(render().every(sample => sample === 0));
assert.equal(player.port.messages.filter(m => m.type === 'drained').length, 1);
assert.ok(!player.port.messages.some(m => ['overflow', 'underrun'].includes(m.type)));
