class AudioPlayback extends AudioWorkletProcessor {
  constructor({ processorOptions }) {
    super();
    const { outputRate } = processorOptions;
    this.ratio = outputRate / sampleRate;
    this.samples = new Float32Array(outputRate * 5);
    this.prebuffer = Math.ceil(outputRate * .032);
    this.generation = 0;
    this.meterCountdown = 0;
    this.reset();
    this.port.onmessage = ({ data }) => {
      if (data.type === 'reset') {
        this.generation = data.generation;
        this.reset();
        this.port.postMessage({ type: 'reset', generation: this.generation });
      } else if (data.type === 'complete' && data.generation === this.generation) {
        this.complete = true;
      } else if (data.type === 'audio') {
        this.port.postMessage({ type: 'ack' });
        if (data.generation === this.generation) this.enqueue(data.buffer);
      }
    };
  }

  reset() {
    this.read = 0;
    this.length = 0;
    this.fraction = 0;
    this.complete = false;
    this.started = false;
    this.rendering = false;
  }

  enqueue(buffer) {
    const frame = new DataView(buffer);
    const capacity = this.samples.length;
    const overlap = Math.max(0, this.length + frame.byteLength / 2 - capacity);
    this.read = (this.read + overlap) % capacity;
    this.length -= overlap;
    let write = (this.read + this.length) % capacity;
    for (let offset = 0; offset < frame.byteLength; offset += 2) {
      this.samples[write] = frame.getInt16(offset, true) / 32768;
      write = (write + 1) % capacity;
      this.length++;
    }
  }

  process(_inputs, outputs) {
    const output = outputs[0][0];
    const capacity = this.samples.length;
    let energy = 0;
    if (!this.rendering && (this.length >= this.prebuffer || (this.complete && this.length))) this.rendering = true;
    if (this.rendering && !this.started) {
      this.started = true;
      this.port.postMessage({ type: 'playing', generation: this.generation, audioTime: currentTime });
    }
    for (let i = 0; i < output.length && this.rendering; i++) {
      if (!this.length) {
        this.rendering = false;
        this.fraction = 0;
        break;
      }
      const first = this.samples[this.read];
      const second = this.length > 1 ? this.samples[(this.read + 1) % capacity] : first;
      const value = first + (second - first) * this.fraction;
      output[i] = value;
      energy += value * value;
      this.fraction += this.ratio;
      const used = Math.min(this.length, Math.floor(this.fraction));
      this.fraction -= used;
      this.read = (this.read + used) % capacity;
      this.length -= used;
    }
    if (this.complete && !this.length && this.started) {
      this.complete = false;
      this.started = false;
      this.port.postMessage({ type: 'drained', generation: this.generation });
    }
    if (--this.meterCountdown <= 0) {
      this.port.postMessage({ type: 'meter', rms: Math.sqrt(energy / output.length), generation: this.generation });
      this.meterCountdown = Math.max(1, Math.round(sampleRate / output.length / 30));
    }
    return true;
  }
}

registerProcessor('igwa-playback', AudioPlayback);
