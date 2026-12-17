// 麥克風擷取：getUserMedia → AudioWorklet（pcm-worklet.js）→ 每 chunkMs 一包 PCM16。

export class MicPermissionError extends Error {}

export async function openMicrophone(): Promise<MediaStream> {
  if (!navigator.mediaDevices?.getUserMedia) {
    throw new MicPermissionError('這個瀏覽器不支援錄音（需要 https 或 localhost，並使用新版 Chrome / Edge / Firefox / Safari）');
  }
  try {
    return await navigator.mediaDevices.getUserMedia({
      audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
    });
  } catch (e) {
    const name = (e as DOMException).name;
    if (name === 'NotAllowedError' || name === 'SecurityError') {
      throw new MicPermissionError('沒有麥克風權限：請在網址列左邊的圖示允許使用麥克風，再重新開始');
    }
    if (name === 'NotFoundError') throw new MicPermissionError('找不到麥克風，請確認已經接上');
    throw new MicPermissionError(`無法開啟麥克風：${(e as Error).message}`);
  }
}

export interface CaptureOptions {
  targetRate: number;
  chunkMs: number;
  onChunk: (pcm: ArrayBuffer) => void;
  onLevel: (rms: number) => void;
}

export class AudioCapture {
  private ctx: AudioContext | null = null;
  private node: AudioWorkletNode | null = null;
  private source: MediaStreamAudioSourceNode | null = null;
  private flushWaiter: (() => void) | null = null;

  constructor(private stream: MediaStream, private opts: CaptureOptions) {}

  async start(): Promise<void> {
    // 先試著直接用目標取樣率開 AudioContext（瀏覽器會用高品質的方式重新取樣）；
    // 有些瀏覽器（Firefox）不允許麥克風接到不同取樣率的 context，就改用預設取樣率，由 worklet 轉換。
    try {
      await this.build(new AudioContext({ sampleRate: this.opts.targetRate }));
    } catch {
      await this.teardown();
      await this.build(new AudioContext());
    }
  }

  private async build(ctx: AudioContext): Promise<void> {
    this.ctx = ctx;
    await ctx.audioWorklet.addModule('/pcm-worklet.js');
    this.source = ctx.createMediaStreamSource(this.stream);
    this.node = new AudioWorkletNode(ctx, 'pcm-processor', {
      processorOptions: { targetRate: this.opts.targetRate, chunkMs: this.opts.chunkMs },
    });
    this.node.port.onmessage = (e) => {
      if (e.data.pcm) {
        this.opts.onChunk(e.data.pcm);
        this.opts.onLevel(e.data.level);
      }
      if (e.data.flushed && this.flushWaiter) this.flushWaiter();
    };
    this.source.connect(this.node);
    // worklet 不接到喇叭也要能執行：接一個音量 0 的節點到輸出
    const mute = ctx.createGain();
    mute.gain.value = 0;
    this.node.connect(mute).connect(ctx.destination);
    if (ctx.state === 'suspended') await ctx.resume();
  }

  /** 把 worklet 裡不足一包的剩餘音訊送出來（停止前呼叫）。 */
  async flush(timeoutMs = 1000): Promise<void> {
    if (!this.node) return;
    await new Promise<void>((resolve) => {
      const t = setTimeout(resolve, timeoutMs);
      this.flushWaiter = () => { clearTimeout(t); resolve(); };
      this.node!.port.postMessage('flush');
    });
    this.flushWaiter = null;
  }

  private async teardown(): Promise<void> {
    this.source?.disconnect();
    this.node?.disconnect();
    if (this.node) this.node.port.onmessage = null;
    if (this.ctx && this.ctx.state !== 'closed') await this.ctx.close().catch(() => {});
    this.ctx = this.node = this.source = null;
  }

  async stop(): Promise<void> {
    await this.teardown();
    this.stream.getTracks().forEach((t) => t.stop());
  }
}
