# English CC

Legendas em inglês para animes dublados no navegador (Brave/Chrome), geradas pelo Whisper
rodando na sua GPU. Feito para treinar listening: você ouve e lê as mesmas palavras.

Dois modos trabalham juntos:

- **Sem atraso (antecipado):** a extensão percebe a playlist HLS (`.m3u8`) que o player carrega e
  passa o endereço (com os cabeçalhos que o player usou) para o app local, que baixa só o áudio e
  transcreve **à frente** do vídeo (~40× mais rápido que o tempo real). A legenda já está pronta
  quando a fala acontece, com o horário de cada palavra.
- **Ao vivo (reserva):** se o stream não for encontrado ou falhar, o áudio da aba é capturado e
  transcrito na hora (1–2 s de atraso).

```
player (iframe) ──.m3u8 + cabeçalhos──▶ extensão ──▶ app local: baixa o áudio, Whisper à frente ─┐
aba do anime ────────áudio da aba─────▶ extensão ──▶ app local: Whisper ao vivo (reserva) ───────┤
      ▲                                                                                          │
      └──────────────── legenda no horário do vídeo ◀── WebSocket 127.0.0.1:8765 ◀──────────────┘
```

- `companion/`: app local em Python (`faster-whisper`, WebSocket, SQLite, ícone na bandeja).
- `extension/`: extensão Manifest V3 (TypeScript + WXT).

## Status

- [x] Etapa 1: Whisper `large-v3-turbo` na GPU, captura da aba, legenda por cima do vídeo (também em tela cheia)
- [x] Etapa 2: português via DeepL (mouse na legenda ou **T**) + legendas salvas por episódio
- [x] Etapa 3: karaokê, atalhos, pausa automática, velocidade, clique na palavra + vocabulário
- [x] Etapa 4: transcrição antecipada pelo stream HLS (legenda sem atraso)
- [ ] Etapa 5: exportação para o Anki, modo tradução (áudio em japonês)

## Instalação

### 1. App local (uma vez)

```powershell
cd companion
py -3.12 -m venv .venv
.venv\Scripts\pip install -r requirements.txt
```

Na primeira execução ele baixa o modelo do Whisper (~1,6 GB) para o cache do Hugging Face.

#### Chave do DeepL (para o português)

1. Crie uma conta **DeepL API Free** em <https://www.deepl.com/pro-api> (500 mil caracteres/mês grátis).
2. Copie a chave em *Account → API Keys* (termina em `:fx`).
3. Menu da bandeja → **Configurar (chave do DeepL)…** e cole em `deepl_api_key`:

   ```json
   { "deepl_api_key": "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx:fx", "target_lang": "PT-BR" }
   ```

   Salve; não precisa reiniciar. O arquivo fica em `%APPDATA%\EnglishCC\config.json`.

Traduções e legendas ficam salvas em `%APPDATA%\EnglishCC\english-cc.sqlite3`, então rever um
episódio não gasta GPU nem cota do DeepL.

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
4. No popup, a linha **Sem atraso** mostra quanto do episódio já foi transcrito à frente. Nos primeiros ~20 s ela fica em **sincronizando…**: o app compara o som da aba com o do stream para alinhar os relógios; até lá, a legenda vem do modo ao vivo.
   Se aparecer "stream não encontrado", recarregue a página com a legenda ligada e dê play.

### Atalhos (com a legenda ligada)

| Tecla | Ação |
|---|---|
| **R** | repetir a frase atual (volta ao começo dela) |
| **[** / **]** | mais devagar / mais rápido (0.5× a 1×) |
| **T** | português sempre visível (sem isso, só passando o mouse na legenda) |
| **A** | pausa automática no fim de cada frase; **Espaço** continua |
| **C** | esconder / mostrar a legenda |
| clique numa palavra | pausa, mostra a tradução da palavra naquela frase e permite **salvar** no vocabulário |
| **D** | faltou legenda? salva os últimos ~45 s (áudio, legendas e log) em `companion\debug` para análise |

As últimas palavras salvas aparecem no popup.

Para ver os logs ao vivo, use `companion\start-console.bat`. Os logs também ficam em
`%APPDATA%\EnglishCC\logs\companion.log` (menu da bandeja → *Abrir pasta de logs*).

## Problemas comuns

| Sintoma | O que fazer |
|---|---|
| "App local desligado" na legenda | Rode `companion\start.bat` e espere o ponto verde. |
| "Esta aba já está sendo capturada" | Desligue a legenda, recarregue a aba e ligue de novo. |
| Ícone da bandeja não aparece | Rode `start-console.bat` e veja o erro no console. |
| Legenda não aparece, mas o status diz "ligada" | O player pode ter sido recriado; pause/play ou recarregue a página. |
| "Português indisponível" | Veja a linha DeepL no popup: sem chave, chave inválida ou cota esgotada. |
| "Sem atraso: stream não encontrado" | Recarregue a página (F5) e dê play: a extensão só vê a playlist quando o player a pede. Depois de ~25 s sem stream, o log lista o que a aba carregou (linhas `no HLS playlist found`). |
| Karaokê não aparece | Ele só funciona no modo sem atraso (ou ao rever um trecho): no modo ao vivo a frase chega depois de falada. |
| "Sem atraso: falhou" | Passe o mouse na linha para ver o motivo; o modo ao vivo continua funcionando. Detalhes no log. |
