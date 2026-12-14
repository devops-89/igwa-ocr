class AudioPlayback extends AudioWorkletProcessor {
  constructor({ processorOptions }) {
    super();
    this.rate = processorOptions.outputRate;
    this.targetMs = 160;
    this.generation = 0;
    this.meterCountdown = 0;
    this.reset();
    this.port.onmessage = ({ data }) => {
      if (data.type === 'reset') {
        this.generation = data.generation;
        this.reset();
        this.notify('reset');
      } else if (data.type === 'audio') {
        this.port.postMessage({ type: 'ack', bytes: data.buffer.byteLength });
        if (data.generation === this.generation) this.enqueue(data.buffer);
      } else if (data.type === 'complete' && data.generation === this.generation) {
        const tail = this.turns[this.turns.length - 1];
        if (tail) tail.complete = true;
      }
    };
  }

  notify(type, fields = {}) {
    this.port.postMessage({ type, generation: this.generation, targetMs: this.targetMs, ...fields });
  }

  reset() {
    this.turns = [];
    this.length = 0;
    this.highWater = false;
    this.phase = 0;
  }

  enqueue(buffer) {
    if (!buffer.byteLength) return;
    const samples = buffer.byteLength / 2;
    // Transferred PCM blocks grow the FIFO without overwriting unread samples.
    if (samples % 1 || this.length + samples > this.rate * 60) {
      this.notify('overflow', { bufferedMs: Math.round(this.length * 1000 / this.rate) });
      return;
    }
    let turn = this.turns[this.turns.length - 1];
    if (!turn || turn.complete) {
      turn = { head: null, tail: null, remaining: 0, complete: false, rendering: false,
        started: false, underruns: 0, stalledAt: null };
      this.turns.push(turn);
    }
    const block = { pcm: new DataView(buffer), index: 0, next: null };
    if (turn.tail) turn.tail.next = block;
    else turn.head = block;
    turn.tail = block;
    turn.remaining += samples;
    this.length += samples;
    if (!this.highWater && this.length > this.rate * 5) {
      this.highWater = true;
      this.notify('capacity', { bufferedMs: Math.round(this.length * 1000 / this.rate) });
    }
  }

  process(_inputs, outputs) {
    const output = outputs[0][0];
    let energy = 0;
    let i = 0;
    while (i < output.length && this.turns.length) {
      const turn = this.turns[0];
      const now = currentTime + i / sampleRate;
      if (!turn.remaining && turn.complete) {
        this.turns.shift();
        this.phase = 0;
        if (!turn.underruns) this.targetMs = Math.max(160, this.targetMs - 20);
        if (!this.turns.length) this.notify('drained', { underruns: turn.underruns });
        continue;
      }
      if (!turn.rendering) {
        if (!turn.complete && turn.remaining < Math.ceil(this.rate * this.targetMs / 1000)) break;
        turn.rendering = true;
        if (!turn.started) {
          turn.started = true;
          this.notify('playing', { audioTime: now });
        } else {
          this.notify('rebuffered', { milliseconds: Math.round((now - turn.stalledAt) * 1000) });
        }
      }
      if (!turn.remaining) {
        turn.rendering = false;
        turn.stalledAt = now;
        turn.underruns++;
        this.targetMs = Math.min(320, this.targetMs + 40);
        this.notify('underrun', { underruns: turn.underruns });
        break;
      }
      // Integer phase preserves fractional sample position across PCM boundaries.
      while (i < output.length && turn.remaining) {
        const head = turn.head;
        const first = head.pcm.getInt16(head.index, true);
        const second = head.index + 2 < head.pcm.byteLength ? head.pcm.getInt16(head.index + 2, true)
          : head.next ? head.next.pcm.getInt16(0, true) : first;
        const value = (first + (second - first) * this.phase / sampleRate) / 32768;
        output[i++] = value;
        energy += value * value;
        this.phase += this.rate;
        while (this.phase >= sampleRate && turn.remaining) {
          this.phase -= sampleRate;
          turn.remaining--;
          this.length--;
          turn.head.index += 2;
          if (turn.head.index === turn.head.pcm.byteLength) {
            turn.head = turn.head.next;
            if (!turn.head) turn.tail = null;
          }
        }
      }
    }
    if (this.length < this.rate * 4) this.highWater = false;
    if (--this.meterCountdown <= 0) {
      this.notify('meter', { rms: Math.sqrt(energy / output.length) });
      this.meterCountdown = Math.max(1, Math.round(sampleRate / output.length / 30));
    }
    return true;
  }
}

registerProcessor('igwa-playback', AudioPlayback);
