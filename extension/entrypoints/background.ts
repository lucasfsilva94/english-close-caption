/**
 * Background service worker: coordinates the popup, the offscreen capture
 * document and the caption overlay in the captioned tab.
 */
import {
  episodeKey,
  type CaptionState,
  type OffscreenCommand,
  type OffscreenReport,
  type OverlayEvent,
  type OverlayRequest,
  type PopupRequest,
} from '@/utils/protocol';

const OFFSCREEN_PATH = '/offscreen.html';
const STATE_KEY = 'captionState';

const initialState = (): CaptionState => ({
  tabId: null,
  episode: null,
  connection: 'off',
  engine: null,
  translator: null,
  language: null,
  error: null,
});

export default defineBackground(() => {
  let state: CaptionState = initialState();
  // The worker can be suspended at any time; keep state in session storage.
  const loaded = chrome.storage.session.get(STATE_KEY).then((data) => {
    if (data[STATE_KEY]) state = { ...initialState(), ...(data[STATE_KEY] as CaptionState) };
  });

  function setState(patch: Partial<CaptionState>): void {
    state = { ...state, ...patch };
    chrome.storage.session.set({ [STATE_KEY]: state }).catch(() => {});
    if (state.tabId !== null) toTab(state.tabId, { type: 'state', state });
  }

  function toTab(tabId: number, event: OverlayEvent): void {
    // Reaches every frame of the tab; the frame that holds the video renders it.
    chrome.tabs.sendMessage(tabId, event).catch(() => {
      /* content script not injected yet (page loading) */
    });
  }

  async function ensureOffscreen(): Promise<void> {
    const contexts = await chrome.runtime.getContexts({
      contextTypes: [chrome.runtime.ContextType.OFFSCREEN_DOCUMENT],
      documentUrls: [chrome.runtime.getURL(OFFSCREEN_PATH)],
    });
    if (contexts.length > 0) return;
    await chrome.offscreen.createDocument({
      url: OFFSCREEN_PATH,
      reasons: [chrome.offscreen.Reason.USER_MEDIA],
      justification: 'Capturar o áudio da aba para gerar legendas com o Whisper local.',
    });
  }

  async function toOffscreen(command: OffscreenCommand): Promise<{ ok: boolean; error?: string }> {
    // The document may still be booting right after createDocument.
    for (let attempt = 0; attempt < 5; attempt++) {
      try {
        return await chrome.runtime.sendMessage(command);
      } catch {
        await new Promise((r) => setTimeout(r, 100));
      }
    }
    return { ok: false, error: 'O documento de captura não respondeu.' };
  }

  async function start(tabId: number, streamId: string): Promise<CaptionState> {
    if (state.tabId !== null && state.tabId !== tabId) await stop();
    const tab = await chrome.tabs.get(tabId);
    const episode = episodeKey(tab.url);
    setState({ ...initialState(), tabId, episode, connection: 'connecting' });
    await ensureOffscreen();
    const res = await toOffscreen({ target: 'offscreen', type: 'start', streamId, language: 'auto', episode });
    if (!res?.ok) setState({ connection: 'off', error: res?.error ?? 'Falha ao iniciar a captura.' });
    return state;
  }

  async function stop(): Promise<CaptionState> {
    const tabId = state.tabId;
    await toOffscreen({ target: 'offscreen', type: 'stop' }).catch(() => {});
    await chrome.offscreen.closeDocument().catch(() => {});
    state = initialState();
    await chrome.storage.session.set({ [STATE_KEY]: state });
    if (tabId !== null) toTab(tabId, { type: 'state', state });
    return state;
  }

  function onOffscreen(msg: OffscreenReport): void {
    switch (msg.type) {
      case 'connection':
        setState({ connection: msg.state, ...(msg.state === 'open' ? { error: null } : {}) });
        break;
      case 'companion': {
        const ev = msg.event;
        if (ev.type === 'hello') {
          setState({
            engine: { state: ev.state, model: ev.model, device: ev.device, warning: ev.warning },
            translator: ev.translator,
          });
        } else if (ev.type === 'status') {
          setState({ engine: { state: ev.state, model: ev.model, device: ev.device, warning: ev.warning } });
        } else if (ev.type === 'translator') {
          setState({ translator: { state: ev.state, message: ev.message, target: ev.target } });
        } else if (ev.type === 'language') {
          setState({ language: ev.lang });
        } else if (ev.type === 'error') {
          setState({ error: ev.message });
        } else if (state.tabId !== null) {
          toTab(state.tabId, { type: 'caption', event: ev });
        }
        break;
      }
      case 'capture-ended':
        void stop();
        break;
      case 'error':
        setState({ error: msg.message, connection: 'off' });
        break;
    }
  }

  chrome.runtime.onMessage.addListener(
    (msg: PopupRequest | OverlayRequest | OffscreenReport, sender, sendResponse) => {
      if ('source' in msg && msg.source === 'offscreen') {
        void loaded.then(() => onOffscreen(msg));
        return;
      }
      if ('target' in msg) return; // command meant for the offscreen document

      void loaded.then(async () => {
        const fromCaptionedTab = sender.tab?.id != null && sender.tab.id === state.tabId;
        switch (msg.type) {
          case 'get-state':
            sendResponse(state);
            break;
          case 'overlay-hello':
            // A frame (re)loaded inside the captioned tab: tell it the state.
            sendResponse(fromCaptionedTab ? state : null);
            break;
          case 'to-companion':
            if (fromCaptionedTab) await toOffscreen({ target: 'offscreen', type: 'send', payload: msg.payload });
            sendResponse({ ok: fromCaptionedTab });
            break;
          case 'start':
            sendResponse(await start(msg.tabId, msg.streamId));
            break;
          case 'stop':
            sendResponse(await stop());
            break;
        }
      });
      return true;
    },
  );

  // Next episode in the same tab: switch the cache to it.
  chrome.tabs.onUpdated.addListener((tabId, info) => {
    if (!info.url) return;
    void loaded.then(() => {
      if (tabId !== state.tabId) return;
      const episode = episodeKey(info.url);
      if (episode === state.episode) return;
      setState({ episode });
      void toOffscreen({ target: 'offscreen', type: 'send', payload: { type: 'episode', episode } });
    });
  });

  chrome.tabs.onRemoved.addListener((tabId) => {
    void loaded.then(() => {
      if (tabId === state.tabId) void stop();
    });
  });
});
