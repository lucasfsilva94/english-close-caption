/**
 * Offscreen document: owns the tab audio capture and the WebSocket to the
 * companion app. Service workers can't use getUserMedia/AudioContext, so this
 * page exists only to do that.
 */
import {
  COMPANION_URL,
  type CompanionEvent,
  type ConnectionState,
  type OffscreenCommand,
  type OffscreenReport,
} from '@/utils/protocol';

const RECONNECT_MS = 2000;

let stream: MediaStream | null = null;
let ctx: AudioContext | null = null;
let worklet: AudioWorkletNode | null = null;
let ws: WebSocket | null = null;
let language = 'auto';
let episode: string | null = null;
let running = false;
let reconnectTimer: ReturnType<typeof setTimeout> | undefined;

type WithoutSource<T> = T extends unknown ? Omit<T, 'source'> : never;

function report(message: WithoutSource<OffscreenReport>): void {
  chrome.runtime.sendMessage({ source: 'offscreen', ...message }).catch(() => {
    /* background asleep or reloading; next event will retry */
  });
}

function setConnection(state: ConnectionState): void {
  report({ type: 'connection', state });
}

chrome.runtime.onMessage.addListener((msg: OffscreenCommand, _sender, sendResponse) => {
  if (msg?.target !== 'offscreen') return;
  if (msg.type === 'send') {
    if (msg.payload.type === 'episode') episode = msg.payload.episode;
    if (ws?.readyState === WebSocket.OPEN) ws.send(JSON.stringify(msg.payload));
    sendResponse({ ok: true });
    return;
  }
  if (msg.type === 'start') {
    episode = msg.episode;
    start(msg.streamId, msg.language).then(
      () => sendResponse({ ok: true }),
      (err: unknown) => {
        const message = err instanceof Error ? err.message : String(err);
        report({ type: 'error', message });
        sendResponse({ ok: false, error: message });
      },
    );
    return true; // async response
  }
  if (msg.type === 'stop') {
    stop();
    sendResponse({ ok: true });
  }
});

async function start(streamId: string, lang: string): Promise<void> {
  stop();
  running = true;
  language = lang;

  stream = await navigator.mediaDevices.getUserMedia({
    audio: {
      // Chrome-specific constraint for tab capture.
      mandatory: { chromeMediaSource: 'tab', chromeMediaSourceId: streamId },
    } as unknown as MediaTrackConstraints,
    video: false,
  });
  stream.getAudioTracks()[0]?.addEventListener('ended', () => {
    report({ type: 'capture-ended' });
    stop();
  });

  ctx = new AudioContext();
  const source = ctx.createMediaStreamSource(stream);
  // Capturing a tab mutes it; route the audio back to the speakers.
  source.connect(ctx.destination);

  await ctx.audioWorklet.addModule(chrome.runtime.getURL('/pcm-worklet.js'));
  worklet = new AudioWorkletNode(ctx, 'pcm-downsampler', {
    processorOptions: { targetRate: 16000 },
  });
  worklet.port.onmessage = (e: MessageEvent<ArrayBuffer>) => {
    if (ws?.readyState === WebSocket.OPEN) ws.send(e.data);
  };
  source.connect(worklet);
  await ctx.resume();

  connect();
}

function connect(): void {
  clearTimeout(reconnectTimer);
  if (!running) return;
  setConnection('connecting');
  const socket = new WebSocket(COMPANION_URL);
  socket.binaryType = 'arraybuffer';
  ws = socket;

  socket.onopen = () => {
    setConnection('open');
    socket.send(JSON.stringify({ type: 'start', language, episode, sampleRate: 16000 }));
  };
  socket.onmessage = (e: MessageEvent) => {
    if (typeof e.data !== 'string') return;
    try {
      report({ type: 'companion', event: JSON.parse(e.data) as CompanionEvent });
    } catch {
      /* ignore malformed message */
    }
  };
  socket.onclose = () => {
    if (ws !== socket) return;
    ws = null;
    setConnection('closed');
    if (running) reconnectTimer = setTimeout(connect, RECONNECT_MS);
  };
  socket.onerror = () => {
    /* onclose follows */
  };
}

function stop(): void {
  running = false;
  clearTimeout(reconnectTimer);
  if (ws) {
    const socket = ws;
    ws = null;
    if (socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify({ type: 'stop' }));
    socket.close();
  }
  worklet?.disconnect();
  worklet = null;
  ctx?.close().catch(() => {});
  ctx = null;
  stream?.getTracks().forEach((t) => t.stop());
  stream = null;
}
