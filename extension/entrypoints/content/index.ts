/**
 * Runs in every frame. Only a frame that contains a real video player draws
 * the overlay (on anisuge the player sits in a third-party iframe).
 */
import type { CaptionState, OverlayEvent } from '@/utils/protocol';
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
    let active = false;
    let lastState: CaptionState | null = null;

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
        return overlay;
      }
      overlay ??= new CaptionOverlay();
      overlay.attach(video);
      return overlay;
    }

    function applyState(state: CaptionState | null): void {
      lastState = state;
      active = state?.tabId != null;
      if (!active) {
        if (state) overlay?.showState(state);
        overlay?.detach();
        return;
      }
      ensureOverlay()?.showState(state!);
    }

    chrome.runtime.onMessage.addListener((msg: OverlayEvent) => {
      if (msg.type === 'state') applyState(msg.state);
      else if (msg.type === 'caption' && active) ensureOverlay()?.handle(msg.event);
    });

    // The player is often created after load (and swapped when the episode
    // changes), so look for it again from time to time while active.
    setInterval(() => {
      if (active && lastState) ensureOverlay();
    }, 1500);

    chrome.runtime
      .sendMessage({ type: 'overlay-hello' })
      .then((state: CaptionState | null) => applyState(state))
      .catch(() => {});
  },
});
