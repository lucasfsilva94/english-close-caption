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

export interface Word {
  w: string;
  s: number;
  e: number;
}

export type CompanionEvent =
  | ({ type: 'hello'; version: number } & EngineInfo)
  | ({ type: 'status' } & EngineInfo)
  | { type: 'partial'; id: number; start?: number; text: string }
  | { type: 'final'; id: number; start: number; end: number; text: string; words: Word[] }
  | { type: 'language'; lang: string }
  | { type: 'error'; message: string }
  | { type: 'pong' };

// ---- extension-internal ------------------------------------------------
export type ConnectionState = 'off' | 'connecting' | 'open' | 'closed';

/** What the background keeps about the captioned tab. */
export interface CaptionState {
  tabId: number | null;
  connection: ConnectionState;
  engine: EngineInfo | null;
  language: string | null;
  error: string | null;
}

/** Events the overlay (content script) receives. */
export type OverlayEvent =
  | { type: 'state'; state: CaptionState }
  | { type: 'caption'; event: CompanionEvent };

export type PopupRequest =
  | { type: 'get-state' }
  | { type: 'start'; tabId: number; streamId: string }
  | { type: 'stop' };

export type OffscreenCommand =
  | { target: 'offscreen'; type: 'start'; streamId: string; language: string }
  | { target: 'offscreen'; type: 'stop' };

export type OffscreenReport =
  | { source: 'offscreen'; type: 'connection'; state: ConnectionState }
  | { source: 'offscreen'; type: 'companion'; event: CompanionEvent }
  | { source: 'offscreen'; type: 'capture-ended' }
  | { source: 'offscreen'; type: 'error'; message: string };
