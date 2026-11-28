import { COMPANION_URL, type CaptionState, type CompanionEvent, type PopupRequest } from '@/utils/protocol';

const companionEl = document.getElementById('companion')!;
const tabEl = document.getElementById('tab')!;
const messageEl = document.getElementById('message')!;
const toggle = document.getElementById('toggle') as HTMLButtonElement;

let activeTab: chrome.tabs.Tab | undefined;
let state: CaptionState | null = null;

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

/** Opens a short-lived connection just to read the companion's status. */
function probeCompanion(): void {
  const socket = new WebSocket(COMPANION_URL);
  const timer = setTimeout(() => socket.close(), 1500);
  socket.onmessage = (e) => {
    const ev = JSON.parse(e.data as string) as CompanionEvent;
    if (ev.type === 'hello') {
      if (ev.state === 'ready') pill(companionEl, `pronto · ${ev.device.toUpperCase()}`, 'ok');
      else if (ev.state === 'loading') pill(companionEl, 'carregando modelo…', 'warn');
      else pill(companionEl, 'erro', 'bad');
    }
    clearTimeout(timer);
    socket.close();
  };
  socket.onerror = () => {
    clearTimeout(timer);
    pill(companionEl, 'desligado', 'bad');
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
  } else if (elsewhere) {
    pill(tabEl, 'ligada em outra aba', 'warn');
  } else {
    pill(tabEl, 'desligada');
  }
  if (state?.error) showMessage(state.error);

  toggle.textContent = here ? 'Desligar legenda' : 'Ligar legenda nesta aba';
  toggle.classList.toggle('stop', here);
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
  state = await send<CaptionState>({ type: 'get-state' });
  render();
  probeCompanion();
  toggle.addEventListener('click', () => void onToggle());
  chrome.storage.session.onChanged.addListener((changes) => {
    if (changes.captionState) {
      state = changes.captionState.newValue as CaptionState;
      render();
    }
  });
}

void init();
