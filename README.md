# Insta Transcritor

Recebe um **link de vídeo do Instagram** (reel/post público), o **@ de um perfil**
(para transcrever todos os Reels de uma vez, separados por `VÍDEO 1`, `VÍDEO 2`…) —
ou um **arquivo de vídeo/áudio enviado manualmente como fallback** — e devolve um
`transcricao.txt`. Além do download no navegador, **toda transcrição é salva em
`saidas/transcricao.txt`** (e uma cópia com data/hora), então o arquivo sempre existe
no disco mesmo se o navegador bloquear o download.

Tudo roda localmente: **sem API paga, sem conta, sem nuvem**.

```
link do Instagram ──┐
@ de um perfil ─────┼─> lista Reels (com pausas) ─> yt-dlp (um por vez) ─> ffmpeg ─> faster-whisper ─> txt (download + saidas/)
arquivo enviado ────┘
```

## Requisitos

- **Python 3.10+** (testado com Python 3.12)
- **Internet na primeira transcrição** para baixar o modelo Whisper (`small`, ~460 MB).
  Depois o modelo fica em cache (`~/.cache/huggingface`) e funciona offline.
- **FFmpeg**: se estiver instalado no sistema, é usado. Se não estiver, o app usa o
  binário embutido do pacote `imageio-ffmpeg` (instalado via `pip`, sem `sudo`).
- ~1 GB de RAM livre para o modelo `small` em CPU (`int8`).

## Rodar

```bash
cd insta-transcritor
./run.sh
```

Abra **http://127.0.0.1:8000** no navegador.

O `run.sh` cria o `.venv` e instala as dependências na primeira vez. Para controlar
porta/host: `PORT=8080 ./run.sh` ou `HOST=0.0.0.0 ./run.sh` (este último expõe na
rede local — use só se precisar acessar do celular).

### Manualmente (Linux/macOS)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn app:app --host 127.0.0.1 --port 8000
```

### Manualmente (Windows PowerShell)

```powershell
py -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
uvicorn app:app --host 127.0.0.1 --port 8000
```

## Como usar

1. **Link do Instagram:** na aba **Link único**, cole `https://www.instagram.com/reel/...`
   (ou `/p/...`, `/tv/...`) e clique em **Transcrever link**.
2. **Perfil inteiro (@):** na aba **Perfil (@)**, digite `@criador` (ou
   `instagram.com/criador`) e clique em **Transcrever todos os Reels**. O app guarda a
   lista de links, baixa e transcreve **um por vez**, com pausas automáticas, e junta
   tudo em um único `.txt` com cada vídeo identificado. Opcionalmente, preencha
   **Máximo de Reels** para limitar a quantidade (vazio = todos) e escolha **Ordenar
   por**: **Mais recentes** ou **Mais vistos (Top por visualizações)** — por exemplo,
   `Máximo = 10` + `Mais vistos` gera o Top 10 por visualizações.
3. **Fallback:** na aba **Arquivo**, se o Instagram bloquear (post privado, login,
   mudança no site), baixe o vídeo pelo navegador/celular e envie em **Envie o vídeo ou
   áudio**. Formatos comuns como MP4, MOV, MP3, WAV, M4A, OGG funcionam.
4. Quando terminar, o download de `transcricao.txt` é disparado, o texto aparece na
   tela (com botões **Baixar .txt** e **Copiar texto**) e o arquivo fica salvo em
   `insta-transcritor/saidas/transcricao.txt` — a data/hora também é mostrada na tela,
   com um link **Abrir .txt** para visualizar no navegador. Uma cópia com timestamp
   (`transcricao-AAAAMMDD-HHMMSS.txt`) é mantida na mesma pasta como histórico.

> Se o download automático do navegador não aparecer (alguns navegadores embutidos
> bloqueiam downloads), abra `saidas/transcricao.txt` diretamente na pasta do projeto
> ou use **Abrir .txt** na tela.

O modelo padrão é `small` com idioma `pt` (dá para trocar para `Detectar`/`auto` ou
outro idioma na própria tela). Áudios longos levam mais tempo; o progresso aparece
com o tempo decorrido.

## Transcrever um perfil inteiro (@)

- O app abre a aba **Reels** do perfil, coleta os links e depois baixa/transcreve cada
  Reel **um por vez**, na ordem escolhida. O resultado é salvo incrementalmente
  em `saidas/`: se o processo for interrompido, o que já foi transcrito permanece.
- **Mais vistos (Top N):** a contagem de visualizações (`play_count`) vem da própria
  página pública dos Reels. O app ordena por ela (maior primeiro), pega os N primeiros
  conforme o **Máximo de Reels** e mostra `Visualizações: ...` em cada bloco do `.txt`.
  Reels com contagem oculta vão para o final. Com cookies, todas as páginas disponíveis
  são varridas antes de ordenar; sem cookies, o Top considera apenas os Reels que o
  Instagram entregou (normalmente os 12 mais recentes).
- Formato do arquivo combinado: cabeçalho com `@perfil`, data, total de Reels e idioma;
  depois cada bloco `VÍDEO 1 DE N`, `VÍDEO 2 DE N`… com o link (e visualizações, quando
  disponíveis) e a transcrição; ao final, um resumo com transcritos, falhas e não
  processados.
