class AudioCapture extends AudioWorkletProcessor {
  constructor({ processorOptions }) {
    super();
    const { inputRate, chunkMs } = processorOptions;
    this.ratio = sampleRate / inputRate;
    this.size = inputRate * chunkMs / 1000;
    this.active = false;
    this.pending = 0;
    this.reset();
    this.port.onmessage = ({ data }) => {
      if (data === 'ack') {
        this.pending = Math.max(0, this.pending - 1);
        return;
      }
      this.active = data.active;
      this.reset();
    };
  }

  reset() {
    this.available = this.ratio;
    this.sum = 0;
    this.position = 0;
    this.energy = 0;
    this.frame = new DataView(new ArrayBuffer(this.size * 2));
  }

  process(inputs) {
    const input = inputs[0]?.[0];
    if (!input || !this.active) return true;
    // Integrate source samples across fractional output intervals.
    for (const sample of input) {
      let remaining = 1;
      while (remaining > 1e-8) {
        const weight = Math.min(this.available, remaining);
        this.sum += sample * weight;
        this.available -= weight;
        remaining -= weight;
        if (this.available > 1e-8) continue;
        const value = Math.max(-1, Math.min(1, this.sum / this.ratio));
        this.available = this.ratio;
        this.sum = 0;
        this.frame.setInt16(this.position++ * 2, Math.round(value * (value < 0 ? 32768 : 32767)), true);
        this.energy += value * value;
        if (this.position === this.size) {
          if (this.pending < 8) {
            this.pending++;
            this.port.postMessage({ buffer: this.frame.buffer, rms: Math.sqrt(this.energy / this.size) },
              [this.frame.buffer]);
          }
          this.frame = new DataView(new ArrayBuffer(this.size * 2));
          this.position = 0;
          this.energy = 0;
        }
      }
    }
    return true;
  }
}

registerProcessor('igwa-capture', AudioCapture);
