# English CC

Legendas em inglês **ao vivo** para animes dublados no navegador (Brave/Chrome), geradas pelo
Whisper rodando na sua GPU. Feito para treinar listening: você ouve e lê as mesmas palavras.

```
aba do anime ──áudio──▶ extensão (offscreen) ──PCM 16 kHz──▶ app local (Whisper na GPU)
      ▲                                                            │
      └──────────── legenda por cima do vídeo ◀── WebSocket ───────┘
```

- `companion/`: app local em Python (`faster-whisper` + WebSocket em `127.0.0.1:8765` + ícone na bandeja).
- `extension/`: extensão Manifest V3 (TypeScript + WXT).

## Status: Etapa 1

- [x] App local com Whisper `large-v3-turbo` na GPU (CUDA, float16)
- [x] Captura do áudio da aba e legenda em inglês por cima do vídeo (inclusive em tela cheia)
- [x] Texto provisório enquanto a pessoa fala, frase final depois da pausa
- [x] Detecção de idioma (avisa se o áudio não for inglês)
- [ ] Etapa 2: português via DeepL (escondido até pedir) + cache por episódio
- [ ] Etapa 3: karaokê, atalhos (R, T, A, [ ], C), pausa automática, vocabulário
- [ ] Etapa 4: transcrição antecipada pelo stream (legenda sem atraso)
- [ ] Etapa 5: exportação para o Anki, modo tradução (áudio em japonês)

## Instalação

### 1. App local (uma vez)

```powershell
cd companion
py -3.12 -m venv .venv
.venv\Scripts\pip install -r requirements.txt
```

Na primeira execução ele baixa o modelo do Whisper (~1,6 GB) para o cache do Hugging Face.

### 2. Extensão

```powershell
cd extension
npm install
npm run build
```

No Brave/Chrome:

1. Abra `brave://extensions` (ou `chrome://extensions`).
2. Ligue o **Modo do desenvolvedor**.
3. **Carregar sem compactação** → escolha `extension\.output\chrome-mv3`.
4. Fixe o ícone **CC** na barra.

Depois de mudar o código: `npm run build` e clique em ↻ na extensão.

## Uso

1. Rode `companion\start.bat`. Aparece um ícone **CC** na bandeja do Windows
   (ponto amarelo = carregando, verde = pronto).
2. Abra o episódio **Dub** no anisuge.tv e dê play.
3. Clique no ícone da extensão → **Ligar legenda nesta aba**.

Para ver os logs ao vivo, use `companion\start-console.bat`. Os logs também ficam em
`%APPDATA%\EnglishCC\logs\companion.log` (menu da bandeja → *Abrir pasta de logs*).

## Problemas comuns

| Sintoma | O que fazer |
|---|---|
| "App local desligado" na legenda | Rode `companion\start.bat` e espere o ponto verde. |
| "Esta aba já está sendo capturada" | Desligue a legenda, recarregue a aba e ligue de novo. |
| Ícone da bandeja não aparece | Rode `start-console.bat` e veja o erro no console. |
| Legenda não aparece, mas o status diz "ligada" | O player pode ter sido recriado; pause/play ou recarregue a página. |
