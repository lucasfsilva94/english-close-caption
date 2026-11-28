import { defineConfig } from 'wxt';

// https://wxt.dev/api/config.html
export default defineConfig({
  manifest: {
    name: 'English CC',
    description: 'Legendas em inglês ao vivo para animes dublados, geradas pelo Whisper no seu PC.',
    // webRequest: spot the player's HLS playlist (read-only, nothing is blocked).
    permissions: ['tabCapture', 'offscreen', 'storage', 'activeTab', 'webRequest'],
    // The video player usually lives in a third-party iframe, so the caption
    // overlay must be able to run in any frame.
    host_permissions: ['<all_urls>'],
    action: { default_title: 'English CC' },
  },
  // We load the unpacked build in Brave/Chrome ourselves.
  webExt: { disabled: true },
});
