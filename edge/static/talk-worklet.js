const FRAME_BYTES = 160;
const TARGET_RATE = 8000;

function buildAlawTable() {
  const SEG_ENDS = [0x1f, 0x3f, 0x7f, 0xff, 0x1ff, 0x3ff, 0x7ff, 0xfff];
  const table = new Uint8Array(65536);
  for (let u = 0; u < 65536; u++) {
    let s = u < 32768 ? u : u - 65536;
    s >>= 3;
    let mask;
    if (s >= 0) {
      mask = 0xd5;
    } else {
      mask = 0x55;
      s = -s - 1;
    }
    let seg = 8;
    for (let i = 0; i < 8; i++) if (s <= SEG_ENDS[i]) { seg = i; break; }
    if (seg >= 8) { table[u] = 0x7f ^ mask; continue; }
    const val = seg < 2 ? (s >> 1) & 0x0f : (s >> seg) & 0x0f;
    table[u] = ((seg << 4) | val) ^ mask;
  }
  return table;
}

class TalkProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.alaw = buildAlawTable();
    this.ratio = sampleRate / TARGET_RATE;
    this.pos = 0;
    this.tail = new Float32Array(0);
    this.out = new Uint8Array(FRAME_BYTES);
    this.filled = 0;
    this.peak = 0;
    this.muted = true;
    this.gain = 1;
    this.port.onmessage = (e) => {
      if (!e.data) return;
      if (e.data.type === "mute") this.muted = !!e.data.value;
      else if (e.data.type === "gain")
        this.gain = Math.max(0.1, Math.min(8, Number(e.data.value) || 1));
    };
  }

  process(inputs) {
    const ch = inputs[0] && inputs[0][0];
    if (!ch) return true;

    const buf = new Float32Array(this.tail.length + ch.length);
    buf.set(this.tail, 0);
    buf.set(ch, this.tail.length);

    let p = this.pos;
    while (p + this.ratio <= buf.length) {
      const start = p | 0;
      const end = Math.min(buf.length, Math.ceil(p + this.ratio));
      let sum = 0;
      for (let i = start; i < end; i++) sum += buf[i];
      let v = sum / (end - start || 1);

      const a = Math.abs(v);
      if (a > this.peak) this.peak = a;
      if (this.muted) v = 0;
      else if (this.gain !== 1) {
        v = Math.tanh(v * this.gain);
      }

      let s = Math.round(v * 32767);
      if (s > 32767) s = 32767; else if (s < -32768) s = -32768;
      this.out[this.filled++] = this.alaw[s < 0 ? s + 65536 : s];

      if (this.filled === FRAME_BYTES) {
        const frame = this.out.slice(0);
        this.port.postMessage({ type: "audio", frame: frame.buffer, peak: this.peak },
                              [frame.buffer]);
        this.peak = 0;
        this.filled = 0;
      }
      p += this.ratio;
    }

    const consumed = p | 0;
    this.tail = buf.slice(consumed);
    this.pos = p - consumed;
    return true;
  }
}

registerProcessor("talk-processor", TalkProcessor);
