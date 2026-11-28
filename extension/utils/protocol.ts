/** Messages exchanged with the companion app and between extension parts. */

export const COMPANION_URL = 'ws://127.0.0.1:8765';

// ---- companion -> extension -------------------------------------------
export type EngineState = 'loading' | 'ready' | 'error';

export interface EngineInfo {
  state: EngineState;
  model: string;
  device: string;
  warning?: string | null;
}

export interface TranslatorInfo {
  state: 'ok' | 'missing-key' | 'error' | 'unknown';
  message: string | null;
  target: string;
}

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

export type CompanionEvent =
  | ({ type: 'hello'; version: number; translator: TranslatorInfo } & EngineInfo)
  | ({ type: 'status' } & EngineInfo)
  | ({ type: 'translator' } & TranslatorInfo)
  | { type: 'partial'; id: string; start?: number; now?: number; text: string }
  | { type: 'final'; id: string; start: number; end: number; now: number; text: string; words: Word[] }
  | { type: 'translation'; id: string; pt: string }
  | { type: 'transcript'; episode: string | null; lines: TimedLine[] }
  | { type: 'language'; lang: string }
  | { type: 'usage'; count: number | null; limit: number | null }
  | { type: 'error'; message: string }
  | { type: 'pong' };

/** Extension -> companion text messages (besides start/stop). */
export type CompanionRequest =
  | { type: 'line-timed'; id: string; vs: number; ve: number }
  | { type: 'get-transcript' }
  | { type: 'episode'; episode: string | null };

// ---- extension-internal ------------------------------------------------
export type ConnectionState = 'off' | 'connecting' | 'open' | 'closed';

/** What the background keeps about the captioned tab. */
export interface CaptionState {
  tabId: number | null;
  episode: string | null;
  connection: ConnectionState;
  engine: EngineInfo | null;
  translator: TranslatorInfo | null;
  language: string | null;
  error: string | null;
}

/** Events the overlay (content script) receives. */
export type OverlayEvent =
  | { type: 'state'; state: CaptionState }
  | { type: 'caption'; event: CompanionEvent };

/** Content script -> background. */
export type OverlayRequest =
  | { type: 'overlay-hello' }
  | { type: 'to-companion'; payload: CompanionRequest };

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
  /** Portuguese line always visible (otherwise only on hover / while T is toggled). */
  showPt: boolean;
}
export const DEFAULT_SETTINGS: Settings = { showPt: false };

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
