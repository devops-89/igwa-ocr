// Web Audio resamples the microphone to the context rate and mixes to mono.
class Pcm extends AudioWorkletProcessor {
  constructor() {
    super()
    this.buffer = new DataView(new ArrayBuffer(3200))
    this.offset = 0
    this.port.onmessage = () => {
      this.done = true
      if (this.offset) this.flush(Math.max(1280, this.offset))
      this.port.postMessage('drained')
    }
  }
  flush(length) {
    const data = this.buffer.buffer.slice(0, length)
    this.port.postMessage(data, [data])
    this.buffer = new DataView(new ArrayBuffer(3200))
    this.offset = 0
  }
  process(inputs) {
    if (this.done) return false
    for (const value of inputs[0][0] || []) {
      const x = Math.max(-1, Math.min(1, value))
      this.buffer.setInt16(this.offset, Math.round(x * (x < 0 ? 32768 : 32767)), true)
      this.offset += 2
      if (this.offset === 3200) this.flush(3200)
    }
    return true
  }
}
registerProcessor('pcm', Pcm)
