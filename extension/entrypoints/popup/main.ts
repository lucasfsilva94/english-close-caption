import {
  COMPANION_URL,
  DEFAULT_SETTINGS,
  MIN_COMPANION_VERSION,
  OUTDATED_COMPANION,
  loadSettings,
  saveSettings,
  type CaptionState,
  type CompanionEvent,
  type PopupRequest,
  type PtEngine,
  type Settings,
  type TranslatorInfo,
} from '@/utils/protocol';

const companionEl = document.getElementById('companion')!;
const tabEl = document.getElementById('tab')!;
const deeplEl = document.getElementById('deepl')!;
const lookaheadEl = document.getElementById('lookahead')!;
const messageEl = document.getElementById('message')!;
const toggle = document.getElementById('toggle') as HTMLButtonElement;
const boxes = {
  showPt: document.getElementById('showPt') as HTMLInputElement,
  autoPause: document.getElementById('autoPause') as HTMLInputElement,
  karaoke: document.getElementById('karaoke') as HTMLInputElement,
  ptAll: document.getElementById('ptAll') as HTMLInputElement,
};
const engineRadios = [...document.querySelectorAll<HTMLInputElement>('input[name="ptEngine"]')];
const ptAllRow = document.getElementById('ptAllRow')!;
const vocabCountEl = document.getElementById('vocabCount')!;
const vocabListEl = document.getElementById('vocabList')!;

let activeTab: chrome.tabs.Tab | undefined;
let state: CaptionState | null = null;
let settings: Settings = DEFAULT_SETTINGS;
let lastTranslator: TranslatorInfo | null = null;
let deeplUsage: { count: number; limit: number } | null = null;

const numberFmt = new Intl.NumberFormat('pt-BR');

function pill(el: HTMLElement, text: string, tone: 'ok' | 'warn' | 'bad' | '' = ''): void {
  el.textContent = text;
  el.className = `pill ${tone}`;
}

function showMessage(text: string | null): void {
  messageEl.hidden = !text;
  messageEl.textContent = text ?? '';
}

function send<T>(request: PopupRequest): Promise<T> {
  return chrome.runtime.sendMessage(request);
}

