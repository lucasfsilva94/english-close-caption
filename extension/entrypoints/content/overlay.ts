/**
 * Caption overlay drawn over a <video>. Lives in a shadow root so the site's
 * CSS can't touch it, and follows the video into fullscreen.
 *
 * Every caption is placed on the video timeline (seconds of video time):
 *  - cached/lookahead lines come with their video times from the companion;
 *  - live lines arrive in stream time and are mapped using video.currentTime
 *    (then reported back so the companion can cache them).
 * Rendering just asks "which lines cover video.currentTime?", so pausing
 * freezes the caption, seeking back replays it, and words can be highlighted
 * as they're spoken.
 */
import {
  DEFAULT_SETTINGS,
  type CaptionState,
  type CompanionEvent,
  type HotkeyAction,
  type Settings,
  type TimedLine,
  type Word,
} from '@/utils/protocol';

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
  background: rgba(24, 24, 27, 0.85);
  color: #fafafa;
  font-size: 12px;
  line-height: 1.4;
}
[hidden] { display: none !important; }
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
.status.info .dot { background: #60a5fa; }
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
.line.pt.waiting { opacity: 0.6; font-style: italic; }
.w { cursor: pointer; border-radius: 3px; transition: color 80ms linear; }
.w:hover { background: rgba(96, 165, 250, 0.35); }
.karaoke .w.upcoming { color: rgba(255, 255, 255, 0.55); }
.karaoke .w.current { color: #fde047; }
.popover {
  pointer-events: auto;
  position: absolute;
  left: 50%;
  transform: translateX(-50%);
  bottom: calc(9% + 4.2em);
  min-width: 220px;
  max-width: min(420px, 80%);
  padding: 12px 14px;
  border-radius: 10px;
  background: rgba(24, 24, 27, 0.96);
  color: #fafafa;
  font-size: 15px;
  line-height: 1.4;
  box-shadow: 0 8px 24px rgba(0, 0, 0, 0.45);
}
.popover .word { font-size: 20px; font-weight: 600; }
.popover .word-pt { color: #fde68a; font-size: 17px; margin-top: 2px; }
.popover .sentence-pt { color: #d4d4d8; font-size: 13px; margin-top: 8px; }
.popover .actions { display: flex; gap: 8px; margin-top: 12px; }
.popover button {
  flex: 1;
  padding: 6px 10px;
  border: 1px solid #3f3f46;
  border-radius: 6px;
  background: #27272a;
  color: #fafafa;
  font: 600 13px/1.2 'Segoe UI', system-ui, sans-serif;
  cursor: pointer;
}
.popover button.primary { background: #2563eb; border-color: #2563eb; }
.popover button:disabled { opacity: 0.7; cursor: default; }
`;

type Tone = 'ok' | 'warn' | 'bad' | 'info';

interface Line extends TimedLine {
  /** Video time window in which the line is on screen. */
  showFrom: number;
  showUntil: number;
  source: 'cache' | 'live';
  /** False when we couldn't trust the mapping (video paused/seeked meanwhile). */
  timed: boolean;
}

interface Popover {
  word: string;
  sentence: string;
  sentencePt: string | null;
  wordPt: string | null | undefined; // undefined = loading
  vs: number | null;
  saved: boolean;
  resume: boolean;
}

/** Audio buffering between the speakers and the companion's stream clock. */
const LAG_S = 0.2;
const HOLD_S = 1.0;
const MIN_SHOW_S = 2.5;
const MAX_SHOW_S = 6;
const PARTIAL_TTL_MS = 4000;
/** How long "traduzindo…" shows while DeepL answers. */
const PT_WAIT_MS = 5000;
const PLAYHEAD_EVERY_MS = 2000;
const SPEEDS = [0.5, 0.6, 0.7, 0.75, 0.8, 0.9, 1];

const overlaps = (a: { vs: number; ve: number }, b: { vs: number; ve: number }): boolean =>
  Math.min(a.ve, b.ve) - Math.max(a.vs, b.vs) > 0.5 * Math.max(0.1, Math.min(a.ve - a.vs, b.ve - b.vs));

const readingTime = (text: string): number => Math.min(MAX_SHOW_S, Math.max(MIN_SHOW_S, text.length * 0.06));

const cleanWord = (w: string): string => w.replace(/^[^\p{L}\p{N}']+|[^\p{L}\p{N}']+$/gu, '');

const toWords = (line: TimedLine): Word[] =>
  line.words.length ? line.words : line.en.split(/\s+/).filter(Boolean).map((w) => ({ w, s: NaN, e: NaN }));

export interface OverlayHooks {
  /** A live line got a trustworthy video time: let the companion cache it. */
  onLineTimed(id: string, vs: number, ve: number): void;
  /** Where the video is, so the lookahead works ahead of it. */
  onPlayhead(t: number, playing: boolean, rate: number): void;
  lookup(word: string, sentence: string): void;
  /** Portuguese for one line (DeepL is only asked for lines the viewer looks at). */
  translateLine(id: string, en: string, context: string): void;
  saveWord(item: { word: string; word_pt: string | null; sentence: string; sentence_pt: string | null; vs: number | null }): void;
}

export class CaptionOverlay {
  private host: HTMLElement;
  private root: HTMLDivElement;
  private statusEl: HTMLDivElement;
  private captionsEl: HTMLDivElement;
  private popoverEl: HTMLDivElement;
  private video: HTMLVideoElement | null = null;
  private raf = 0;
  private statusTimer: ReturnType<typeof setTimeout> | undefined;
  private lastStatus = '';
  private stickyStatus: { text: string; tone: Tone } | null = null;

  private lines = new Map<string, Line>();
  /** Cached/lookahead lines as received (playlist time). */
  private rawCache = new Map<string, TimedLine>();
  /** playlist time - video time; null until the companion has measured it. */
  private offset: number | null = null;
  private pendingPt = new Map<string, string>();
  /** Lines whose Portuguese was asked for (id -> when), so each is asked once. */
  private ptAsked = new Map<string, number>();
  private partial: { text: string; at: number } | null = null;
  private episode: string | null = null;
  private playingSince: number | null = null;
  private settings: Settings = DEFAULT_SETTINGS;
  private hovering = false;
  private signature = '';
  private popover: Popover | null = null;
  private lastPlayheadReport = 0;
  private lastT = 0;
  private autoPausedAt = new Set<string>();
  private autoPauseTimer: ReturnType<typeof setTimeout> | undefined;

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
    this.captionsEl.addEventListener('click', (e) => this.onCaptionClick(e));
    this.popoverEl = document.createElement('div');
    this.popoverEl.className = 'popover';
    this.popoverEl.hidden = true;
    this.root.append(this.statusEl, this.popoverEl, this.captionsEl);
    shadow.append(this.root);
    // In fullscreen we live inside the player: don't let clicks on captions
    // reach it (most players toggle play/pause on click).
    for (const el of [this.captionsEl, this.popoverEl]) {
      for (const type of ['click', 'dblclick', 'mousedown', 'mouseup', 'pointerdown', 'pointerup']) {
        el.addEventListener(type, (e) => e.stopPropagation());
      }
    }

    document.addEventListener('fullscreenchange', () => this.reparent());
    window.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && this.popover) {
        e.stopPropagation();
        this.closePopover();
      }
    });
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
    const restart = () => {
      this.playingSince = video.paused ? null : performance.now();
      this.reportPlayhead(true);
    };
    for (const type of ['playing', 'seeked', 'ratechange']) video.addEventListener(type, restart);
    for (const type of ['pause', 'waiting']) {
      video.addEventListener(type, () => {
        this.playingSince = null;
        this.reportPlayhead(true);
      });
    }
    video.addEventListener('play', () => {
      if (this.popover) this.closePopover(false);
    });
    video.addEventListener('timeupdate', () => this.autoPause(video, video.currentTime));
    video.addEventListener('seeking', () => {
      this.playingSince = null;
      this.partial = null;
      this.lastT = video.currentTime;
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
    const t = video.currentTime;
    this.autoPause(video, t);
    this.render(t);
    this.reportPlayhead(false);
  };

  private reportPlayhead(now: boolean): void {
    const video = this.video;
    if (!video) return;
    const at = performance.now();
    if (!now && at - this.lastPlayheadReport < PLAYHEAD_EVERY_MS) return;
    this.lastPlayheadReport = at;
    this.hooks.onPlayhead(video.currentTime, !video.paused && this.playingSince !== null, video.playbackRate || 1);
  }

  // ---- settings & hotkeys ---------------------------------------------------
  setSettings(next: Settings): void {
    const prev = this.settings;
    this.settings = next;
    this.signature = '';
    if (!this.video) return;
    if (prev.autoPause !== next.autoPause) {
      this.flash(next.autoPause ? 'Pausa automática ligada — espaço continua' : 'Pausa automática desligada');
      this.autoPausedAt.clear();
    }
    if (prev.hidden !== next.hidden) this.flash(next.hidden ? 'Legenda escondida (C mostra)' : 'Legenda visível');
    if (prev.showPt !== next.showPt) this.flash(next.showPt ? 'Português sempre visível' : 'Português só no mouse');
    if (prev.ptEngine !== next.ptEngine) {
      this.ptAsked.clear();
      this.flash(next.ptEngine === 'local' ? 'Português pelo tradutor local (grátis)' : 'Português pelo DeepL');
    } else if (prev.ptAll !== next.ptAll && next.ptEngine === 'deepl') {
      this.flash(next.ptAll ? 'DeepL traduzindo todas as frases (gasta mais cota)' : 'DeepL só nas frases que você pedir');
    }
  }

  hotkey(action: HotkeyAction): void {
    const video = this.video;
    if (!video) return;
    switch (action) {
      case 'repeat': {
        const line = this.lineToRepeat(video.currentTime);
        if (!line) {
          this.flash('Nenhuma frase para repetir ainda');
          return;
        }
        this.autoPausedAt.delete(line.id);
        video.currentTime = Math.max(0, line.vs - 0.15);
        void video.play().catch(() => {});
        break;
      }
      case 'slower':
      case 'faster': {
        const current = video.playbackRate || 1;
        const idx = SPEEDS.findIndex((s) => s >= current - 0.001);
        const at = idx === -1 ? SPEEDS.length - 1 : idx;
        const next = SPEEDS[Math.max(0, Math.min(SPEEDS.length - 1, at + (action === 'faster' ? 1 : -1)))]!;
        video.playbackRate = next;
        this.flash(`Velocidade ${next.toFixed(2).replace(/0$/, '')}x`);
        break;
      }
      case 'play-pause':
        if (this.popover) this.closePopover(false);
        if (video.paused) void video.play().catch(() => {});
        else video.pause();
        break;
    }
  }

  private lineToRepeat(t: number): Line | undefined {
    const timed = [...this.lines.values()].filter((l) => l.timed && l.vs <= t + 0.05).sort((a, b) => a.vs - b.vs);
    const last = timed[timed.length - 1];
    if (!last) return undefined;
    // Right at the start of a line, "repeat" means the one before it.
    if (t - last.vs < 0.6 && timed.length > 1) return timed[timed.length - 2];
    return last;
  }

  /**
   * Pauses when playback crosses the end of a line. Checked on every frame,
   * on timeupdate, and by a timer aimed at the next line end, so it works
   * even when frames are throttled.
   */
  private autoPause(video: HTMLVideoElement, t: number): void {
    const prev = this.lastT;
    this.lastT = t;
    clearTimeout(this.autoPauseTimer);
    if (!this.settings.autoPause || video.paused || t < prev) return;
    let nextEnd = Infinity;
    for (const line of this.lines.values()) {
      if (!line.timed || this.autoPausedAt.has(line.id)) continue;
      const end = line.ve + 0.1;
      if (prev < end && end <= t && t - end < 1.0) {
        this.autoPausedAt.add(line.id);
        video.pause();
        return;
      }
      if (end > t && end < nextEnd) nextEnd = end;
    }
    if (nextEnd !== Infinity) {
      const ms = ((nextEnd - t) / (video.playbackRate || 1)) * 1000 + 15;
      this.autoPauseTimer = setTimeout(() => this.autoPause(video, video.currentTime), ms);
    }
  }

  private setHover(hover: boolean): void {
    this.hovering = hover;
    this.signature = '';
  }

  setEpisode(episode: string | null): void {
    if (episode === this.episode) return;
    this.episode = episode;
    this.lines.clear();
    this.rawCache.clear();
    this.offset = null;
    this.pendingPt.clear();
    this.ptAsked.clear();
    this.autoPausedAt.clear();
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
    } else if (this.settings.ptEngine === 'local' && state.translator?.local?.state === 'loading') {
      text = state.translator.local.message ?? 'Carregando o tradutor local…';
      sticky = false;
    } else if (this.settings.ptEngine === 'local' && state.translator?.local?.state === 'error') {
      text = state.translator.local.message ?? 'Tradutor local indisponível';
      sticky = false;
    } else if (
      this.settings.ptEngine === 'deepl' &&
      state.translator &&
      state.translator.state !== 'ok' &&
      state.translator.state !== 'unknown'
    ) {
      text = `Português (DeepL) indisponível: ${state.translator.message ?? state.translator.state}`;
      sticky = false;
    } else if (state.connection === 'open') {
      text = state.lookahead?.state === 'running' || state.lookahead?.state === 'done' ? 'Legendas ligadas — sem atraso' : 'Legendas ligadas';
      tone = 'ok';
      sticky = false;
    }

    // Don't flash the same transient message on every state update.
    if (!sticky && text === this.lastStatus) return;
    this.lastStatus = text ?? '';
    this.stickyStatus = sticky && text ? { text, tone } : null;
    if (text) this.setStatus(text, tone, !sticky);
    else this.statusEl.hidden = true;
  }

  private setStatus(text: string, tone: Tone, transient: boolean): void {
    clearTimeout(this.statusTimer);
    this.statusEl.hidden = false;
    this.statusEl.className = `status ${tone}`;
    this.statusEl.replaceChildren(Object.assign(document.createElement('span'), { className: 'dot' }), text);
    if (transient) {
      this.statusTimer = setTimeout(() => {
        // Go back to a sticky problem message, if there is one.
        if (this.stickyStatus) this.setStatus(this.stickyStatus.text, this.stickyStatus.tone, false);
        else this.statusEl.hidden = true;
      }, 2500);
    }
  }

  /** Short feedback for a key press. */
  flash(text: string): void {
    this.setStatus(text, 'info', true);
  }

  // ---- caption events -------------------------------------------------------
  handle(event: CompanionEvent): void {
    switch (event.type) {
      case 'transcript':
        this.loadTranscript(event.episode, event.offset ?? null, event.lines);
        break;
      case 'lines':
        if (event.episode === this.episode) this.addCached(event.lines);
        break;
      case 'offset':
        if (event.episode === this.episode) this.setOffset(event.offset);
        break;
      case 'partial':
        this.partial = event.text ? { text: event.text, at: performance.now() } : null;
        break;
      case 'final':
        this.addLive(event);
        break;
      case 'translation': {
        const raw = this.rawCache.get(event.id);
        if (raw) raw.pt = event.pt;
        const line = this.lines.get(event.id);
        if (line) line.pt = event.pt;
        else if (!raw) this.pendingPt.set(event.id, event.pt);
        if (this.popover && !this.popover.sentencePt && line && this.popover.sentence === line.en) {
          this.popover.sentencePt = event.pt;
          this.renderPopover();
        }
        break;
      }
      case 'lookup-result':
        if (this.popover && this.popover.word === event.word && this.popover.sentence === event.sentence) {
          this.popover.wordPt = event.pt;
          this.renderPopover();
        }
        return;
      case 'saved-word':
        if (this.popover && this.popover.word === event.word) {
          this.popover.saved = true;
          this.renderPopover();
          this.flash(`Salva! Vocabulário: ${event.count} palavras`);
        }
        return;
      case 'dumped':
        this.flash(event.folder ? `Trecho salvo para análise: ${event.folder}` : `Não deu para salvar o trecho: ${event.error}`);
        return;
      default:
        return;
    }
    this.signature = '';
  }

  private loadTranscript(episode: string | null, offset: number | null, cached: TimedLine[]): void {
    if (episode !== this.episode) this.setEpisode(episode);
    this.rawCache.clear();
    this.offset = offset;
    for (const [id, line] of this.lines) if (line.source === 'cache') this.lines.delete(id);
    this.addCached(cached);
  }

  /** The companion matched the player's clock to the playlist's: re-place everything. */
  private setOffset(offset: number): void {
    this.offset = offset;
    for (const [id, line] of this.lines) if (line.source === 'cache') this.lines.delete(id);
    this.addCached([...this.rawCache.values()], false);
  }

  /** Cached lines arrive in playlist time; they are shown only once the offset is known. */
  private addCached(cached: TimedLine[], remember = true): void {
    for (const raw of cached) {
      if (remember) {
        // A re-transcribed span replaces older cached lines too.
        for (const [id, old] of this.rawCache) if (id !== raw.id && overlaps(old, raw)) this.rawCache.delete(id);
        this.rawCache.set(raw.id, raw);
      }
      if (this.offset === null) continue;
      const shift = -this.offset;
      const c: TimedLine = {
        ...raw,
        vs: raw.vs + shift,
        ve: raw.ve + shift,
        words: raw.words.map((w) => ({ w: w.w, s: w.s + shift, e: w.e + shift })),
      };
      for (const [id, line] of this.lines) if (line.source === 'cache' && line.id !== c.id && overlaps(line, c)) this.lines.delete(id);
      // Drop live lines this session already showed for the same speech.
      for (const [id, line] of this.lines) if (line.source === 'live' && line.timed && overlaps(line, c)) this.lines.delete(id);
      this.lines.set(c.id, {
        ...c,
        pt: raw.pt ?? this.pendingPt.get(c.id) ?? null,
        showFrom: c.vs,
        // Long enough to read, even for a quick line.
        showUntil: Math.max(c.ve + HOLD_S, c.vs + readingTime(c.en)),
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

    // Word times arrive in stream time: move them onto the video timeline.
    const shift = vs - event.start;
    const words = timed ? event.words.map((w) => ({ w: w.w, s: w.s + shift, e: w.e + shift })) : event.words.map((w) => ({ w: w.w, s: NaN, e: NaN }));
    const show = readingTime(event.text) * rate;
    this.lines.set(event.id, {
      id: event.id,
      vs: timed ? vs : t,
      ve: timed ? ve : t,
      en: event.text,
      pt: this.pendingPt.get(event.id) ?? null,
      words,
      showFrom: timed ? vs : t,
      showUntil: timed ? Math.max(ve + HOLD_S, t + show) : t + show,
      source: 'live',
      timed,
    });
    this.pendingPt.delete(event.id);
    if (timed) this.hooks.onLineTimed(event.id, vs, ve);
  }

  // ---- words & popover --------------------------------------------------------
  private onCaptionClick(e: MouseEvent): void {
    const el = (e.composedPath()[0] as HTMLElement | undefined)?.closest?.('.w') as HTMLElement | null;
    if (!el) return;
    e.stopPropagation();
    e.preventDefault();
    const line = this.lines.get(el.dataset.line ?? '');
    const word = cleanWord(el.textContent ?? '');
    if (!line || !word) return;
    this.askPt(line);
    const video = this.video;
    const resume = !!video && !video.paused;
    video?.pause();
    this.popover = {
      word,
      sentence: line.en,
      sentencePt: line.pt,
      wordPt: undefined,
      vs: line.timed ? line.vs : null,
      saved: false,
      resume,
    };
    this.renderPopover();
    this.hooks.lookup(word, line.en);
  }

  /** Asks the companion for a line's Portuguese once; true while the answer is pending. */
  private askPt(line: Line): boolean {
    if (line.pt) return false;
    const asked = this.ptAsked.get(line.id);
    if (asked !== undefined) return performance.now() - asked < PT_WAIT_MS;
    this.ptAsked.set(line.id, performance.now());
    const before = [...this.lines.values()]
      .filter((l) => l.vs < line.vs && l.id !== line.id)
      .sort((a, b) => a.vs - b.vs)
      .slice(-2)
      .map((l) => l.en);
    this.hooks.translateLine(line.id, line.en, before.join(' '));
    return true;
  }

  private closePopover(resume = true): void {
    const shouldResume = resume && this.popover?.resume;
    this.popover = null;
    this.renderPopover();
    if (shouldResume) void this.video?.play().catch(() => {});
  }

  private renderPopover(): void {
    const p = this.popover;
    this.popoverEl.hidden = !p;
    if (!p) {
      this.popoverEl.replaceChildren();
      return;
    }
    const div = (cls: string, text: string) => Object.assign(document.createElement('div'), { className: cls, textContent: text });
    const wordPt =
      p.wordPt === undefined
        ? 'traduzindo…'
        : p.wordPt === null
          ? `(sem tradução — confira ${this.settings.ptEngine === 'local' ? 'o tradutor local' : 'o DeepL'})`
          : p.wordPt;
    const save = Object.assign(document.createElement('button'), {
      className: 'primary',
      textContent: p.saved ? 'Salva ✓' : 'Salvar palavra',
      disabled: p.saved,
    });
    save.addEventListener('click', (e) => {
      e.stopPropagation();
      this.hooks.saveWord({
        word: p.word,
        word_pt: typeof p.wordPt === 'string' ? p.wordPt : null,
        sentence: p.sentence,
        sentence_pt: p.sentencePt,
        vs: p.vs,
      });
    });
    const close = Object.assign(document.createElement('button'), { textContent: 'Fechar (Esc)' });
    close.addEventListener('click', (e) => {
      e.stopPropagation();
      this.closePopover();
    });
    const actions = div('actions', '');
    actions.append(save, close);
    const children = [div('word', p.word), div('word-pt', wordPt)];
    if (p.sentencePt) children.push(div('sentence-pt', p.sentencePt));
    this.popoverEl.replaceChildren(...children, actions);
  }

  // ---- rendering --------------------------------------------------------------
  private render(t: number): void {
    if (this.settings.hidden) {
      if (this.signature !== 'hidden') {
        this.signature = 'hidden';
        this.captionsEl.hidden = true;
      }
      return;
    }
    const visible = [...this.lines.values()]
      .filter((l) => l.showFrom <= t && t < l.showUntil)
      .sort((a, b) => a.vs - b.vs)
      .slice(-2);
    const partial =
      this.partial && performance.now() - this.partial.at < PARTIAL_TTL_MS && !this.video?.paused ? this.partial.text : '';
    const ptOn = this.settings.showPt || this.hovering || !!this.popover;
    const newest = visible[visible.length - 1];
    const karaoke = this.settings.karaoke && newest?.timed && newest.words.length > 0 && !partial;
    // Index of the word being spoken (changes the highlight).
    const wordIdx = karaoke ? newest!.words.findIndex((w) => t < w.e) : -1;
    const ptWaiting = ptOn && !!newest && !partial && this.askPt(newest);

    const signature = JSON.stringify([visible.map((l) => [l.id, l.pt]), partial, ptOn, wordIdx, ptWaiting]);
    if (signature === this.signature) return;
    this.signature = signature;

    const els: HTMLElement[] = [];
    const lineEl = (cls: string) => {
      const el = document.createElement('div');
      el.className = `line ${cls}`;
      els.push(el);
      return el;
    };
    const wordsInto = (el: HTMLElement, line: Line, highlight: boolean) => {
      const words = toWords(line);
      words.forEach((w, i) => {
        if (i > 0) el.append(' ');
        const span = document.createElement('span');
        span.className = 'w';
        span.dataset.line = line.id;
        span.textContent = w.w;
        if (highlight) {
          if (t >= w.e) span.classList.add('spoken');
          else if (t >= w.s) span.classList.add('current');
          else span.classList.add('upcoming');
        }
        el.append(span);
      });
    };

    if (partial) {
      // Someone is talking: last full line above, live text below.
      if (newest) wordsInto(lineEl('previous'), newest, false);
      lineEl('partial').textContent = partial;
    } else {
      for (const line of visible) {
        const isNewest = line === newest;
        const el = lineEl(isNewest ? `final${karaoke ? ' karaoke' : ''}` : 'previous');
        wordsInto(el, line, isNewest && !!karaoke);
      }
      if (newest?.pt && ptOn) lineEl('pt').textContent = newest.pt;
      else if (ptWaiting) lineEl('pt waiting').textContent = 'traduzindo…';
    }
    this.captionsEl.replaceChildren(...els);
    this.captionsEl.hidden = els.length === 0;
  }
}
