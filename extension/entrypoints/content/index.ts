/**
 * Runs in every frame. Only a frame that contains a real video player draws
 * the overlay (on anisuge the player sits in a third-party iframe), but every
 * frame listens for the hotkeys, since focus can be in any of them.
 *
 * Keys (ignored while typing, and only while captions are on):
 *   T  Portuguese always visible      A  auto-pause at the end of each line
 *   R  repeat the current line        C  hide/show captions
 *   [  slower    ]  faster            Space  play/pause (only with auto-pause on)
 */
import {
  DEFAULT_SETTINGS,
  SETTINGS_KEY,
  loadSettings,
  saveSettings,
  translateModeOf,
  type CaptionState,
  type HotkeyAction,
  type OverlayEvent,
  type OverlayRequest,
  type Settings,
} from '@/utils/protocol';
import { CaptionOverlay } from './overlay';

const MIN_WIDTH = 320;
const MIN_HEIGHT = 180;

export default defineContentScript({
  matches: ['<all_urls>'],
  allFrames: true,
  matchAboutBlank: true,
  runAt: 'document_idle',
  main() {
    let overlay: CaptionOverlay | null = null;
    let state: CaptionState | null = null;
    let settings: Settings = DEFAULT_SETTINGS;
    const active = () => state?.tabId != null;

    const request = (msg: OverlayRequest) => chrome.runtime.sendMessage(msg).catch(() => {});
    const toCompanion = (payload: Extract<OverlayRequest, { type: 'to-companion' }>['payload']) => {
      if (state?.connection === 'open') request({ type: 'to-companion', payload });
    };

    /** The biggest visible video in this frame, if it looks like the player. */
    function findVideo(): HTMLVideoElement | null {
      let best: HTMLVideoElement | null = null;
      let bestArea = 0;
      for (const video of document.querySelectorAll('video')) {
        const r = video.getBoundingClientRect();
        if (r.width < MIN_WIDTH || r.height < MIN_HEIGHT) continue;
        const area = r.width * r.height;
        if (area > bestArea) {
          best = video;
          bestArea = area;
        }
      }
      return best;
    }

    function ensureOverlay(): CaptionOverlay | null {
      const video = findVideo();
      if (!video) {
        overlay?.detach();
        return null;
      }
      if (!overlay) {
        overlay = new CaptionOverlay({
          onLineTimed: (id, vs, ve) => toCompanion({ type: 'line-timed', id, vs, ve }),
          onPlayhead: (t, playing, rate) => toCompanion({ type: 'playhead', t, playing, rate }),
          lookup: (word, sentence) => toCompanion({ type: 'lookup', word, sentence }),
          translateLine: (id, en, context) => toCompanion({ type: 'translate-line', id, en, context }),
          saveWord: (item) => toCompanion({ type: 'save-word', ...item, episode: state?.episode ?? null }),
        });
        overlay.setSettings(settings);
      }
      if (state) overlay.setEpisode(state.episode);
      const isNew = overlay.attach(video);
      // A player that appears mid-session missed the transcript sent at start.
      if (isNew) {
        toCompanion({ type: 'translate-mode', ...translateModeOf(settings) });
        toCompanion({ type: 'get-transcript' });
      }
      return overlay;
    }

    function applyState(next: CaptionState | null): void {
      const wasOpen = state?.connection === 'open';
      state = next;
      // A new connection starts with the local translator; tell it if the viewer chose otherwise.
      if (!wasOpen && next?.connection === 'open' && overlay && settings.ptEngine !== 'local') {
        toCompanion({ type: 'translate-mode', ...translateModeOf(settings) });
      }
      if (!active()) {
        if (next) overlay?.showState(next);
        overlay?.detach();
        return;
      }
      ensureOverlay()?.showState(next!);
    }

    chrome.runtime.onMessage.addListener((msg: OverlayEvent) => {
      if (msg.type === 'state') applyState(msg.state);
      else if (msg.type === 'caption' && active()) ensureOverlay()?.handle(msg.event);
      else if (msg.type === 'hotkey' && active()) overlay?.hotkey(msg.action);
    });

    // ---- playlists spotted by the page-world hook (hls-hook.content.ts) -------
    window.addEventListener('message', (e) => {
      if (e.source !== window || typeof e.data !== 'object' || !e.data) return;
      const data = e.data as { __englishCC?: string; url?: unknown; text?: unknown };
      if (data.__englishCC === 'playlist' && typeof data.url === 'string') {
        void request({ type: 'playlist-seen', url: data.url, frameUrl: location.href });
      } else if (data.__englishCC === 'playlist-text' && typeof data.text === 'string') {
        void request({ type: 'playlist-seen', text: data.text, frameUrl: location.href });
      }
    });

    // ---- settings + hotkeys ---------------------------------------------------
    void loadSettings().then((s) => {
      settings = s;
      overlay?.setSettings(s);
    });
    chrome.storage.onChanged.addListener((changes, area) => {
      if (area !== 'local' || !changes[SETTINGS_KEY]) return;
      const prev = settings;
      settings = { ...DEFAULT_SETTINGS, ...(changes[SETTINGS_KEY].newValue as Partial<Settings>) };
      overlay?.setSettings(settings);
      if (overlay && JSON.stringify(translateModeOf(prev)) !== JSON.stringify(translateModeOf(settings))) {
        toCompanion({ type: 'translate-mode', ...translateModeOf(settings) });
      }
    });

    const isTyping = (target: EventTarget | null): boolean => {
      const el = target as HTMLElement | null;
      if (!el) return false;
      return el.isContentEditable || ['INPUT', 'TEXTAREA', 'SELECT'].includes(el.tagName);
    };

    const toggles: Record<string, keyof Pick<Settings, 'showPt' | 'autoPause' | 'hidden'>> = {
      t: 'showPt',
      a: 'autoPause',
      c: 'hidden',
    };
    const actions: Record<string, HotkeyAction> = { r: 'repeat', '[': 'slower', ']': 'faster' };

    window.addEventListener(
      'keydown',
      (e) => {
        if (!active() || e.ctrlKey || e.altKey || e.metaKey || isTyping(e.target)) return;
        const key = e.key.length === 1 ? e.key.toLowerCase() : e.key;
        let handled = true;
        if (key in toggles) {
          if (!e.repeat) {
            const name = toggles[key]!;
            void saveSettings({ [name]: !settings[name] });
          }
        } else if (key in actions) {
          if (!e.repeat) void request({ type: 'hotkey', action: actions[key]! });
        } else if (key === 'd') {
          // Saves the last ~45 s (audio, captions, log) for debugging missed lines.
          if (!e.repeat) void request({ type: 'to-companion', payload: { type: 'dump', note: location.href } });
        } else if (key === ' ' && settings.autoPause) {
          // With auto-pause on we own Space, wherever the focus is.
          if (!e.repeat) void request({ type: 'hotkey', action: 'play-pause' });
        } else {
          handled = false;
        }
        if (handled) {
          e.preventDefault();
          e.stopPropagation();
        }
      },
      true,
    );

    // The player is often created after load (and swapped when the episode
    // changes), so look for it again from time to time while active.
    setInterval(() => {
      if (active()) ensureOverlay();
    }, 1500);

    chrome.runtime
      .sendMessage({ type: 'overlay-hello' } satisfies OverlayRequest)
      .then((s: CaptionState | null) => applyState(s))
      .catch(() => {});
  },
});