const clock = (s: number) => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, '0')}`;

function renderLookahead(s: CaptionState): void {
  const info = s.lookahead;
  if (!info || info.state === 'idle') {
    if (s.streams > 0) pill(lookaheadEl, 'stream encontrado…', 'warn');
    else pill(lookaheadEl, 'stream não encontrado — ao vivo', 'warn');
    lookaheadEl.title = 'Dê play no vídeo para o player carregar o stream.';
    return;
  }
  lookaheadEl.title = info.message ?? '';
  switch (info.state) {
    case 'starting':
      pill(lookaheadEl, 'iniciando…', 'warn');
      break;
    case 'running':
    case 'done': {
      const pct = info.duration ? Math.round((info.done / info.duration) * 100) : 0;
      const progress = info.state === 'done' ? 'episódio completo' : `${pct}% · ${clock(info.done)} de ${clock(info.duration)}`;
      if (s.offset === null) {
        pill(lookaheadEl, `sincronizando… (${progress})`, 'warn');
        lookaheadEl.title = 'Comparando o som da aba com o do stream. Deixe o vídeo tocando uns 15 s.';
      } else {
        pill(lookaheadEl, progress, 'ok');
        lookaheadEl.title = `Relógio do player alinhado ao stream: ${s.offset >= 0 ? '+' : ''}${s.offset.toFixed(2)} s`;
      }
      break;
    }
    case 'not-english':
      pill(lookaheadEl, 'áudio não é inglês', 'bad');
      break;
    default:
      pill(lookaheadEl, 'falhou — usando ao vivo', 'bad');
  }
}

function renderTranslator(info: TranslatorInfo | null | undefined): void {
  if (info) lastTranslator = info;
  info = lastTranslator;
  if (!info) return;
  deeplEl.title = '';
  if (settings.ptEngine === 'local') {
    const local = info.local;
    if (local?.state === 'loading') pill(deeplEl, 'baixando tradutor…', 'warn');
    else if (local?.state === 'error') pill(deeplEl, 'tradutor local com erro', 'bad');
    else pill(deeplEl, 'local · grátis', 'ok');
    deeplEl.title = local?.message ?? 'OPUS-MT rodando no seu PC';
  } else if (info.state === 'missing-key') pill(deeplEl, 'DeepL sem chave', 'warn');
  else if (info.state === 'error') pill(deeplEl, info.message ?? 'erro', 'bad');
  else if (deeplUsage) {
    const pct = Math.round((deeplUsage.count / deeplUsage.limit) * 100);
    pill(
      deeplEl,
      `DeepL ${numberFmt.format(deeplUsage.count)} / ${numberFmt.format(deeplUsage.limit)} (${pct}%)`,
      pct >= 90 ? 'warn' : 'ok',
    );
  } else pill(deeplEl, 'DeepL ok', 'ok');
}

function renderVocab(count: number, items: { word: string; word_pt: string | null }[]): void {
  vocabCountEl.textContent = count === 1 ? '1 palavra' : `${numberFmt.format(count)} palavras`;
  vocabListEl.replaceChildren(
    ...items.slice(0, 6).map((item) => {
      const li = document.createElement('li');
      const en = Object.assign(document.createElement('span'), { textContent: item.word });
      const pt = Object.assign(document.createElement('span'), { className: 'pt', textContent: item.word_pt ?? '' });
      li.append(en, pt);
      return li;
    }),
  );
}

/** Opens a short-lived connection to read the companion's status, DeepL usage and vocabulary. */
function probeCompanion(): void {
  const socket = new WebSocket(COMPANION_URL);
  const timer = setTimeout(() => socket.close(), 4000);
  let waiting = 0;
  const done = () => {
    if (--waiting <= 0) {
      clearTimeout(timer);
      socket.close();
    }
  };
  socket.onmessage = (e) => {
    const ev = JSON.parse(e.data as string) as CompanionEvent;
    if (ev.type === 'hello') {
      if ((ev.version ?? 0) < MIN_COMPANION_VERSION) {
        pill(companionEl, 'desatualizado', 'bad');
        showMessage(OUTDATED_COMPANION);
      } else if (ev.state === 'ready') pill(companionEl, `pronto · ${ev.device.toUpperCase()}`, 'ok');
      else if (ev.state === 'loading') pill(companionEl, 'carregando modelo…', 'warn');
      else pill(companionEl, 'erro', 'bad');
      renderTranslator(ev.translator);
      waiting = 1;
      socket.send(JSON.stringify({ type: 'vocab-list', limit: 6 }));
      if (ev.translator && ev.translator.state !== 'missing-key') {
        waiting++;
        socket.send(JSON.stringify({ type: 'usage' }));
      }
    } else if (ev.type === 'translator') {
      renderTranslator(ev);
    } else if (ev.type === 'vocab') {
      renderVocab(ev.count, ev.items);
      done();
    } else if (ev.type === 'usage') {
      if (ev.count != null && ev.limit) {
        deeplUsage = { count: ev.count, limit: ev.limit };
        renderTranslator(null);
      }
      done();
    }
  };
  socket.onerror = () => {
    clearTimeout(timer);
    pill(companionEl, 'desligado', 'bad');
    pill(deeplEl, '—');
    showMessage('Abra o app local (companion\\start.bat) para gerar as legendas.');
  };
}

function render(): void {
  const here = state?.tabId != null && state.tabId === activeTab?.id;
  const elsewhere = state?.tabId != null && !here;

  if (here) {
    const conn = state!.connection;
    if (conn === 'open') pill(tabEl, 'legendando', 'ok');
    else if (conn === 'connecting') pill(tabEl, 'conectando…', 'warn');
    else pill(tabEl, 'sem conexão com o app', 'bad');
    if (state!.language && state!.language !== 'en') {
      showMessage('O áudio parece não estar em inglês. Escolha a versão Dub do episódio.');
    }
    renderTranslator(state!.translator);
    renderLookahead(state!);
  } else if (elsewhere) {
    pill(tabEl, 'ligada em outra aba', 'warn');
  } else {
    pill(tabEl, 'desligada');
  }
  if (state?.error) showMessage(state.error);

  toggle.textContent = here ? 'Desligar legenda' : 'Ligar legenda nesta aba';
  toggle.classList.toggle('stop', here);
  for (const [name, box] of Object.entries(boxes)) box.checked = settings[name as keyof typeof boxes];
  for (const radio of engineRadios) radio.checked = radio.value === settings.ptEngine;
  ptAllRow.hidden = settings.ptEngine !== 'deepl';
}

async function onToggle(): Promise<void> {
  if (!activeTab?.id) return;
  toggle.disabled = true;
  showMessage(null);
  try {
    if (state?.tabId === activeTab.id) {
      state = await send<CaptionState>({ type: 'stop' });
    } else {
      // Must be called from a user gesture in the extension (this click).
      const streamId = await chrome.tabCapture.getMediaStreamId({ targetTabId: activeTab.id });
      state = await send<CaptionState>({ type: 'start', tabId: activeTab.id, streamId });
    }
  } catch (err) {
    const text = err instanceof Error ? err.message : String(err);
    showMessage(
      text.includes('active stream')
        ? 'Esta aba já está sendo capturada. Desligue e tente de novo.'
        : `Não consegui capturar o áudio: ${text}`,
    );
  } finally {
    toggle.disabled = false;
    render();
  }
}

async function init(): Promise<void> {
  [activeTab] = await chrome.tabs.query({ active: true, currentWindow: true });
  settings = await loadSettings();
  state = await send<CaptionState>({ type: 'get-state' });
  render();
  probeCompanion();

  toggle.addEventListener('click', () => void onToggle());
  for (const [name, box] of Object.entries(boxes)) {
    box.addEventListener('change', async () => {
      settings = await saveSettings({ [name]: box.checked });
    });
  }
  for (const radio of engineRadios) {
    radio.addEventListener('change', async () => {
      if (!radio.checked) return;
      settings = await saveSettings({ ptEngine: radio.value as PtEngine });
      render();
      renderTranslator(null);
    });
  }
  chrome.storage.session.onChanged.addListener((changes) => {
    if (changes.captionState) {
      state = changes.captionState.newValue as CaptionState;
      render();
    }
  });
}

void init();