- **Pausas contra bloqueio:** há uma pausa aleatória entre páginas da listagem
  (`PROFILE_PAGE_DELAY`, padrão 3,5 s) e entre um Reel e outro (`PROFILE_REEL_DELAY`,
  padrão 8 s), além do tempo natural de transcrição. Se o Instagram responder `429` ou
  pedir para aguardar, o lote para cedo em vez de insistir; se três Reels seguidos
  falharem (sinal de limite/login), o lote também para e salva o parcial.
- **Limite sem login:** sem cookies, a página pública do Instagram costuma entregar só
  os **12 Reels mais recentes**. O app avisa na tela e no arquivo quando isso acontece.
  Para varrer o perfil completo (paginação), use os cookies de uma sessão logada:
  ```bash
  YTDLP_COOKIES=/caminho/para/cookies.txt ./run.sh
  # ou
  YTDLP_COOKIES_FROM_BROWSER=firefox ./run.sh
  ```
  Os mesmos cookies já usados pelo yt-dlp são aproveitados na listagem.
- Apenas a aba **Reels** é considerada; posts de feed com vídeo (sem ser Reel) não
  entram. Perfis privados exigem cookies de uma conta que siga o perfil.
- O lote roda em segundo plano no servidor: dá para acompanhar o progresso pela tela
  (ou recarregar a página e retomar o acompanhamento), e há um botão **Cancelar** que
  interrompe após o passo atual, preservando o parcial já salvo. Só um lote de perfil
  roda por vez.

> Use com moderação: o Instagram pode bloquear temporariamente o IP mesmo com pausas.
> Aumente `PROFILE_PAGE_DELAY` e `PROFILE_REEL_DELAY` se notar bloqueios frequentes.

## Quando o link do Instagram falha

O Instagram muda com frequência e costuma exigir login/cookies. Nessa ordem:

1. **Atualize o yt-dlp** (o do sistema costuma estar velho):
   ```bash
   .venv/bin/pip install -U yt-dlp
   ```
2. **Use cookies de uma sessão logada** no navegador:
   - Exporte os cookies do Instagram em formato Netscape (`cookies.txt`) com uma
     extensão de navegador (ex.: *Get cookies.txt LOCALLY*) e rode:
     ```bash
     YTDLP_COOKIES=/caminho/para/cookies.txt ./run.sh
     ```
   - Ou deixe o yt-dlp ler direto do navegador (funciona melhor com Firefox):
     ```bash
     YTDLP_COOKIES_FROM_BROWSER=firefox ./run.sh
     ```
     (também aceita `chrome`, `chromium`, `edge`, etc.)
3. **Use o upload manual do vídeo/áudio** na própria tela — sempre funciona e mantém o
   fluxo de transcrição.

> Cookies dão acesso à sua conta: use só na sua máquina e nunca compartilhe o arquivo.

## Configuração (variáveis de ambiente)

| Variável | Padrão | O que faz |
| --- | --- | --- |
| `WHISPER_MODEL` | `small` | Modelo (`tiny`, `base`, `small`, `medium`, `large-v3`…). `base` é mais rápido; `medium` mais preciso e bem mais pesado. |
| `WHISPER_DEVICE` | `cpu` | `cpu` ou `cuda`. |
| `WHISPER_COMPUTE_TYPE` | `int8` | `int8` (CPU), `float16` (GPU), etc. |
| `WHISPER_LANGUAGE` | `pt` | Idioma padrão do formulário; `auto` para detectar. |
| `MAX_UPLOAD_MB` | `300` | Tamanho máximo do arquivo enviado. |
| `YTDLP_COOKIES` | — | Caminho de um `cookies.txt` (formato Netscape) para o yt-dlp e para a listagem de perfis. |
| `YTDLP_COOKIES_FROM_BROWSER` | — | Navegador para o yt-dlp pegar cookies (`firefox`, `chrome`, …); também usado na listagem. |
| `FFMPEG_BINARY` | — | Caminho de um ffmpeg específico (senão usa o do sistema ou o do `imageio-ffmpeg`). |
| `ALLOW_ANY_URL` | — | `1` libera links de outros sites além do Instagram (o padrão só aceita Instagram). |
| `OUTPUT_DIR` | `saidas/` | Pasta onde as transcrições `.txt` são gravadas. |
| `PROFILE_PAGE_DELAY` | `3.5` | Pausa média (segundos) entre páginas da listagem de Reels de um perfil; `0` desliga. |
| `PROFILE_REEL_DELAY` | `8` | Pausa média (segundos) entre um Reel e outro no lote; `0` desliga. |
| `PROFILE_MAX_REELS` | `0` | Limite padrão de Reels por perfil (`0` = todos). Pode ser sobrescrito na tela. |
| `PROFILE_MAX_PAGES` | `200` | Trava de segurança para a paginação (≈12 Reels por página). |

Exemplos:

```bash
WHISPER_MODEL=base ./run.sh
YTDLP_COOKIES=~/cookies.txt WHISPER_MODEL=medium PORT=8080 ./run.sh
```

