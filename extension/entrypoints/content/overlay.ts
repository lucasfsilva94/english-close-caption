/**
 * Caption overlay drawn over a <video>. Lives in a shadow root so the site's
 * CSS can't touch it, and follows the video into fullscreen.
 *
 * Every caption is placed on the video timeline (seconds of video time):
 *  - cached lines come with their video times from the companion;
 *  - live lines arrive in stream time and are mapped using video.currentTime
 *    (then reported back so the companion can cache them).
 * Rendering just asks "which lines cover video.currentTime?", so pausing
 * freezes the caption and seeking back replays it.
 */
import type { CaptionState, CompanionEvent, TimedLine } from '@/utils/protocol';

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
  pointer-events: auto;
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
.line.pt { color: #fde68a; font-size: 0.8em; }
`;

type Tone = 'ok' | 'warn' | 'bad';

interface Line extends TimedLine {
  /** Video time window in which the line is on screen. */
  showFrom: number;
  showUntil: number;
  source: 'cache' | 'live';
  /** False when we couldn't trust the mapping (video paused/seeked meanwhile). */
  timed: boolean;
}

/** Audio buffering between the speakers and the companion's stream clock. */
const LAG_S = 0.2;
const HOLD_S = 1.0;
const MIN_SHOW_S = 2.5;
const MAX_SHOW_S = 6;
const PARTIAL_TTL_MS = 4000;

const overlaps = (a: { vs: number; ve: number }, b: { vs: number; ve: number }): boolean =>
  Math.min(a.ve, b.ve) - Math.max(a.vs, b.vs) > 0.5 * Math.max(0.1, Math.min(a.ve - a.vs, b.ve - b.vs));

const readingTime = (text: string): number => Math.min(MAX_SHOW_S, Math.max(MIN_SHOW_S, text.length * 0.06));

export interface OverlayHooks {
  /** A live line got a trustworthy video time: let the companion cache it. */
  onLineTimed(id: string, vs: number, ve: number): void;
}

export class CaptionOverlay {
  private host: HTMLElement;
  private root: HTMLDivElement;
  private statusEl: HTMLDivElement;
  private captionsEl: HTMLDivElement;
  private video: HTMLVideoElement | null = null;
  private raf = 0;
  private statusTimer: ReturnType<typeof setTimeout> | undefined;
  private lastStatus = '';

  private lines = new Map<string, Line>();
  private pendingPt = new Map<string, string>();
  private partial: { text: string; at: number } | null = null;
  private episode: string | null = null;
  private playingSince: number | null = null;
  private showPt = false;
  private hovering = false;
  private signature = '';

  constructor(private hooks: OverlayHooks) {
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
    this.captionsEl.addEventListener('mouseenter', () => this.setHover(true));
    this.captionsEl.addEventListener('mouseleave', () => this.setHover(false));
    this.root.append(this.statusEl, this.captionsEl);
    shadow.append(this.root);

    document.addEventListener('fullscreenchange', () => this.reparent());
  }

  // ---- placement ----------------------------------------------------------
  /** Returns true when this is a different video than before. */
  attach(video: HTMLVideoElement): boolean {
    const changed = video !== this.video;
    if (changed) {
      this.video = video;
      this.watchPlayback(video);
    }
    this.reparent();
    if (!this.raf) this.raf = requestAnimationFrame(this.tick);
    return changed;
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
    const parent = fs && fs !== this.video && fs.contains(this.video) ? fs : (document.body ?? document.documentElement);
    if (this.host.parentNode !== parent) parent.append(this.host);
  }

  private watchPlayback(video: HTMLVideoElement): void {
    this.playingSince = video.paused ? null : performance.now();
    const restart = () => (this.playingSince = video.paused ? null : performance.now());
    for (const type of ['playing', 'seeked', 'ratechange']) video.addEventListener(type, restart);
    for (const type of ['pause', 'waiting']) video.addEventListener(type, () => (this.playingSince = null));
    video.addEventListener('seeking', () => {
      this.playingSince = null;
      this.partial = null;
      // Lines placed without a trustworthy time would show up in the wrong spot.
      for (const [id, line] of this.lines) if (!line.timed) this.lines.delete(id);
    });
  }

  private tick = (): void => {
    this.raf = requestAnimationFrame(this.tick);
    const video = this.video;
    if (!video || !video.isConnected) return;
    const r = video.getBoundingClientRect();
    const s = this.root.style;
    s.left = `${r.left}px`;
    s.top = `${r.top}px`;
    s.width = `${r.width}px`;
    s.height = `${r.height}px`;
    this.captionsEl.style.fontSize = `${Math.min(44, Math.max(16, r.height * 0.045))}px`;
    this.render(video.currentTime);
  };

  // ---- settings -------------------------------------------------------------
  setShowPt(show: boolean): void {
    this.showPt = show;
    this.signature = '';
  }

  private setHover(hover: boolean): void {
    this.hovering = hover;
    this.signature = '';
  }

  setEpisode(episode: string | null): void {
    if (episode === this.episode) return;
    this.episode = episode;
    this.lines.clear();
    this.pendingPt.clear();
    this.partial = null;
    this.signature = '';
  }

  // ---- status ---------------------------------------------------------------
  showState(state: CaptionState): void {
    let text: string | null = null;
    let tone: Tone = 'warn';
    let sticky = true;

    if (state.tabId === null) {
      this.setEpisode(null);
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
    } else if (state.translator && state.translator.state !== 'ok' && state.translator.state !== 'unknown') {
      text = `Português indisponível: ${state.translator.message ?? state.translator.state}`;
      sticky = false;
    } else if (state.connection === 'open') {
      text = 'Legendas ligadas';
      tone = 'ok';
      sticky = false;
    }

    // Don't flash the same transient message on every state update.
    if (!sticky && text === this.lastStatus) return;
    this.lastStatus = text ?? '';
    clearTimeout(this.statusTimer);
    this.statusEl.hidden = !text;
    if (!text) return;
    this.statusEl.className = `status ${tone}`;
    this.statusEl.replaceChildren(Object.assign(document.createElement('span'), { className: 'dot' }), text);
    if (!sticky) this.statusTimer = setTimeout(() => (this.statusEl.hidden = true), 4000);
  }

  // ---- caption events -------------------------------------------------------
  handle(event: CompanionEvent): void {
    switch (event.type) {
      case 'transcript':
        this.loadTranscript(event.episode, event.lines);
        break;
      case 'partial':
        this.partial = event.text ? { text: event.text, at: performance.now() } : null;
        break;
      case 'final':
        this.addLive(event);
        break;
      case 'translation': {
        const line = this.lines.get(event.id);
        if (line) line.pt = event.pt;
        else this.pendingPt.set(event.id, event.pt);
        break;
      }
      default:
        return;
    }
    this.signature = '';
  }

  private loadTranscript(episode: string | null, cached: TimedLine[]): void {
    if (episode !== this.episode) this.setEpisode(episode);
    for (const [id, line] of this.lines) if (line.source === 'cache') this.lines.delete(id);
    for (const c of cached) {
      // Drop live lines this session already showed for the same speech.
      for (const [id, line] of this.lines) if (line.timed && overlaps(line, c)) this.lines.delete(id);
      this.lines.set(c.id, {
        ...c,
        showFrom: c.vs,
        showUntil: c.ve + HOLD_S,
        source: 'cache',
        timed: true,
      });
    }
  }

  private addLive(event: Extract<CompanionEvent, { type: 'final' }>): void {
    this.partial = null;
    const video = this.video;
    if (!video) return;
    const t = video.currentTime;
    const rate = video.playbackRate || 1;
    const vs = t - (event.now - event.start + LAG_S) * rate;
    const ve = t - (event.now - event.end + LAG_S) * rate;
    const needed = (event.now - event.start + LAG_S + 0.3) * 1000;
    const timed =
      !video.paused && this.playingSince !== null && performance.now() - this.playingSince >= needed && vs >= 0;

    if (timed) {
      for (const line of this.lines.values()) {
        if (line.timed && overlaps(line, { vs, ve })) return; // already on screen from cache
      }
    }

    const show = readingTime(event.text) * rate;
    this.lines.set(event.id, {
      id: event.id,
      vs: timed ? vs : t,
      ve: timed ? ve : t,
      en: event.text,
      pt: this.pendingPt.get(event.id) ?? null,
      words: event.words,
      showFrom: timed ? vs : t,
      showUntil: timed ? Math.max(ve + HOLD_S, t + show) : t + show,
      source: 'live',
      timed,
    });
    this.pendingPt.delete(event.id);
    if (timed) this.hooks.onLineTimed(event.id, vs, ve);
  }

  // ---- rendering --------------------------------------------------------------
  private render(t: number): void {
    const visible = [...this.lines.values()]
      .filter((l) => l.showFrom <= t && t < l.showUntil)
      .sort((a, b) => a.vs - b.vs)
      .slice(-2);
    const partial =
      this.partial && performance.now() - this.partial.at < PARTIAL_TTL_MS && !this.video?.paused ? this.partial.text : '';
    const ptOn = this.showPt || this.hovering;

    const signature = JSON.stringify([visible.map((l) => [l.id, l.pt]), partial, ptOn]);
    if (signature === this.signature) return;
    this.signature = signature;

    const els: HTMLDivElement[] = [];
    const add = (text: string, cls: string) => {
      const el = document.createElement('div');
      el.className = `line ${cls}`;
      el.textContent = text;
      els.push(el);
    };
    const newest = visible[visible.length - 1];
    if (partial) {
      // Someone is talking: last full line above, live text below.
      if (newest) add(newest.en, 'previous');
      add(partial, 'partial');
    } else {
      for (const line of visible) add(line.en, line === newest ? 'final' : 'previous');
      if (newest?.pt && ptOn) add(newest.pt, 'pt');
    }
    this.captionsEl.replaceChildren(...els);
    this.captionsEl.hidden = els.length === 0;
  }
}
