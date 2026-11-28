/**
 * Runs in every frame. Only a frame that contains a real video player draws
 * the overlay (on anisuge the player sits in a third-party iframe), but every
 * frame listens for the hotkeys, since focus can be in any of them.
 */
import {
  DEFAULT_SETTINGS,
  SETTINGS_KEY,
  type CaptionState,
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
          onLineTimed: (id, vs, ve) => request({ type: 'to-companion', payload: { type: 'line-timed', id, vs, ve } }),
        });
        overlay.setShowPt(settings.showPt);
      }
      if (state) overlay.setEpisode(state.episode);
      const isNew = overlay.attach(video);
      // A player that appears mid-session missed the transcript sent at start.
      if (isNew && state?.connection === 'open') {
        request({ type: 'to-companion', payload: { type: 'get-transcript' } });
      }
      return overlay;
    }

    function applyState(next: CaptionState | null): void {
      state = next;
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
    });

    // ---- settings + hotkeys ---------------------------------------------------
    chrome.storage.local.get(SETTINGS_KEY).then((data) => {
      settings = { ...DEFAULT_SETTINGS, ...(data[SETTINGS_KEY] as Partial<Settings> | undefined) };
      overlay?.setShowPt(settings.showPt);
    });
    chrome.storage.onChanged.addListener((changes, area) => {
      if (area !== 'local' || !changes[SETTINGS_KEY]) return;
      settings = { ...DEFAULT_SETTINGS, ...(changes[SETTINGS_KEY].newValue as Partial<Settings>) };
      overlay?.setShowPt(settings.showPt);
    });

    const isTyping = (target: EventTarget | null): boolean => {
      const el = target as HTMLElement | null;
      if (!el) return false;
      return el.isContentEditable || ['INPUT', 'TEXTAREA', 'SELECT'].includes(el.tagName);
    };

    window.addEventListener(
      'keydown',
      (e) => {
        if (!active() || e.repeat || e.ctrlKey || e.altKey || e.metaKey || isTyping(e.target)) return;
        if (e.key === 't' || e.key === 'T') {
          e.stopPropagation();
          const next: Settings = { ...settings, showPt: !settings.showPt };
          void chrome.storage.local.set({ [SETTINGS_KEY]: next });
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