## API

- `GET /` — interface.
- `GET /api/status` — modelo, dispositivo, se o modelo já foi carregado, ffmpeg, limite.
- `GET /api/arquivo/{nome}` — serve um `.txt` salvo em `saidas/` (ex.: `transcricao.txt`
  ou `transcricao-20261228-001102.txt`). Abre inline; com `?download=1` baixa como anexo.
- `POST /api/transcrever` — `multipart/form-data` com:
  - `url` **ou** `file` (se os dois vierem, o arquivo tem prioridade);
  - `language` opcional (`pt`, `en`, `es`, `auto`…).
  - Resposta de sucesso: `text/plain; charset=utf-8` com `Content-Disposition: attachment; filename="transcricao.txt"`,
    e os headers `X-Arquivo-Salvo` (cópia com timestamp) e `X-Arquivo-Atual` (`transcricao.txt`).
  - Erros: JSON `{"detail": "..."}`.
- `POST /api/perfil` — inicia a transcrição em lote de um perfil. `multipart/form-data` com:
  - `perfil`: `@criador`, `criador` ou URL do perfil;
  - `language` opcional (`pt`, `en`, `es`, `auto`…);
  - `max_reels` opcional (inteiro > 0; vazio ou `0` = todos);
  - `ordenacao` opcional: `recentes` (padrão) ou `vistos` (ordena por `play_count`
    e aplica o Top N depois de ordenar).
  - Resposta `202` com o estado inicial do job (JSON); erro `400`/`422` para perfil inválido,
    `409` se já houver um lote ativo.
- `GET /api/perfil/{job_id}` — estado do lote para polling: `status` (`listando`,
  `transcrevendo`, `concluido`, `cancelado`, `erro`), `total`, `processados`,
  `sucessos`, `falhas`, `nao_processados`, `percentual`, `etapa`, `aviso`, `arquivo`…
- `POST /api/perfil/{job_id}/cancelar` — pede para cancelar após o passo atual; o parcial
  já transcrito continua salvo.

Exemplo de lote:

```bash
curl -s -F "perfil=@algum_criador" -F "language=pt" -F "max_reels=10" -F "ordenacao=vistos" \
  http://127.0.0.1:8000/api/perfil
# copie o "id" retornado e consulte:
curl -s http://127.0.0.1:8000/api/perfil/ID_DO_JOB
```

Teste rápido com `curl`:

```bash
curl -s -o transcricao.txt -w '%{http_code}\n' \
  -F "file=@meu-video.mp4" -F "language=pt" \
  http://127.0.0.1:8000/api/transcrever

curl -s -o transcricao.txt -w '%{http_code}\n' \
  -F "url=https://www.instagram.com/reel/XXXXXXXXX/" -F "language=pt" \
  http://127.0.0.1:8000/api/transcrever
```

## Estrutura

```
insta-transcritor/
├── app.py              backend FastAPI (yt-dlp + ffmpeg + faster-whisper)
├── static/index.html   interface de uma tela (HTML/CSS/JS puro, sem build)
├── requirements.txt    dependências Python
├── run.sh              sobe o servidor (cria o .venv se faltar)
├── saidas/             gerada: transcricao.txt + cópias com data/hora (ignorada no git)
└── README.md
```

## Detalhes e limites

- O download e a transcrição rodam fora do event loop (`asyncio.to_thread`), e o lote de
  perfil usa uma thread em segundo plano; a transcrição é serializada com um lock — é
  um app local para uma pessoa; não é um servidor multiusuário.
- Os arquivos temporários de trabalho (download e WAV normalizado) ficam em uma pasta
  temporária do sistema e são apagados ao fim de cada vídeo/arquivo. No lote de perfil,
  cada Reel usa uma pasta temporária própria, descartada assim que termina. Permanecem
  apenas o cache do modelo Whisper e as transcrições gravadas em `saidas/`.
- O lote de perfil é mantido em memória: se o servidor for reiniciado no meio, o
  andamento se perde, mas o `.txt` parcial já gravado em `saidas/` permanece. A saída
  combinada segue o mesmo padrão de nome (`transcricao-AAAAMMDD-HHMMSS.txt`) e atualiza
  `transcricao.txt` a cada Reel concluído com sucesso.
- A listagem de Reels usa a página pública `/perfil/reels/` e a consulta interna de
  paginação do Instagram (`doc_id` pode mudar quando o Instagram atualizar; se a
  paginação parar, o lote avisa e processa os links já encontrados).
- Por padrão só links do Instagram são aceitos; o servidor escuta em `127.0.0.1`.
- Primeira execução é mais lenta por causa do download do modelo. Se a memória estiver
  apertada, use `WHISPER_MODEL=base`; se precisar de mais precisão, `medium` (mais lento).
- Se o vídeo não tiver fala detectável, a API responde `422` com uma mensagem explicando.
- `large-v3`/`medium` em CPU podem ficar bem lentos; para uso pesado, considere GPU
  (`WHISPER_DEVICE=cuda WHISPER_COMPUTE_TYPE=float16`).
