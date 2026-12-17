// AudioWorklet：把麥克風的 Float32 音訊轉成 provider 要的取樣率、mono、PCM16（little-endian），
// 每 chunkMs 毫秒交給主執行緒一包，並回報音量。
//
// 降取樣用「區間平均」（boxcar）：比直接取點少一些混疊，對語音辨識夠用。
// 如果 AudioContext 本身已經是目標取樣率（Chrome / Edge 可以直接開 16 kHz），就不用轉換。
class PcmProcessor extends AudioWorkletProcessor {
  constructor(options) {
    super();
    const { targetRate = 16000, chunkMs = 100 } = options.processorOptions || {};
    this.ratio = sampleRate / targetRate; // sampleRate 是 AudioWorkletGlobalScope 的全域變數
    this.chunkSamples = Math.round((targetRate * chunkMs) / 1000);
    this.out = new Int16Array(this.chunkSamples);
    this.outLen = 0;
    this.pos = 0; // 下一個輸出樣本在輸入串流中的位置（可以是小數）
    this.carry = new Float32Array(0); // 上一批還沒用完的輸入
    this.levelSum = 0;
    this.levelN = 0;
    this.port.onmessage = (e) => {
      if (e.data === 'flush') this.flush();
    };
  }

  push(v) {
    const s = Math.max(-1, Math.min(1, v));
    this.out[this.outLen++] = s < 0 ? s * 0x8000 : s * 0x7fff;
    this.levelSum += s * s;
    this.levelN++;
    if (this.outLen === this.chunkSamples) this.emit();
  }

  emit() {
    if (!this.outLen) return;
    const buf = this.out.slice(0, this.outLen).buffer;
    const level = this.levelN ? Math.sqrt(this.levelSum / this.levelN) : 0;
    this.port.postMessage({ pcm: buf, level }, [buf]);
    this.outLen = 0;
    this.levelSum = 0;
    this.levelN = 0;
  }

  flush() {
    this.emit();
    this.port.postMessage({ flushed: true });
  }

  process(inputs) {
    const ch = inputs[0] && inputs[0][0];
    if (!ch) return true;
    if (this.ratio === 1) {
      for (let i = 0; i < ch.length; i++) this.push(ch[i]);
      return true;
    }
    // 把上一批剩下的接在前面
    const input = new Float32Array(this.carry.length + ch.length);
    input.set(this.carry);
    input.set(ch, this.carry.length);
    let p = this.pos;
    while (p + this.ratio <= input.length) {
      const a = Math.floor(p);
      const b = Math.max(a + 1, Math.floor(p + this.ratio));
      let sum = 0;
      for (let i = a; i < b; i++) sum += input[i];
      this.push(sum / (b - a));
      p += this.ratio;
    }
    const keep = Math.floor(p);
    this.carry = input.slice(keep);
    this.pos = p - keep;
    return true;
  }
}

registerProcessor('pcm-processor', PcmProcessor);
