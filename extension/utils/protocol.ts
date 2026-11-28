/** Messages exchanged with the companion app and between extension parts. */

export const COMPANION_URL = 'ws://127.0.0.1:8765';
/** Companion protocol this extension needs (server.py PROTOCOL_VERSION). */
export const MIN_COMPANION_VERSION = 10;
export const OUTDATED_COMPANION =
  'App local desatualizado — clique no ícone CC da bandeja → Sair, e abra o start.bat de novo';

// ---- companion -> extension -------------------------------------------
export type EngineState = 'loading' | 'ready' | 'error';

export interface EngineInfo {
  state: EngineState;
  model: string;
  device: string;
  warning?: string | null;
}

/** state/message are DeepL's; local is the translator that runs on the PC. */
export interface TranslatorInfo {
  state: 'ok' | 'missing-key' | 'error' | 'unknown';
  message: string | null;
  target: string;
  local?: { state: 'idle' | 'loading' | 'ok' | 'error'; message: string | null };
}

/** Who translates to Portuguese: the model on the PC (free) or DeepL (better, spends quota). */
export type PtEngine = 'local' | 'deepl';

export interface Word {
  w: string;
  s: number;
  e: number;
}

/** A caption already placed on the video timeline (seconds of video time). */
export interface TimedLine {
  id: string;
  vs: number;
  ve: number;
  en: string;
  pt: string | null;
  words: Word[];
}

export interface LookaheadInfo {
  state: 'idle' | 'starting' | 'running' | 'done' | 'error' | 'not-english';
  message: string | null;
  duration: number;
  done: number;
  covered: [number, number][];
}

export interface VocabItem {
  id: number;
  word: string;
  word_pt: string | null;
  sentence: string;
  sentence_pt: string | null;
  episode: string | null;
  vs: number | null;
  created: number;
}

/** An HLS playlist the player requested, with the headers it used. */
export interface StreamCandidate {
  url: string;
  headers: Record<string, string>;
  /** Playlist content, when the page built it in memory (blob: URL). */
  text?: string;
}

export type CompanionEvent =
  | ({ type: 'hello'; version: number; translator: TranslatorInfo } & EngineInfo)
  | ({ type: 'status' } & EngineInfo)
  | ({ type: 'translator' } & TranslatorInfo)
  | { type: 'partial'; id: string; start?: number; now?: number; text: string }
  | { type: 'final'; id: string; start: number; end: number; now: number; text: string; words: Word[] }
  | { type: 'translation'; id: string; pt: string }
  /** Line times are playlist time; video time = playlist time - offset (null = not measured yet). */
  | { type: 'transcript'; episode: string | null; offset: number | null; lines: TimedLine[] }
  | { type: 'lines'; episode: string | null; lines: TimedLine[] }
  | { type: 'offset'; episode: string | null; offset: number }
  | ({ type: 'lookahead' } & LookaheadInfo)
  | { type: 'language'; lang: string }
  | { type: 'lookup-result'; word: string; sentence: string; pt: string | null }
  | { type: 'saved-word'; id: number; word: string; count: number }
  | { type: 'vocab'; count: number; items: VocabItem[] }
  /** Key D: the last stretch was saved for analysis (folder name, or why not). */
  | { type: 'dumped'; folder: string | null; error: string | null }
  | { type: 'usage'; count: number | null; limit: number | null }
  | { type: 'error'; message: string }
  | { type: 'pong' };

/** Extension -> companion text messages (besides start/stop). */
export type CompanionRequest =
  | { type: 'line-timed'; id: string; vs: number; ve: number }
  | { type: 'get-transcript' }
  | { type: 'episode'; episode: string | null }
  | ({ type: 'stream' } & StreamCandidate)
  | { type: 'playhead'; t: number; playing: boolean; rate: number }
  | { type: 'diagnostic'; requests: string[] }
  | { type: 'dump'; note: string }
  | { type: 'lookup'; word: string; sentence: string }
  /** Defaults: local engine (every line, free); with DeepL and all=false, only lines asked for with translate-line. */
  | { type: 'translate-mode'; engine: PtEngine; all: boolean }
  | { type: 'translate-line'; id: string; en: string; context: string }
  | {
      type: 'save-word';
      word: string;
      word_pt: string | null;
      sentence: string;
      sentence_pt: string | null;
      episode: string | null;
      vs: number | null;
    };

