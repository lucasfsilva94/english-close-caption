/**
 * Background service worker: coordinates the popup, the offscreen capture
 * document and the caption overlay in the captioned tab.
 */
import {
  MIN_COMPANION_VERSION,
  OUTDATED_COMPANION,
  episodeKey,
  type CaptionState,
  type CompanionRequest,
  type StreamCandidate,
  type OffscreenCommand,
  type OffscreenReport,
  type OverlayEvent,
  type OverlayRequest,
  type PopupRequest,
} from '@/utils/protocol';

const OFFSCREEN_PATH = '/offscreen.html';
const STATE_KEY = 'captionState';

const STREAMS_KEY = 'streamsByTab';
const MAX_STREAMS = 6;
const FORWARD_HEADERS = new Set(['referer', 'origin', 'user-agent', 'cookie', 'accept-language']);

const initialState = (): CaptionState => ({
  tabId: null,
  episode: null,
  connection: 'off',
  engine: null,
  translator: null,
  lookahead: null,
  offset: null,
  streams: 0,
  language: null,
  error: null,
});

const isPlaylistUrl = (url: string) => /\.m3u8(\?|#|$)/i.test(url);

export default defineBackground(() => {
  let state: CaptionState = initialState();
  let streamsByTab: Record<string, StreamCandidate[]> = {};
  // The worker can be suspended at any time; keep state in session storage.
  const loaded = chrome.storage.session.get([STATE_KEY, STREAMS_KEY]).then((data) => {
    if (data[STATE_KEY]) state = { ...initialState(), ...(data[STATE_KEY] as CaptionState) };
    if (data[STREAMS_KEY]) streamsByTab = data[STREAMS_KEY] as Record<string, StreamCandidate[]>;
  });

  // ---- HLS detection ---------------------------------------------------------
  // The player (often in a third-party iframe) fetches an .m3u8 playlist. We
  // remember it with the headers it was sent with (Referer, Cookie…), so the
  // companion can read the audio ahead of the player the same way.
  const tabEpisode = new Map<number, string | null>();
  const recentRequests = new Map<number, Map<string, Record<string, string>>>();
  const pendingHeaders = new Map<string, { url: string; tabId: number; headers: Record<string, string> }>();

  chrome.webRequest.onSendHeaders.addListener(
    (details) => {
      if (details.tabId < 0) return;
      const headers: Record<string, string> = {};
      for (const h of details.requestHeaders ?? []) {
        if (h.value && FORWARD_HEADERS.has(h.name.toLowerCase())) headers[h.name] = h.value;
      }
      pendingHeaders.set(details.requestId, { url: details.url, tabId: details.tabId, headers });
      if (pendingHeaders.size > 300) pendingHeaders.delete(pendingHeaders.keys().next().value!);
      // Remembered per tab so a playlist spotted by the page hook can be
      // matched to a request the tab really made (and get its headers).
      const recent = recentRequests.get(details.tabId) ?? new Map<string, Record<string, string>>();
      recent.delete(details.url);
      recent.set(details.url, headers);
      if (recent.size > 400) recent.delete(recent.keys().next().value!);
      recentRequests.set(details.tabId, recent);
    },
    { urls: ['<all_urls>'], types: ['xmlhttprequest', 'media', 'other'] },
    ['requestHeaders', 'extraHeaders'],
  );

  chrome.webRequest.onHeadersReceived.addListener(
    (details): undefined => {
      const sent = pendingHeaders.get(details.requestId);
      pendingHeaders.delete(details.requestId);
      if (!sent) return;
      const type = details.responseHeaders?.find((h) => h.name.toLowerCase() === 'content-type')?.value ?? '';
      noteForDiagnostics(sent.tabId, `${details.statusCode} ${details.type} ${type.split(';')[0]} ${details.url.slice(0, 160)}`);
      if (details.statusCode >= 400) return;
      if (!isPlaylistUrl(details.url) && !/mpegurl/i.test(type)) return;
      void loaded.then(() => addStream(sent.tabId, { url: details.url, headers: sent.headers }));
    },
    { urls: ['<all_urls>'], types: ['xmlhttprequest', 'media', 'other'] },
    ['responseHeaders'],
  );

  function onPlaylistSeen(tabId: number, msg: Extract<OverlayRequest, { type: 'playlist-seen' }>): void {
    if (msg.url) {
      const headers = recentRequests.get(tabId)?.get(msg.url);
      // Only URLs this tab actually requested: a page can't point us elsewhere.
      if (headers) addStream(tabId, { url: msg.url, headers });
      return;
    }
    if (msg.text) {
      let origin = '';
      try {
        origin = new URL(msg.frameUrl).origin;
      } catch {
        return;
      }
      // Playlist built in memory by the player: its segment URLs are absolute.
      let hash = 0;
      for (let i = 0; i < msg.text.length; i++) hash = (hash * 31 + msg.text.charCodeAt(i)) | 0;
      addStream(tabId, {
        url: `${msg.frameUrl.split('#')[0]}#ecc-playlist-${(hash >>> 0).toString(16)}`,
        headers: { Referer: msg.frameUrl, Origin: origin, 'User-Agent': navigator.userAgent },
        text: msg.text,
      });
    }
  }

  // ---- diagnostics: what the captured tab loaded, when no stream turns up -----
  const diagnostics = new Map<number, string[]>();
  let diagnosticTimer: ReturnType<typeof setTimeout> | undefined;

  function noteForDiagnostics(tabId: number, line: string): void {
    const list = diagnostics.get(tabId) ?? [];
    list.push(line);
    if (list.length > 60) list.shift();
    diagnostics.set(tabId, list);
  }

  function scheduleDiagnostics(): void {
    clearTimeout(diagnosticTimer);
    diagnosticTimer = setTimeout(() => {
      if (state.tabId === null || state.connection !== 'open' || state.streams > 0) return;
      sendToCompanion({ type: 'diagnostic', requests: diagnostics.get(state.tabId) ?? [] });
    }, 25_000);
  }

  function addStream(tabId: number, candidate: StreamCandidate): void {
    const list = streamsByTab[tabId] ?? [];
    if (list.some((c) => c.url === candidate.url) || list.length >= MAX_STREAMS) return;
    list.push(candidate);
    streamsByTab[tabId] = list;
    chrome.storage.session.set({ [STREAMS_KEY]: streamsByTab }).catch(() => {});
    if (tabId === state.tabId) {
      setState({ streams: list.length });
      if (state.connection === 'open') sendToCompanion({ type: 'stream', ...candidate });
    }
  }

  function clearStreams(tabId: number): void {
    delete streamsByTab[tabId];
    chrome.storage.session.set({ [STREAMS_KEY]: streamsByTab }).catch(() => {});
  }

  function sendToCompanion(payload: CompanionRequest): void {
    void toOffscreen({ target: 'offscreen', type: 'send', payload });
  }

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
    setState({ ...initialState(), tabId, episode, connection: 'connecting', streams: (streamsByTab[tabId] ?? []).length });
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
        // (A fresh hello right after 'open' sets the outdated-app error again if needed.)
        setState({ connection: msg.state, ...(msg.state === 'open' ? { error: null } : {}) });
        if (msg.state === 'open' && state.tabId !== null) {
          // Playlists the player loaded before captions were switched on.
          for (const candidate of streamsByTab[state.tabId] ?? []) sendToCompanion({ type: 'stream', ...candidate });
          scheduleDiagnostics();
        }
        break;
      case 'companion': {
        const ev = msg.event;
        if (ev.type === 'hello') {
          setState({
            engine: { state: ev.state, model: ev.model, device: ev.device, warning: ev.warning },
            translator: ev.translator ?? null,
            ...((ev.version ?? 0) < MIN_COMPANION_VERSION ? { error: OUTDATED_COMPANION } : {}),
          });
        } else if (ev.type === 'status') {
          setState({ engine: { state: ev.state, model: ev.model, device: ev.device, warning: ev.warning } });
        } else if (ev.type === 'translator') {
          setState({ translator: { state: ev.state, message: ev.message, target: ev.target, local: ev.local } });
        } else if (ev.type === 'lookahead') {
          const { type: _type, ...info } = ev;
          setState({ lookahead: info });
        } else if (ev.type === 'language') {
          setState({ language: ev.lang });
        } else if (ev.type === 'error') {
          setState({ error: ev.message });
        } else if (state.tabId !== null) {
          if (ev.type === 'offset' || (ev.type === 'transcript' && ev.offset !== state.offset)) {
            setState({ offset: ev.offset });
          }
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
          case 'playlist-seen':
            // From any tab: the player may load before captions are switched on.
            if (sender.tab?.id != null) onPlaylistSeen(sender.tab.id, msg);
            sendResponse({ ok: true });
            break;
          case 'hotkey':
            if (fromCaptionedTab) toTab(state.tabId!, { type: 'hotkey', action: msg.action });
            sendResponse({ ok: fromCaptionedTab });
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
      const episode = episodeKey(info.url);
      // Playlists belong to the episode that loaded them (the new page's
      // player requests its own after this event). Query/hash changes on the
      // same episode keep them.
      const previous = tabEpisode.get(tabId);
      tabEpisode.set(tabId, episode);
      if (previous !== undefined && previous !== episode) {
        clearStreams(tabId);
        diagnostics.delete(tabId);
      }
      if (tabId !== state.tabId) return;
      if (episode === state.episode) return;
      setState({ episode, streams: 0, lookahead: null, offset: null });
      sendToCompanion({ type: 'episode', episode });
    });
  });

  chrome.tabs.onRemoved.addListener((tabId) => {
    void loaded.then(() => {
      clearStreams(tabId);
      recentRequests.delete(tabId);
      diagnostics.delete(tabId);
      if (tabId === state.tabId) void stop();
    });
  });
});
