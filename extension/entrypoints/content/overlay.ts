/**
 * Caption overlay drawn over a <video>. Lives in a shadow root so the site's
 * CSS can't touch it, and follows the video into fullscreen.
 */
import type { CaptionState, CompanionEvent } from '@/utils/protocol';

const STYLE = `
:host { all: initial; }
.root {
  position: fixed;
  pointer-events: none;
  z-index: 2147483647;
  font-family: 'Segoe UI', 'Inter', system-ui, sans-serif;
}
.status {
  position: absolute;
  top: 10px;
  left: 10px;
  max-width: 70%;
  padding: 4px 10px;
  border-radius: 999px;
  background: rgba(24, 24, 27, 0.82);
  color: #fafafa;
  font-size: 12px;
  line-height: 1.4;
}
.status[hidden], .captions[hidden] { display: none; }
.status .dot {
  display: inline-block;
  width: 7px;
  height: 7px;
  margin-right: 6px;
  border-radius: 50%;
  vertical-align: 1px;
  background: #a1a1aa;
}
.status.ok .dot { background: #22c55e; }
.status.warn .dot { background: #eab308; }
.status.bad .dot { background: #ef4444; }
.captions {
  position: absolute;
  left: 50%;
  bottom: 9%;
  transform: translateX(-50%);
  width: max-content;
  max-width: 86%;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 4px;
  text-align: center;
}
.line {
  padding: 0.12em 0.45em;
  border-radius: 6px;
  background: rgba(0, 0, 0, 0.72);
  color: #ffffff;
  line-height: 1.3;
  text-wrap: balance;
  text-shadow: 0 1px 2px rgba(0, 0, 0, 0.6);
}
.line.previous { color: rgba(255, 255, 255, 0.6); font-size: 0.78em; }
.line.partial { color: rgba(255, 255, 255, 0.78); font-style: italic; }
`;

type Tone = 'ok' | 'warn' | 'bad';

const MIN_SHOW_S = 2.5;
const MAX_SHOW_S = 6;

export class CaptionOverlay {
  private host: HTMLElement;
  private root: HTMLDivElement;
  private statusEl: HTMLDivElement;
  private captionsEl: HTMLDivElement;
  private video: HTMLVideoElement | null = null;
  private raf = 0;

  private previous = '';
  private current = '';
  private partial = '';
  private hideTimer: ReturnType<typeof setTimeout> | undefined;
  private statusTimer: ReturnType<typeof setTimeout> | undefined;

  constructor() {
    this.host = document.createElement('english-cc-overlay');
    const shadow = this.host.attachShadow({ mode: 'closed' });
    // Constructed stylesheets aren't blocked by a strict page CSP (inline <style> can be).
    const sheet = new CSSStyleSheet();
    sheet.replaceSync(STYLE);
    shadow.adoptedStyleSheets = [sheet];
    this.root = document.createElement('div');
    this.root.className = 'root';
    this.statusEl = document.createElement('div');
    this.statusEl.className = 'status';
    this.statusEl.hidden = true;
    this.captionsEl = document.createElement('div');
    this.captionsEl.className = 'captions';
    this.captionsEl.hidden = true;
    this.root.append(this.statusEl, this.captionsEl);
    shadow.append(this.root);

    document.addEventListener('fullscreenchange', () => this.reparent());
  }

  attach(video: HTMLVideoElement): void {
    this.video = video;
    this.reparent();
    if (!this.raf) this.raf = requestAnimationFrame(this.follow);
  }

  detach(): void {
    cancelAnimationFrame(this.raf);
    this.raf = 0;
    this.host.remove();
    this.video = null;
  }

  /** In fullscreen only the fullscreen element is painted, so live inside it. */
  private reparent(): void {
    const fs = document.fullscreenElement;
    const parent = fs && fs !== this.video && fs.contains(this.video) ? fs : document.body ?? document.documentElement;
    if (this.host.parentNode !== parent) parent.append(this.host);
  }

  private follow = (): void => {
    this.raf = requestAnimationFrame(this.follow);
    const video = this.video;
    if (!video || !video.isConnected) return;
    const r = video.getBoundingClientRect();
    const s = this.root.style;
    s.left = `${r.left}px`;
    s.top = `${r.top}px`;
    s.width = `${r.width}px`;
    s.height = `${r.height}px`;
    const size = Math.min(44, Math.max(16, r.height * 0.045));
    this.captionsEl.style.fontSize = `${size}px`;
  };

  // ---- status -----------------------------------------------------------
  showState(state: CaptionState): void {
    clearTimeout(this.statusTimer);
    let text: string | null = null;
    let tone: Tone = 'warn';
    let sticky = true;

    if (state.tabId === null) {
      this.clearCaptions();
      text = null;
    } else if (state.connection === 'closed') {
      text = 'App local desligado — abra o English CC (start.bat)';
      tone = 'bad';
    } else if (state.connection === 'connecting') {
      text = 'Conectando ao app local…';
    } else if (state.engine?.state === 'loading') {
      text = 'Carregando o modelo de voz…';
    } else if (state.language && state.language !== 'en') {
      text = `Áudio em ${state.language.toUpperCase()} — escolha a versão Dub (modo tradução vem depois)`;
      tone = 'bad';
    } else if (state.error) {
      text = state.error;
      tone = 'bad';
    } else if (state.connection === 'open') {
      text = 'Legendas ligadas';
      tone = 'ok';
      sticky = false;
    }

    this.statusEl.hidden = !text;
    if (!text) return;
    this.statusEl.className = `status ${tone}`;
    this.statusEl.replaceChildren(Object.assign(document.createElement('span'), { className: 'dot' }), text);
    if (!sticky) this.statusTimer = setTimeout(() => (this.statusEl.hidden = true), 2500);
  }

  // ---- captions ----------------------------------------------------------
  handle(event: CompanionEvent): void {
    if (event.type === 'partial') {
      this.partial = event.text;
    } else if (event.type === 'final') {
      if (this.current) this.previous = this.current;
      this.current = event.text;
      this.partial = '';
      clearTimeout(this.hideTimer);
      const seconds = Math.min(MAX_SHOW_S, Math.max(MIN_SHOW_S, event.text.length * 0.06));
      this.hideTimer = setTimeout(() => {
        this.previous = '';
        this.current = '';
        this.render();
      }, seconds * 1000);
    } else {
      return;
    }
    this.render();
  }

  private clearCaptions(): void {
    clearTimeout(this.hideTimer);
    this.previous = this.current = this.partial = '';
    this.render();
  }

  private render(): void {
    const lines: HTMLDivElement[] = [];
    const add = (text: string, cls: string) => {
      const el = document.createElement('div');
      el.className = `line ${cls}`;
      el.textContent = text;
      lines.push(el);
    };
    if (this.partial) {
      // Someone is talking: last full line above, live text below.
      if (this.current) add(this.current, 'previous');
      add(this.partial, 'partial');
    } else {
      if (this.previous && this.current) add(this.previous, 'previous');
      if (this.current) add(this.current, 'final');
    }
    this.captionsEl.replaceChildren(...lines);
    this.captionsEl.hidden = lines.length === 0;
  }
}
