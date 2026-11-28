/**
 * Runs in the page's own JavaScript world (not the isolated one) so it can
 * see the player's network calls. Players often disguise the HLS playlist
 * (no .m3u8 in the URL, wrong content-type), so we look at the response
 * itself: every HLS playlist starts with "#EXTM3U".
 *
 * Only the URL is reported (to our isolated content script, via
 * postMessage). The background accepts it only if the tab really requested
 * that URL, so a page can't make the companion fetch arbitrary addresses.
 */
export default defineContentScript({
  matches: ['<all_urls>'],
  allFrames: true,
  matchAboutBlank: true,
  runAt: 'document_start',
  world: 'MAIN',
  main() {
    const MAGIC = '#EXTM3U';
    const reported = new Set<string>();

    /**
     * Some players decrypt the playlist themselves and hand it to hls.js as a
     * blob: URL. Then the URL is useless outside the page, so we send the
     * playlist text (its segment URLs are what the companion needs).
     */
    const report = (url: string, getText?: () => Promise<string>) => {
      try {
        const abs = new URL(url, location.href).href;
        if (reported.has(abs)) return;
        reported.add(abs);
        if (abs.startsWith('http')) {
          window.postMessage({ __englishCC: 'playlist', url: abs }, '*');
        } else if (getText && (abs.startsWith('blob:') || abs.startsWith('data:'))) {
          void getText().then((text) => {
            if (text.length < 2_000_000) window.postMessage({ __englishCC: 'playlist-text', text }, '*');
          });
        }
      } catch {
        /* ignore */
      }
    };

    const startsWithMagic = (bytes: Uint8Array): boolean => {
      // Skip a UTF-8 BOM / leading whitespace.
      let i = 0;
      while (i < bytes.length && (bytes[i] === 0xef || bytes[i] === 0xbb || bytes[i] === 0xbf || bytes[i]! <= 0x20)) i++;
      if (bytes.length - i < MAGIC.length) return false;
      for (let j = 0; j < MAGIC.length; j++) if (bytes[i + j] !== MAGIC.charCodeAt(j)) return false;
      return true;
    };

    // ---- fetch ----------------------------------------------------------------
    const origFetch = window.fetch;
    window.fetch = async function (this: unknown, ...args: Parameters<typeof fetch>) {
      const response = await origFetch.apply(this, args);
      try {
        if (response.ok && response.body) {
          // Peek at the first chunk of a copy, then let it go.
          const input = args[0];
          const url = response.url || (input instanceof Request ? input.url : String(input));
          const local = /^(blob|data):/.test(url);
          // A full copy only for blob:/data: URLs (small, in-memory); for
          // network responses, an unread copy would buffer the whole body.
          const full = local ? response.clone() : null;
          const reader = response.clone().body!.getReader();
          void reader.read().then(({ value }) => {
            if (value && startsWithMagic(value)) report(url, full ? () => full.text() : undefined);
            else full?.body?.cancel().catch(() => {});
            reader.cancel().catch(() => {});
          });
        }
      } catch {
        /* never break the page */
      }
      return response;
    } as typeof fetch;

    // ---- XMLHttpRequest ---------------------------------------------------------
    const origOpen = XMLHttpRequest.prototype.open;
    XMLHttpRequest.prototype.open = function (this: XMLHttpRequest, ...args: unknown[]) {
      this.addEventListener('load', () => {
        try {
          if (this.status >= 400) return;
          const url = this.responseURL || String(args[1]);
          const type = this.responseType;
          if (type === '' || type === 'text') {
            const text = this.responseText;
            if (typeof text === 'string' && text.trimStart().startsWith(MAGIC)) report(url, async () => text);
          } else if (type === 'arraybuffer' && this.response) {
            const buf = this.response as ArrayBuffer;
            if (startsWithMagic(new Uint8Array(buf, 0, Math.min(16, buf.byteLength)))) {
              report(url, async () => new TextDecoder().decode(buf));
            }
          }
        } catch {
          /* never break the page */
        }
      });
      return (origOpen as (...a: unknown[]) => void).apply(this, args);
    } as typeof XMLHttpRequest.prototype.open;
  },
});