/** Keyboard actions; any frame can catch the key, the video's frame acts. */
export type HotkeyAction = 'repeat' | 'toggle-auto' | 'slower' | 'faster' | 'toggle-hidden' | 'play-pause';

// ---- extension-internal ------------------------------------------------
export type ConnectionState = 'off' | 'connecting' | 'open' | 'closed';

/** What the background keeps about the captioned tab. */
export interface CaptionState {
  tabId: number | null;
  episode: string | null;
  connection: ConnectionState;
  engine: EngineInfo | null;
  translator: TranslatorInfo | null;
  lookahead: LookaheadInfo | null;
  /** Playlist vs player clock, once matched (seconds). */
  offset: number | null;
  /** How many HLS playlists were seen in the tab. */
  streams: number;
  language: string | null;
  error: string | null;
}

/** Events the overlay (content script) receives. */
export type OverlayEvent =
  | { type: 'state'; state: CaptionState }
  | { type: 'caption'; event: CompanionEvent }
  | { type: 'hotkey'; action: HotkeyAction };

/** Content script -> background. */
export type OverlayRequest =
  | { type: 'overlay-hello' }
  /** The page's own code received an HLS playlist (spotted by content). */
  | { type: 'playlist-seen'; url?: string; text?: string; frameUrl: string }
  | { type: 'to-companion'; payload: CompanionRequest }
  | { type: 'hotkey'; action: HotkeyAction };

export type PopupRequest =
  | { type: 'get-state' }
  | { type: 'start'; tabId: number; streamId: string }
  | { type: 'stop' };

export type OffscreenCommand =
  | { target: 'offscreen'; type: 'start'; streamId: string; language: string; episode: string | null }
  | { target: 'offscreen'; type: 'send'; payload: CompanionRequest }
  | { target: 'offscreen'; type: 'stop' };

export type OffscreenReport =
  | { source: 'offscreen'; type: 'connection'; state: ConnectionState }
  | { source: 'offscreen'; type: 'companion'; event: CompanionEvent }
  | { source: 'offscreen'; type: 'capture-ended' }
  | { source: 'offscreen'; type: 'error'; message: string };

/** Settings shared through chrome.storage.local. */
export const SETTINGS_KEY = 'settings';
export interface Settings {
  /** Portuguese line always visible (otherwise only on hover). Key T. */
  showPt: boolean;
  /** Pause at the end of every line; Space continues. Key A. */
  autoPause: boolean;
  /** Captions hidden (status messages still show). Key C. */
  hidden: boolean;
  /** Highlight each word as it is spoken. */
  karaoke: boolean;
  /** Who translates to Portuguese. */
  ptEngine: PtEngine;
  /** DeepL only: translate every line ahead of time (spends quota); otherwise only lines you look at. */
  ptAll: boolean;
}
export const DEFAULT_SETTINGS: Settings = {
  showPt: false,
  autoPause: false,
  hidden: false,
  karaoke: true,
  ptEngine: 'local',
  ptAll: false,
};

/** Whether the companion needs to be told (it starts with the local engine, nothing ahead). */
export const translateModeOf = (s: Settings) => ({ engine: s.ptEngine, all: s.ptEngine === 'deepl' && s.ptAll });

export async function loadSettings(): Promise<Settings> {
  const data = await chrome.storage.local.get(SETTINGS_KEY);
  return { ...DEFAULT_SETTINGS, ...(data[SETTINGS_KEY] as Partial<Settings> | undefined) };
}

export async function saveSettings(patch: Partial<Settings>): Promise<Settings> {
  const next = { ...(await loadSettings()), ...patch };
  await chrome.storage.local.set({ [SETTINGS_KEY]: next });
  return next;
}

/** Episode identity: host + path of the page in the tab (query/hash dropped). */
export function episodeKey(url: string | undefined): string | null {
  if (!url) return null;
  try {
    const u = new URL(url);
    if (!u.protocol.startsWith('http')) return null;
    return (u.host + u.pathname).replace(/\/+$/, '');
  } catch {
    return null;
  }
}
