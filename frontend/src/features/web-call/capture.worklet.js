/* global AudioWorkletProcessor, registerProcessor */
class PcmCapture extends AudioWorkletProcessor {
  constructor() {
    super();
    this.pcm = new Int16Array(960);
    this.offset = 0;
  }

  process(inputs) {
    const channel = inputs[0]?.[0];
    if (!channel) return true;
    for (const sample of channel) {
      this.pcm[this.offset++] = Math.max(-32768, Math.min(32767, sample * 32768));
      if (this.offset === this.pcm.length) {
        this.port.postMessage(this.pcm.buffer, [this.pcm.buffer]);
        this.pcm = new Int16Array(960);
        this.offset = 0;
      }
    }
    return true;
  }
}

registerProcessor('sim-pcm-capture', PcmCapture);
