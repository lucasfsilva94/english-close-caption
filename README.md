<div align="center">
  <img src="extension/public/icon/128.png" width="96" alt="English CC logo" />

  # English CC
  *Legendas em inglês, palavra por palavra, para animes dublados no navegador, geradas pelo Whisper na sua GPU.*

  [![Chrome Extension](https://img.shields.io/badge/Brave_%2F_Chrome-Manifest_V3-4285F4?style=flat-square&logo=googlechrome&logoColor=white)](https://developer.chrome.com/docs/extensions/develop/migrate/what-is-mv3) [![Version](https://img.shields.io/badge/Version-v1.1.0-CC0000?style=flat-square&logo=github&logoColor=white)](https://github.com/lucasfsilva94/english-close-caption/releases/latest) [![TypeScript](https://img.shields.io/badge/TypeScript-WXT-3178C6?style=flat-square&logo=typescript&logoColor=white)](https://wxt.dev) [![Python](https://img.shields.io/badge/Python-3.12-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/downloads/) [![Whisper](https://img.shields.io/badge/Whisper-large--v3--turbo_(CUDA)-76B900?style=flat-square&logo=nvidia&logoColor=white)](https://github.com/SYSTRAN/faster-whisper) [![DeepL](https://img.shields.io/badge/DeepL-PT--BR-0F2B46?style=flat-square&logo=deepl&logoColor=white)](https://www.deepl.com/pro-api)

  [Projeto](#-projeto) • [Funcionalidades](#️-funcionalidades) • [Atalhos](#️-atalhos) • [Estrutura](#-estrutura-do-repositório) • [Instalação](#-instalação) • [Uso](#️-uso) • [Problemas comuns](#-problemas-comuns)
</div>

---

## 🧩 Projeto

**English CC** é uma extensão para Brave/Chrome (Manifest V3) feita para treinar *listening*: enquanto o anime dublado em inglês toca (por exemplo no [anisuge.tv](https://anisuge.tv)), a legenda mostra **as mesmas palavras que você está ouvindo**, com a palavra falada destacada (karaokê) e a tradução em português a um passe de mouse.

A transcrição é feita por um **app local** em Python, que roda o [faster-whisper](https://github.com/SYSTRAN/faster-whisper) (`large-v3-turbo`) na sua placa NVIDIA. O português vem, por padrão, de um **tradutor que também roda no seu PC** ([OPUS-MT](https://huggingface.co/Helsinki-NLP/opus-mt-tc-big-en-pt)): grátis e sem limite. O áudio nunca sai do seu PC, e só se você escolher o DeepL o texto das frases é enviado para lá.

Dois modos trabalham juntos:

- **Sem atraso (antecipado):** a extensão percebe a playlist HLS (`.m3u8`) que o player carrega e passa o endereço (com os cabeçalhos que o player usou) para o app, que baixa só o áudio e transcreve **à frente** do vídeo (~40× mais rápido que o tempo real). A legenda já está pronta quando a fala acontece, com o horário de cada palavra.
- **Ao vivo (reserva):** se o stream não for encontrado ou falhar, o áudio da aba é capturado e transcrito na hora (1–2 s de atraso).

```text
player (iframe) ──.m3u8 + cabeçalhos──▶ extensão ──▶ app local: baixa o áudio, Whisper à frente ─┐
aba do anime ────────áudio da aba─────▶ extensão ──▶ app local: Whisper ao vivo (reserva) ───────┤
      ▲                                                                                          │
      └──────────────── legenda no horário do vídeo ◀── WebSocket 127.0.0.1:8765 ◀──────────────┘
```

---

## ⚙️ Funcionalidades

- **Legenda sem atraso com karaokê:** cada palavra acende no momento em que é falada. O app alinha o relógio do stream com o do vídeo comparando o som dos dois.
- **Escolha da faixa dublada:** o stream costuma trazer a dublagem em inglês e o áudio original em japonês; o app escolhe a faixa pelo rótulo e confirma ouvindo um trecho de cada uma.
- **Falas gritadas e em meio a lutas:** trechos que ficaram sem legenda são ouvidos de novo em pedaços curtos, com filtros contra música, silêncio, frases que o Whisper inventa ("We'll be right back") e gritos.
- **Português a um passe de mouse:** passe o mouse na legenda (ou aperte **T**) para ver a tradução PT-BR. No popup você escolhe o **Tradutor**:
  - **Local** (padrão): OPUS-MT na sua GPU (~20 ms por frase, ~240 MB baixados na primeira vez). Grátis e ilimitado, já com os nomes da dublagem brasileira (Freeza, Saiyajin). Erra mais em gírias ("Get a load of this").
  - **DeepL**: tradução melhor, usa a cota da **DeepL API Free**. Só as frases que você pede são enviadas; para traduzir o episódio inteiro de antemão, marque *Traduzir todas as frases antes*.
- **Clique na palavra:** pausa o vídeo, mostra a tradução da palavra naquela frase e permite **salvar no vocabulário** (as últimas aparecem no popup).
- **Ferramentas de estudo:** repetir a frase atual, pausa automática no fim de cada frase e velocidade de 0.5× a 1×.
- **Funciona em tela cheia** e dentro do iframe do player (overlay em Shadow DOM).
- **Tudo salvo por episódio:** legendas e traduções ficam num SQLite local. Rever um episódio não gasta GPU nem cota do DeepL.
- **Sem legenda na abertura/encerramento** quando a música é em outro idioma.
- **Diagnóstico com um toque:** faltou legenda? A tecla **D** salva os últimos ~45 s (áudio, legendas e log) para análise.

---

## ⌨️ Atalhos

Com a legenda ligada:

| Tecla | Ação |
|---|---|
| **R** | repetir a frase atual (volta ao começo dela) |
| **[** / **]** | mais devagar / mais rápido (0.5× a 1×) |
| **T** | português sempre visível (sem isso, só passando o mouse na legenda). Com o DeepL, cada frase que aparece é traduzida, o que gasta mais cota |
| **A** | pausa automática no fim de cada frase; **Espaço** continua |
| **C** | esconder / mostrar a legenda |
| clique numa palavra | pausa, mostra a tradução da palavra naquela frase e permite **salvar** no vocabulário |
| **D** | faltou legenda? salva os últimos ~45 s em `companion\debug` para análise |

---

## 📁 Estrutura do Repositório

```text
english-close-caption/
├── companion/                     # App local (Python 3.12) com ícone na bandeja do Windows
│   ├── ecc_companion/
│   │   ├── __main__.py            # Entrada: servidor WebSocket + ícone da bandeja
│   │   ├── server.py              # WebSocket 127.0.0.1:8765 (protocolo com a extensão)
│   │   ├── session.py             # Uma aba: modo ao vivo, modo antecipado, relógios e dump (tecla D)
│   │   ├── transcriber.py         # faster-whisper na GPU, filtros de alucinação
│   │   ├── lookahead.py           # Transcrição antecipada em janelas de 45 s + segunda passada em clipes
│   │   ├── hls.py                 # Leitura de playlists HLS, escolha da faixa de áudio, AES-128
│   │   ├── calibrate.py           # Alinha o stream ao vídeo pela envoltória do som
│   │   ├── translator.py          # Português: tradutor local ou DeepL (frases e palavras), com cache
│   │   ├── local_mt.py            # Tradutor local: OPUS-MT en→pt no CTranslate2 (GPU)
│   │   ├── store.py               # SQLite: legendas por episódio, traduções, vocabulário
│   │   ├── config.py              # %APPDATA%\EnglishCC\config.json
│   │   ├── tray.py                # Menu da bandeja (configurar, logs, sair)
│   │   └── cuda_paths.py          # Encontra as DLLs CUDA instaladas pelo pip
│   ├── install.bat                # Cria o ambiente Python e instala as dependências
│   ├── start.bat                  # Inicia o app na bandeja
│   ├── start-console.bat          # Inicia com o log no console (depuração)
│   └── requirements.txt
├── extension/                     # Extensão Manifest V3 (TypeScript + WXT)
│   ├── entrypoints/
│   │   ├── background.ts          # Service worker: captura da aba, conexão com o app
│   │   ├── offscreen/             # Documento offscreen: AudioWorklet → PCM 16 kHz
│   │   ├── content/               # Overlay da legenda (karaokê, atalhos, clique na palavra)
│   │   ├── hls-hook.content.ts    # Detecta a playlist .m3u8 que o player pede
│   │   └── popup/                 # Ligar/desligar, status, vocabulário
│   ├── public/                    # Ícones e o worklet de áudio
│   ├── utils/protocol.ts          # Tipos das mensagens extensão ↔ app
│   └── wxt.config.ts
└── README.md
```

---

## 🚀 Instalação

**Requisitos:** Windows 10/11, placa **NVIDIA** com ~4 GB de VRAM livre (testado numa RTX 4070 SUPER), [Python 3.12](https://www.python.org/downloads/) e Brave ou Chrome.

### Pela release (recomendado)

1. Baixe os dois arquivos da [última release](https://github.com/lucasfsilva94/english-close-caption/releases/latest):
   - `english-cc-companion-v1.1.0.zip` (app local)
   - `english-cc-extension-v1.1.0.zip` (extensão)
2. **App local:** extraia o `english-cc-companion` numa pasta fixa (ex.: `C:\EnglishCC`) e dê dois cliques em **`install.bat`**. Ele cria o ambiente Python e baixa as dependências (alguns GB).
3. **Extensão:** extraia o zip da extensão numa pasta fixa (ex.: `C:\EnglishCC\extensao`). Não apague essa pasta depois; o navegador carrega a extensão de lá.
4. Abra `brave://extensions` (ou `chrome://extensions`), ligue o **Modo do desenvolvedor**, clique em **Carregar sem compactação** e escolha a pasta da extensão.
5. Fixe o ícone **CC** na barra do navegador.

### Pelo código-fonte

```powershell
git clone https://github.com/lucasfsilva94/english-close-caption.git
cd english-close-caption\companion
.\install.bat
cd ..\extension
npm install
npm run build
```

Carregue `extension\.output\chrome-mv3` como no passo 4 acima. Depois de mudar o código: `npm run build` e clique em ↻ na extensão.

### Chave do DeepL (opcional)

1. Crie uma conta **DeepL API Free** em <https://www.deepl.com/pro-api> (500 mil caracteres/mês grátis).
2. Copie a chave em *Account → API Keys* (termina em `:fx`).
3. Menu da bandeja → **Configurar (chave do DeepL)…** e cole em `deepl_api_key`:

   ```json
   { "deepl_api_key": "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx:fx", "target_lang": "PT-BR" }
   ```

   Salve; não precisa reiniciar. O arquivo fica em `%APPDATA%\EnglishCC\config.json`.

Sem a chave tudo funciona com o tradutor local; a chave só é usada quando você escolhe **DeepL** no popup.

---

## ▶️ Uso

1. Rode `companion\start.bat`. Aparece um ícone **CC** na bandeja do Windows (ponto amarelo = carregando, verde = pronto). Na primeira vez ele baixa o modelo do Whisper (~1,6 GB).
2. Abra o episódio **dublado** no anisuge.tv e dê play.
3. Clique no ícone da extensão → **Ligar legenda nesta aba**.
4. No popup, a linha **Sem atraso** mostra quanto do episódio já foi transcrito à frente. Nos primeiros ~20 s ela fica em **sincronizando…**: o app compara o som da aba com o do stream para alinhar os relógios; até lá, a legenda vem do modo ao vivo.
   Se aparecer "stream não encontrado", recarregue a página com a legenda ligada e dê play.
5. Para fechar o app: ícone da bandeja → **Sair**.

Legendas, traduções e vocabulário ficam em `%APPDATA%\EnglishCC\english-cc.sqlite3`; os logs em `%APPDATA%\EnglishCC\logs\companion.log` (menu da bandeja → *Abrir pasta de logs*). Para ver os logs ao vivo, use `companion\start-console.bat`.

---

## 🛠 Problemas comuns

| Sintoma | O que fazer |
|---|---|
| "App local desligado" na legenda | Rode `companion\start.bat` e espere o ponto verde. |
| "App local desatualizado" | Feche o app (bandeja → **Sair**) e rode `start.bat` de novo. |
| "Esta aba já está sendo capturada" | Desligue a legenda, recarregue a aba e ligue de novo. |
| Ícone da bandeja não aparece | Rode `start-console.bat` e veja o erro no console. |
| Legenda não aparece, mas o status diz "ligada" | O player pode ter sido recriado; pause/play ou recarregue a página. |
| "Português (DeepL) indisponível" | Veja a linha Português no popup: sem chave, chave inválida ou cota esgotada. Ou volte para o tradutor **Local**. |
| "Tradutor local indisponível" | Na primeira vez ele baixa o modelo (~240 MB) do Hugging Face: confira a internet e reinicie o app. Detalhes no log. |
| "Sem atraso: stream não encontrado" | Recarregue a página (F5) e dê play: a extensão só vê a playlist quando o player a pede. Depois de ~25 s sem stream, o log lista o que a aba carregou (linhas `no HLS playlist found`). |
| Karaokê não aparece | Ele só funciona no modo sem atraso (ou ao rever um trecho): no modo ao vivo a frase chega depois de falada. |
| "Sem atraso: falhou" | Passe o mouse na linha para ver o motivo; o modo ao vivo continua funcionando. Detalhes no log. |
| Faltou a legenda de uma fala | Aperte **D** logo depois dela: o trecho fica salvo em `companion\debug` para análise. |

---

## 🗺 Próximos passos

- [x] Etapa 1: Whisper `large-v3-turbo` na GPU, captura da aba, legenda por cima do vídeo (também em tela cheia)
- [x] Etapa 2: português (tradutor local grátis ou DeepL; mouse na legenda ou **T**) + legendas salvas por episódio
- [x] Etapa 3: karaokê, atalhos, pausa automática, velocidade, clique na palavra + vocabulário
- [x] Etapa 4: transcrição antecipada pelo stream HLS (legenda sem atraso)
- [ ] Etapa 5: exportação para o Anki, modo tradução (áudio em japonês)

---

## 🙏 Créditos

- Transcrição: [faster-whisper](https://github.com/SYSTRAN/faster-whisper) com o modelo Whisper `large-v3-turbo` da OpenAI (MIT).
- Tradutor local: [opus-mt-tc-big-en-pt](https://huggingface.co/Helsinki-NLP/opus-mt-tc-big-en-pt) do Helsinki-NLP / projeto OPUS-MT ([CC-BY 4.0](https://creativecommons.org/licenses/by/4.0/)), na [conversão para CTranslate2](https://huggingface.co/gabrielsmash/opus-mt-tc-big-en-pt-ct2-int8) que o app baixa.
