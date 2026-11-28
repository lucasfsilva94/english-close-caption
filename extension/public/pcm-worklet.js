// AudioWorklet: mixes the tab audio to mono, downsamples it to 16 kHz and
// posts Int16 PCM chunks of 100 ms to the offscreen document.

class PcmDownsampler extends AudioWorkletProcessor {
  constructor(options) {
    super();
    const target = (options.processorOptions && options.processorOptions.targetRate) || 16000;
    this.chunk = Math.round(target / 10);
    this.ratio = sampleRate / target;
    this.pos = 0;
    this.acc = 0;
    this.accN = 0;
    this.out = new Int16Array(this.chunk);
    this.outLen = 0;
  }

  process(inputs) {
    const input = inputs[0];
    if (!input || input.length === 0 || !input[0]) return true;
    const channels = input.length;
    const frames = input[0].length;
    for (let i = 0; i < frames; i++) {
      let sample = 0;
      for (let c = 0; c < channels; c++) sample += input[c][i];
      // Box filter over the samples that fall into one output sample.
      this.acc += sample / channels;
      this.accN++;
      this.pos += 1;
      if (this.pos >= this.ratio) {
        this.pos -= this.ratio;
        const v = Math.max(-1, Math.min(1, this.acc / this.accN));
        this.acc = 0;
        this.accN = 0;
        this.out[this.outLen++] = v < 0 ? v * 0x8000 : v * 0x7fff;
        if (this.outLen === this.chunk) {
          this.port.postMessage(this.out.buffer, [this.out.buffer]);
          this.out = new Int16Array(this.chunk);
          this.outLen = 0;
        }
      }
    }
    return true;
  }
}

registerProcessor('pcm-downsampler', PcmDownsampler);
