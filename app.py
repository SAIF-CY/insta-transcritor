"""
Insta Transcritor — link do Instagram (ou arquivo local) -> transcrição .txt
100% local: yt-dlp + ffmpeg + faster-whisper. Sem API paga, sem nuvem.
"""

from __future__ import annotations

import asyncio
import importlib.metadata
import json
import logging
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime
from functools import lru_cache
from http.cookiejar import MozillaCookieJar
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

import requests
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, Response

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
INDEX_HTML = STATIC_DIR / "index.html"

# Configuração por variáveis de ambiente (veja o README).
MODEL_NAME = os.getenv("WHISPER_MODEL", "small").strip() or "small"
DEVICE = os.getenv("WHISPER_DEVICE", "cpu").strip() or "cpu"
COMPUTE_TYPE = os.getenv("WHISPER_COMPUTE_TYPE", "int8").strip() or "int8"
DEFAULT_LANGUAGE = os.getenv("WHISPER_LANGUAGE", "pt").strip() or "pt"
MAX_UPLOAD_BYTES = int(os.getenv("MAX_UPLOAD_MB", "300")) * 1024 * 1024
# Por padrão só links do Instagram são aceitos (evita usar o yt-dlp contra
# endereços arbitrários). Defina ALLOW_ANY_URL=1 para liberar outros sites.
ALLOW_ANY_URL = os.getenv("ALLOW_ANY_URL", "").strip().lower() in {"1", "true", "yes", "on"}

# Toda transcrição também é gravada em disco (além do download no navegador).
OUTPUT_DIR = Path(os.getenv("OUTPUT_DIR", str(BASE_DIR / "saidas"))).expanduser()
ARQUIVO_ATUAL = "transcricao.txt"
_ARQUIVO_RE = re.compile(r"^transcricao(?:-\d{8}-\d{6}(?:-\d+)?)?\.txt$")

TAMANHOS_MODELO_MB = {
    "tiny": 75, "tiny.en": 75,
    "base": 145, "base.en": 145,
    "small": 460, "small.en": 460,
    "medium": 1500, "medium.en": 1500,
    "large-v2": 3000, "large-v3": 3000, "large-v3-turbo": 1600, "turbo": 1600,
    "distil-large-v3": 1500,
}

log = logging.getLogger("insta-transcritor")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


def _env_float(nome: str, padrao: float) -> float:
    try:
        return max(0.0, float(os.getenv(nome, str(padrao))))
    except ValueError:
        return padrao


def _env_int(nome: str, padrao: int) -> int:
    try:
        return max(0, int(os.getenv(nome, str(padrao))))
    except ValueError:
        return padrao


# Perfil inteiro: pausas entre páginas da listagem e entre um vídeo e outro.
# O objetivo é manter a taxa de requisições baixa o suficiente para não parecer
# um bot e evitar bloqueios temporários do Instagram. 0 desliga a pausa.
PROFILE_PAGE_DELAY = _env_float("PROFILE_PAGE_DELAY", 3.5)
PROFILE_REEL_DELAY = _env_float("PROFILE_REEL_DELAY", 8.0)
PROFILE_MAX_REELS = _env_int("PROFILE_MAX_REELS", 0)  # 0 = todos
PROFILE_MAX_PAGES = max(1, _env_int("PROFILE_MAX_PAGES", 200))
IG_REELS_DOC_ID = os.getenv("IG_REELS_DOC_ID", "7845543455542541").strip() or "7845543455542541"
IG_APP_ID_WEB = "936619743392459"
INSTAGRAM_WEB = "https://www.instagram.com"
IG_USERNAME_RE = re.compile(r"^[A-Za-z0-9._]{1,30}$")
IG_RESERVADOS = {
    "p", "reel", "reels", "tv", "explore", "stories", "accounts", "direct",
    "developers", "developer", "about", "legal", "privacy", "terms", "directory",
    "lite", "graphql", "api", "emails", "session", "challenge", "oauth", "web",
    "static", "help", "press", "jobs", "blog", "shop", "creators", "business",
}

app = FastAPI(title="Insta Transcritor", version="1.1.0")

# O modelo é carregado sob demanda (a primeira transcrição baixa/carrega o
# Whisper) e a transcrição é serializada — em CPU não há ganho em rodar duas
# ao mesmo tempo, e isso evita pressão de memória.
_model = None
_model_lock = threading.Lock()
_transcribe_lock = threading.Lock()

# Jobs de perfil rodam em thread e são acompanhados por polling.
_jobs: dict[str, dict[str, Any]] = {}
_jobs_lock = threading.RLock()
_JOB_STATUS_ATIVO = {"listando", "transcrevendo"}


# --------------------------------------------------------------------------
# Utilitários
# --------------------------------------------------------------------------

def _limpar_detalhe(texto: str, limite: int = 300) -> str:
    """Última linha útil de um stderr, sem ANSI e sem stack gigante."""
    texto = re.sub(r"\x1b\[[0-9;]*m", "", texto or "")
    linhas = [ln.strip() for ln in texto.splitlines() if ln.strip()]
    detalhe = linhas[-1] if linhas else ""
    if len(detalhe) > limite:
        detalhe = detalhe[:limite].rstrip() + "…"
    return detalhe


def _sufixo_seguro(filename: str) -> str:
    """Nunca usa o nome original no disco — só uma extensão curta e válida."""
    sufixo = Path(filename).suffix.lower()
    if re.fullmatch(r"\.[a-z0-9]{1,8}", sufixo):
        return sufixo
    return ".bin"


@lru_cache(maxsize=1)
def encontrar_ffmpeg() -> Optional[str]:
    """ffmpeg do sistema, de FFMPEG_BINARY ou o binário embutido do imageio-ffmpeg."""
    env = os.getenv("FFMPEG_BINARY", "").strip()
    if env:
        caminho = Path(env).expanduser()
        if caminho.is_file():
            return str(caminho)
        log.warning("FFMPEG_BINARY aponta para um arquivo inexistente: %s", env)

    sistema = shutil.which("ffmpeg")
    if sistema:
        return sistema

    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception as exc:  # pragma: no cover - depende do ambiente
        log.warning("ffmpeg não encontrado (%s); o Whisper vai decodificar direto.", exc)
        return None


def _cmd_ytdlp() -> list[str]:
    override = os.getenv("YTDLP_BINARY", "").strip()
    if override:
        return [override]
    # Usa o yt-dlp instalado no mesmo ambiente virtual do app (mais atual que o do sistema).
    return [sys.executable, "-m", "yt_dlp"]


def _versao_ytdlp() -> Optional[str]:
    try:
        return importlib.metadata.version("yt-dlp")
    except importlib.metadata.PackageNotFoundError:
        return None


def _validar_url(url: str) -> str:
    url = url.strip()
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise HTTPException(
            status_code=400,
            detail="Link inválido. Cole a URL completa de um post ou reel do Instagram.",
        )
    if not ALLOW_ANY_URL:
        host = parsed.hostname.lower().rstrip(".")
        if not (
            host == "instagram.com"
            or host.endswith(".instagram.com")
            or host == "instagr.am"
            or host.endswith(".instagr.am")
        ):
            raise HTTPException(
                status_code=400,
                detail="Por enquanto só links do Instagram são aceitos (instagram.com/reel/…). "
                "Para outros sites, use o envio de arquivo.",
            )
    return url


def _normalizar_idioma(valor: Optional[str]) -> Optional[str]:
    idioma = (valor or DEFAULT_LANGUAGE).strip().lower()
    if idioma in {"", "auto", "detect"}:
        return None
    if not re.fullmatch(r"[a-z]{2,3}", idioma):
        raise HTTPException(
            status_code=400,
            detail="Idioma inválido. Use um código como 'pt', 'en', 'es' ou 'auto'.",
        )
    return idioma


# --------------------------------------------------------------------------
# Pipeline: download -> normalização -> transcrição
# --------------------------------------------------------------------------

def baixar_audio_yt_dlp(url: str, tmp_dir: Path) -> Path:
    """Baixa o melhor áudio/vídeo disponível do post com o yt-dlp."""
    cmd = [
        *_cmd_ytdlp(),
        "--no-playlist",
        "--no-warnings",
        "--no-progress",
        "--restrict-filenames",
        "-f", "bestaudio/best",
        "-o", str(tmp_dir / "audio.%(ext)s"),
    ]

    cookies = os.getenv("YTDLP_COOKIES", "").strip()
    if cookies:
        caminho_cookies = Path(cookies).expanduser()
        if not caminho_cookies.is_file():
            raise HTTPException(
                status_code=500,
                detail="YTDLP_COOKIES aponta para um arquivo inexistente. "
                "Corrija a variável ou remova-a para tentar sem cookies.",
            )
        cmd += ["--cookies", str(caminho_cookies)]

    navegador = os.getenv("YTDLP_COOKIES_FROM_BROWSER", "").strip()
    if navegador:
        cmd += ["--cookies-from-browser", navegador]

    cmd.append(url)
    log.info("Baixando áudio com yt-dlp: %s", url)

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(
            status_code=504,
            detail="O download do link demorou demais (mais de 5 minutos) e foi cancelado. "
            "Tente novamente ou use o envio de arquivo.",
        ) from exc
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=500,
            detail="yt-dlp não encontrado no ambiente. Rode: pip install -r requirements.txt",
        ) from exc

    if proc.returncode != 0:
        detalhe = _limpar_detalhe(proc.stderr) or "erro desconhecido"
        log.warning("yt-dlp falhou: %s", detalhe)
        raise HTTPException(
            status_code=422,
            detail="Não foi possível baixar o vídeo pelo link. O post pode ser privado, "
            "ter sido removido ou o Instagram pediu login. Baixe o vídeo e use o envio "
            f"de arquivo como alternativa. (detalhe: {detalhe})",
        )

    arquivos = sorted(
        p for p in tmp_dir.glob("audio.*") if p.is_file() and p.stat().st_size > 0
    )
    if not arquivos:
        raise HTTPException(
            status_code=422,
            detail="O yt-dlp terminou sem gerar arquivo de áudio. "
            "Tente novamente ou use o envio de arquivo.",
        )
    return arquivos[0]


def normalizar_audio(src: Path, dst_wav: Path) -> Path:
    """Converte para WAV mono 16 kHz. Sem ffmpeg, devolve o original (o PyAV decodifica)."""
    ffmpeg = encontrar_ffmpeg()
    if not ffmpeg:
        log.warning("ffmpeg ausente; usando o arquivo original direto no Whisper")
        return src

    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel", "error",
        "-y",
        "-i", str(src),
        "-vn",
        "-ac", "1",
        "-ar", "16000",
        "-c:a", "pcm_s16le",
        str(dst_wav),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(
            status_code=504,
            detail="A conversão do áudio demorou demais e foi cancelada.",
        ) from exc

    if proc.returncode != 0:
        detalhe = _limpar_detalhe(proc.stderr) or "erro desconhecido"
        log.warning("ffmpeg falhou: %s", detalhe)
        raise HTTPException(
            status_code=422,
            detail="Não foi possível converter o áudio com o ffmpeg. "
            f"O arquivo pode estar corrompido ou em um formato não suportado. (detalhe: {detalhe})",
        )
    if not dst_wav.is_file() or dst_wav.stat().st_size == 0:
        raise HTTPException(
            status_code=422,
            detail="O arquivo enviado não contém uma faixa de áudio legível.",
        )
    return dst_wav


def carregar_modelo():
    """Carrega o faster-whisper uma única vez (lazy), com lock para concorrência."""
    global _model
    if _model is not None:
        return _model

    with _model_lock:
        if _model is not None:
            return _model

        log.info("Carregando modelo Whisper '%s' (%s / %s)...", MODEL_NAME, DEVICE, COMPUTE_TYPE)
        try:
            from faster_whisper import WhisperModel

            _model = WhisperModel(MODEL_NAME, device=DEVICE, compute_type=COMPUTE_TYPE)
        except Exception as exc:
            log.exception("Falha ao carregar o modelo Whisper")
            tamanho = TAMANHOS_MODELO_MB.get(MODEL_NAME.lower())
            tamanho_txt = f" (~{tamanho} MB)" if tamanho else ""
            raise HTTPException(
                status_code=503,
                detail=f"Não foi possível carregar o modelo Whisper '{MODEL_NAME}'{tamanho_txt}. "
                "Na primeira execução ele é baixado da internet; verifique a conexão e tente "
                f"novamente. (detalhe: {_limpar_detalhe(str(exc), 200)})",
            ) from exc

        log.info("Modelo Whisper carregado.")
        return _model


def transcrever_local(audio_path: Path, idioma: Optional[str]) -> str:
    """Roda o faster-whisper local e devolve o texto, uma linha por trecho."""
    modelo = carregar_modelo()

    with _transcribe_lock:
        try:
            segments, info = modelo.transcribe(
                str(audio_path),
                language=idioma,  # None = detecção automática
                beam_size=5,
                vad_filter=True,
                vad_parameters={"min_silence_duration_ms": 500},
            )
            linhas = []
            for seg in segments:
                texto = seg.text.strip()
                if texto:
                    linhas.append(texto)
        except HTTPException:
            raise
        except Exception as exc:
            log.exception("Falha ao transcrever")
            raise HTTPException(
                status_code=422,
                detail="Não foi possível transcrever o áudio. O arquivo pode estar "
                f"corrompido, silencioso ou em um formato não suportado. (detalhe: {_limpar_detalhe(str(exc), 200)})",
            ) from exc

    log.info(
        "Transcrição concluída: idioma=%s duração=%.1fs segmentos=%d",
        getattr(info, "language", idioma),
        getattr(info, "duration", 0.0) or 0.0,
        len(linhas),
    )
    return "\n".join(linhas)


def _processar(url: Optional[str], raw_path: Optional[Path], tmp_dir: Path, idioma: Optional[str]) -> str:
    """Executa o pipeline bloqueante (roda em thread separada)."""
    if raw_path is None:
        if not url:
            raise HTTPException(status_code=400, detail="Envie um link ou um arquivo.")
        raw_path = baixar_audio_yt_dlp(url, tmp_dir)

    wav_path = normalizar_audio(raw_path, tmp_dir / "norm.wav")
    texto = transcrever_local(wav_path, idioma)
    if not texto:
        raise HTTPException(
            status_code=422,
            detail="Nenhuma fala detectada no áudio. Verifique se o vídeo tem voz audível "
            "ou tente outro idioma.",
        )
    return texto


def _caminho_unico_saida() -> str:
    """Nome único (transcricao-AAAAMMDD-HHMMSS[-N].txt) para uma nova saída."""
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    base = f"transcricao-{datetime.now():%Y%m%d-%H%M%S}"
    nome = f"{base}.txt"
    contador = 2
    while (OUTPUT_DIR / nome).exists():
        nome = f"{base}-{contador}.txt"
        contador += 1
    return nome


def _gravar_arquivo_saida(nome: str, texto: str, atualizar_atual: bool = True) -> None:
    """Grava o conteúdo em saidas/<nome> (e opcionalmente em transcricao.txt)."""
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    conteudo = texto.rstrip() + "\n"
    (OUTPUT_DIR / nome).write_text(conteudo, encoding="utf-8")
    if atualizar_atual:
        (OUTPUT_DIR / ARQUIVO_ATUAL).write_text(conteudo, encoding="utf-8")


def _salvar_transcricao(texto: str) -> Optional[tuple[str, str]]:
    """Grava uma cópia com timestamp e atualiza saidas/transcricao.txt."""
    try:
        nome = _caminho_unico_saida()
        _gravar_arquivo_saida(nome, texto, True)
    except OSError:
        log.exception("Não foi possível salvar a transcrição em %s", OUTPUT_DIR)
        return None

    log.info("Transcrição salva em %s e %s", OUTPUT_DIR / nome, OUTPUT_DIR / ARQUIVO_ATUAL)
    return nome, ARQUIVO_ATUAL


# --------------------------------------------------------------------------
# Perfil inteiro: listar Reels (com pausas) -> processar um por vez -> um .txt
# --------------------------------------------------------------------------

class _TrabalhoCancelado(Exception):
    """Sinaliza que o usuário pediu para cancelar o job de perfil."""


def _normalizar_perfil(valor: str) -> str:
    """Aceita @fulano, fulano ou a URL do perfil e devolve o username."""
    texto = (valor or "").strip()
    if not texto:
        raise HTTPException(status_code=400, detail="Digite o @ de um perfil do Instagram.")

    if texto.startswith("@"):
        username = texto[1:].strip()
    elif "://" in texto or texto.lower().startswith(
        ("instagram.com/", "www.instagram.com/", "instagr.am/", "www.instagr.am/")
    ):
        url = texto if "://" in texto else "https://" + texto
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        if not (
            host == "instagram.com"
            or host.endswith(".instagram.com")
            or host == "instagr.am"
            or host.endswith(".instagr.am")
        ):
            raise HTTPException(
                status_code=400,
                detail="Use um perfil do Instagram: @fulano ou https://www.instagram.com/fulano/.",
            )
        partes = [p for p in parsed.path.split("/") if p]
        if not partes:
            raise HTTPException(status_code=400, detail="Informe o @ do perfil, por exemplo @fulano.")
        username = partes[0]
    else:
        username = texto.strip("/")

    username = username.strip().lower()
    if not IG_USERNAME_RE.fullmatch(username) or username in IG_RESERVADOS:
        raise HTTPException(
            status_code=400,
            detail="Perfil inválido. Digite só o @ do criador, por exemplo @fulano.",
        )
    return username


def _cabecalhos_instagram(referer: Optional[str] = None) -> dict[str, str]:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/139.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8",
        "x-ig-app-id": IG_APP_ID_WEB,
    }
    if referer:
        headers["Referer"] = referer
        headers["Origin"] = INSTAGRAM_WEB
    return headers


def _sessao_instagram() -> tuple[requests.Session, bool]:
    """Sessão HTTP com os mesmos cookies opcionais usados pelo yt-dlp."""
    session = requests.Session()
    session.headers.update(_cabecalhos_instagram())

    caminho_cookies = os.getenv("YTDLP_COOKIES", "").strip()
    if caminho_cookies:
        caminho = Path(caminho_cookies).expanduser()
        if not caminho.is_file():
            raise HTTPException(
                status_code=500,
                detail="YTDLP_COOKIES aponta para um arquivo inexistente. "
                "Corrija a variável ou remova-a para listar sem login.",
            )
        try:
            jar = MozillaCookieJar(str(caminho))
            jar.load(ignore_discard=True, ignore_expires=True)
            session.cookies.update(jar)
        except Exception as exc:
            log.warning("Não foi possível ler YTDLP_COOKIES para o perfil: %s", exc)
            raise HTTPException(
                status_code=400,
                detail="Não foi possível ler o arquivo de YTDLP_COOKIES. "
                "Exporte os cookies do Instagram de novo em formato Netscape (cookies.txt).",
            ) from exc

    navegador = os.getenv("YTDLP_COOKIES_FROM_BROWSER", "").strip()
    if navegador:
        try:
            from yt_dlp.cookies import SUPPORTED_BROWSERS, extract_cookies_from_browser

            match = re.fullmatch(
                r"(?x)(?P<name>[^+:]+)"
                r"(?:\s*\+\s*(?P<keyring>[^:]+))?"
                r"(?:\s*:\s*(?!:)(?P<profile>.+?))?"
                r"(?:\s*::\s*(?P<container>.+))?",
                navegador,
            )
            if not match:
                raise ValueError("formato inválido")
            browser = match.group("name").strip().lower()
            if browser not in SUPPORTED_BROWSERS:
                raise ValueError(f"navegador não suportado: {browser}")
            keyring = match.group("keyring")
            jar = extract_cookies_from_browser(
                browser,
                match.group("profile"),
                keyring=keyring.strip().upper() if keyring else None,
                container=match.group("container"),
            )
            session.cookies.update(jar)
        except Exception as exc:
            log.warning("Não foi possível carregar cookies de %r para o perfil: %s", navegador, exc)

    logado = any(c.name == "sessionid" and c.value for c in session.cookies)
    return session, logado


def _obter_csrf(session: requests.Session) -> Optional[str]:
    for cookie in session.cookies:
        if cookie.name == "csrftoken" and cookie.value:
            return cookie.value
    try:
        session.get(INSTAGRAM_WEB + "/", timeout=30)
    except requests.RequestException:
        return None
    for cookie in session.cookies:
        if cookie.name == "csrftoken" and cookie.value:
            return cookie.value
    return None


def _iter_json_scripts(html: str):
    for bruto in re.findall(r"<script[^>]*>(.*?)</script>", html, flags=re.S | re.I):
        bruto = bruto.strip()
        if not bruto or bruto[0] not in "[{":
            continue
        try:
            yield json.loads(bruto)
        except (ValueError, TypeError):
            continue


def _valores_por_chave(obj: Any, chave: str):
    if isinstance(obj, dict):
        if chave in obj:
            yield obj[chave]
        for valor in obj.values():
            yield from _valores_por_chave(valor, chave)
    elif isinstance(obj, list):
        for valor in obj:
            yield from _valores_por_chave(valor, chave)


def _midias_da_conexao(conexao: Any) -> tuple[list[dict[str, Any]], Optional[str], bool]:
    if not isinstance(conexao, dict):
        return [], None, False
    itens: list[dict[str, Any]] = []
    vistos: set[str] = set()
    for edge in conexao.get("edges") or []:
        node = (edge or {}).get("node") if isinstance(edge, dict) else None
        if not isinstance(node, dict):
            continue
        media = node.get("media") if isinstance(node.get("media"), dict) else {}
        code = media.get("code") or node.get("code") or node.get("shortcode")
        if not isinstance(code, str) or not code or code in vistos:
            continue
        vistos.add(code)
        play_count: Optional[int] = None
        for fonte in (media, node):
            if not isinstance(fonte, dict):
                continue
            for chave in ("play_count", "video_view_count", "view_count"):
                valor = fonte.get(chave)
                if isinstance(valor, (int, float)) and not isinstance(valor, bool):
                    play_count = int(valor)
                    break
            if play_count is not None:
                break
        itens.append({"code": code, "play_count": play_count})
    page_info = conexao.get("page_info") or {}
    cursor = page_info.get("end_cursor")
    return itens, (str(cursor) if cursor else None), bool(page_info.get("has_next_page"))


def _codes_da_conexao(conexao: Any) -> tuple[list[str], Optional[str], bool]:
    itens, cursor, has_next = _midias_da_conexao(conexao)
    return [item["code"] for item in itens], cursor, has_next


def _extrair_perfil_do_html(html: str) -> dict[str, Any]:
    info: dict[str, Any] = {}
    conexao = None
    for script in _iter_json_scripts(html):
        for user in _valores_por_chave(script, "xig_user_by_username"):
            if not isinstance(user, dict):
                continue
            for chave in (
                "pk", "username", "full_name", "is_private",
                "all_media_count", "follower_count", "has_any_clips",
            ):
                if user.get(chave) not in (None, ""):
                    info[chave] = user[chave]
            if isinstance(user.get("polaris_clips_connection"), dict):
                conexao = user["polaris_clips_connection"]
        if conexao is None:
            for candidata in _valores_por_chave(script, "xdt_api__v1__clips__user__connection_v2"):
                if isinstance(candidata, dict) and candidata.get("edges") is not None:
                    conexao = candidata
                    break
    midias, cursor, has_next = _midias_da_conexao(conexao)
    info["codes"] = [item["code"] for item in midias]
    info["plays"] = {
        item["code"]: item["play_count"]
        for item in midias
        if item.get("play_count") is not None
    }
    info["cursor"] = cursor
    info["has_next"] = has_next
    return info


def _pagina_reels_instagram(session: requests.Session, username: str) -> dict[str, Any]:
    url = f"{INSTAGRAM_WEB}/{username}/reels/"
    headers = {
        **_cabecalhos_instagram(f"{INSTAGRAM_WEB}/{username}/"),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Upgrade-Insecure-Requests": "1",
    }
    try:
        resp = session.get(url, headers=headers, timeout=30, allow_redirects=True)
    except requests.Timeout as exc:
        raise HTTPException(
            status_code=504,
            detail="O Instagram demorou para responder ao abrir o perfil. Tente de novo em instantes.",
        ) from exc
    except requests.RequestException as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Não foi possível falar com o Instagram para abrir o perfil ({_limpar_detalhe(str(exc), 160)}).",
        ) from exc

    url_final = str(getattr(resp, "url", "") or "")
    if resp.status_code == 404:
        raise HTTPException(
            status_code=404,
            detail=f"Perfil @{username} não encontrado no Instagram. Confira o @ digitado.",
        )
    if resp.status_code == 429:
        raise HTTPException(
            status_code=429,
            detail="O Instagram pediu para desacelerar (muitas requisições). "
            "Aguarde alguns minutos e tente de novo; para lotes grandes, use pausas maiores ou cookies.",
        )

    data = _extrair_perfil_do_html(resp.text)
    if resp.status_code >= 400 or not data.get("pk"):
        if "login" in url_final.lower() or resp.status_code in {401, 403}:
            raise HTTPException(
                status_code=422,
                detail="O Instagram pediu login para acessar esse perfil. Configure os cookies "
                "(YTDLP_COOKIES=/caminho/cookies.txt) ou use o link único/arquivo.",
            )
        raise HTTPException(
            status_code=422,
            detail=f"Não foi possível ler os Reels de @{username}. O perfil pode ser privado, "
            f"não existir ou o Instagram mudou a página (HTTP {resp.status_code}).",
        )

    data["pk"] = str(data["pk"])
    data["username"] = str(data.get("username") or username)
    return data


def _consultar_pagina_reels_graphql(
    session: requests.Session, username: str, pk: str, cursor: str
) -> dict[str, Any]:
    csrf = _obter_csrf(session)
    if not csrf:
        raise RuntimeError("não foi possível obter o token CSRF do Instagram")
    variables = {
        "data": {"page_size": 12, "include_feed_video": True, "target_user_id": str(pk)},
        "after": cursor,
        "before": None,
        "first": 12,
        "last": None,
    }
    url = f"{INSTAGRAM_WEB}/graphql/query"
    headers = {
        **_cabecalhos_instagram(f"{INSTAGRAM_WEB}/{username}/reels/"),
        "Accept": "*/*",
        "X-Requested-With": "XMLHttpRequest",
        "x-csrftoken": csrf,
    }
    try:
        resp = session.post(
            url,
            data={
                "doc_id": IG_REELS_DOC_ID,
                "variables": json.dumps(variables, separators=(",", ":")),
                "server_timestamps": "true",
            },
            headers=headers,
            timeout=30,
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        raise RuntimeError(f"falha de rede ao paginar ({_limpar_detalhe(str(exc), 140)})") from exc

    if resp.status_code in {301, 302, 303, 307, 308, 401, 403, 429}:
        detalhe = ""
        try:
            corpo = resp.json()
            detalhe = str(corpo.get("message") or corpo.get("feedback_message") or "")
        except ValueError:
            pass
        raise RuntimeError(f"HTTP {resp.status_code}{': ' + detalhe if detalhe else ''}")
    if resp.status_code != 200:
        raise RuntimeError(f"HTTP {resp.status_code}")
    try:
        payload = resp.json()
    except ValueError as exc:
        raise RuntimeError("resposta não era JSON") from exc
    if isinstance(payload, dict) and payload.get("status") not in (None, "ok"):
        raise RuntimeError(str(payload.get("message") or payload.get("status")))

    conexao = None
    if isinstance(payload, dict):
        data = payload.get("data") or {}
        if isinstance(data, dict):
            conexao = data.get("xdt_api__v1__clips__user__connection_v2")
    if not isinstance(conexao, dict):
        conexao = next(
            (c for c in _valores_por_chave(payload, "xdt_api__v1__clips__user__connection_v2") if isinstance(c, dict)),
            None,
        )
    midias, novo_cursor, has_next = _midias_da_conexao(conexao)
    return {
        "codes": [item["code"] for item in midias],
        "plays": {
            item["code"]: item["play_count"]
            for item in midias
            if item.get("play_count") is not None
        },
        "cursor": novo_cursor,
        "has_next": has_next,
    }


def _dormir_job(job: Optional[dict[str, Any]], segundos: float) -> bool:
    """Dorme em fatias curtas; devolve True se o cancelamento foi pedido."""
    if segundos <= 0:
        return bool(job and job.get("cancelar_solicitado"))
    fim = time.monotonic() + segundos
    while True:
        if job is not None and job.get("cancelar_solicitado"):
            return True
        restante = fim - time.monotonic()
        if restante <= 0:
            return False
        time.sleep(min(0.5, restante))


def _atraso_aleatorio(base: float) -> float:
    if base <= 0:
        return 0.0
    return random.uniform(base * 0.8, base * 1.4)


def _code_do_link_reel(link: str) -> str:
    return link.rstrip("/").rsplit("/", 1)[-1]


def _formatar_visualizacoes(valor: int) -> str:
    return f"{int(valor):,}".replace(",", ".")


def listar_reels_do_perfil(
    username: str,
    max_reels: Optional[int] = None,
    job: Optional[dict[str, Any]] = None,
    ordenacao: str = "recentes",
) -> dict[str, Any]:
    """Lê a página de Reels e pagina (com cookies) respeitando pausas."""
    if max_reels is None:
        max_reels = PROFILE_MAX_REELS
    if ordenacao not in {"recentes", "vistos"}:
        ordenacao = "recentes"
    buscar_tudo = ordenacao == "vistos"

    session, logado = _sessao_instagram()
    info = _pagina_reels_instagram(session, username)

    if bool(info.get("is_private")) and not info.get("codes"):
        raise HTTPException(
            status_code=422,
            detail=f"O perfil @{username} é privado. Use cookies de uma conta que siga o perfil "
            "ou envie os vídeos manualmente.",
        )

    codes_primeira = list(info.get("codes") or [])
    links = [f"{INSTAGRAM_WEB}/reel/{code}/" for code in codes_primeira]
    vistos = set(codes_primeira)
    plays: dict[str, int] = {
        str(code): int(views)
        for code, views in (info.get("plays") or {}).items()
        if isinstance(views, (int, float)) and not isinstance(views, bool)
    }
    cursor = info.get("cursor")
    has_next = bool(info.get("has_next"))
    aviso: Optional[str] = None
    paginas = 1

    if (buscar_tudo or not max_reels or len(links) < max_reels) and has_next and cursor:
        if not logado:
            extra = " O ranking por mais vistos considera apenas esses Reels." if buscar_tudo else ""
            aviso = (
                f"Sem login, o Instagram mostra só os {len(links)} Reels mais recentes do perfil.{extra} "
                "Para varrer todos, exporte os cookies do Instagram em cookies.txt e rode com "
                "YTDLP_COOKIES=/caminho/cookies.txt (ou YTDLP_COOKIES_FROM_BROWSER=firefox)."
            )
        else:
            while (
                has_next
                and cursor
                and paginas < PROFILE_MAX_PAGES
                and (buscar_tudo or not max_reels or len(links) < max_reels)
            ):
                if job is not None and job.get("cancelar_solicitado"):
                    raise _TrabalhoCancelado()
                if job is not None:
                    _atualizar_job(
                        str(job.get("id") or ""),
                        etapa=(
                            f"Buscando Reels do perfil… página {paginas + 1} "
                            f"({len(links)} encontrados até agora)"
                        ),
                    )
                if _dormir_job(job, _atraso_aleatorio(PROFILE_PAGE_DELAY)):
                    raise _TrabalhoCancelado()
                try:
                    pagina = _consultar_pagina_reels_graphql(session, username, info["pk"], cursor)
                except RuntimeError as exc:
                    aviso = (
                        f"O Instagram interrompeu a listagem depois de {len(links)} Reels ({exc}). "
                        "Tente de novo mais tarde; se persistir, exporte os cookies novamente."
                    )
                    break
                plays_pagina = pagina.get("plays") or {}
                if isinstance(plays_pagina, dict):
                    for code, views in plays_pagina.items():
                        if isinstance(views, (int, float)) and not isinstance(views, bool):
                            plays[str(code)] = int(views)
                for code in pagina["codes"]:
                    if code in vistos:
                        continue
                    vistos.add(code)
                    links.append(f"{INSTAGRAM_WEB}/reel/{code}/")
                    if not buscar_tudo and max_reels and len(links) >= max_reels:
                        break
                paginas += 1
                cursor_novo = pagina.get("cursor")
                has_next = bool(pagina.get("has_next")) and bool(cursor_novo) and cursor_novo != cursor
                cursor = cursor_novo or cursor
            if has_next and not aviso and paginas >= PROFILE_MAX_PAGES:
                aviso = (
                    f"Listagem parada no limite de segurança de {PROFILE_MAX_PAGES} páginas "
                    f"({len(links)} Reels). Aumente PROFILE_MAX_PAGES se precisar de mais."
                )

    if ordenacao == "vistos":
        links.sort(
            key=lambda link: (
                _code_do_link_reel(link) in plays,
                plays.get(_code_do_link_reel(link), 0),
            ),
            reverse=True,
        )

    if max_reels:
        links = links[:max_reels]

    if not links:
        if info.get("is_private"):
            raise HTTPException(
                status_code=422,
                detail=f"O perfil @{username} é privado. Use cookies de uma conta que siga o perfil "
                "ou envie os vídeos manualmente.",
            )
        raise HTTPException(
            status_code=422,
            detail=f"Nenhum Reel público encontrado em @{username}. O perfil pode ser privado, "
            "não ter Reels ou o Instagram não exibiu os vídeos sem login.",
        )

    return {
        "username": info["username"],
        "pk": info["pk"],
        "full_name": info.get("full_name") or "",
        "links": links,
        "views": {link: plays.get(_code_do_link_reel(link)) for link in links},
        "ordenacao": ordenacao,
        "aviso": aviso,
        "has_more": has_next,
    }


def _cabecalho_saida_perfil(
    username: str, total: int, idioma: Optional[str], ordenacao: str = "recentes"
) -> str:
    linhas = [
        f"Transcrições do perfil @{username}",
        f"Gerado em {datetime.now():%d/%m/%Y %H:%M}",
        f"Reels encontrados: {total}",
        f"Idioma: {idioma or 'detecção automática'}",
    ]
    if ordenacao == "vistos":
        linhas.append("Ordenação: mais vistos (top por visualizações)")
    return "\n".join(linhas)


def _secao_video(
    indice: int,
    total: int,
    link: str,
    texto: Optional[str],
    erro: Optional[str] = None,
    visualizacoes: Optional[int] = None,
) -> str:
    linhas = [
        "=" * 60,
        f"VÍDEO {indice} DE {total}",
        f"Link: {link}",
    ]
    if visualizacoes is not None:
        linhas.append(f"Visualizações: {_formatar_visualizacoes(visualizacoes)}")
    linhas.append("=" * 60)
    cabecalho = "\n".join(linhas)
    corpo = texto.strip() if texto else f"[Falha ao transcrever este vídeo: {erro or 'erro desconhecido'}]"
    return f"{cabecalho}\n\n{corpo}"


def _montar_saida_perfil(cabecalho: str, secoes: list[str], rodape: Optional[str] = None) -> str:
    partes = [cabecalho.rstrip(), *secoes]
    if rodape:
        partes.append(rodape.rstrip())
    return "\n\n".join(partes).strip() + "\n"


def _rodape_perfil(
    sucessos: int,
    falhas: int,
    nao_processados: int,
    observacao: Optional[str] = None,
) -> str:
    linhas = [
        "=" * 60,
        f"Fim: {sucessos} transcritos, {falhas} falhas, {nao_processados} não processados.",
    ]
    if observacao:
        linhas.append(f"Observação: {observacao}")
    linhas.append("=" * 60)
    return "\n".join(linhas)


_RE_LIMITE_INSTAGRAM = re.compile(
    r"(?i)(\b429\b|too many requests|please wait a few minutes|rate[- ]?limit|"
    r"limite de requisi|tente novamente mais tarde)"
)


def _atualizar_job(job_id: str, **campos: Any) -> None:
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is not None:
            job.update(campos)


def _estado_publico_job(job: dict[str, Any]) -> dict[str, Any]:
    with _jobs_lock:
        status = job.get("status") or "erro"
        total = int(job.get("total") or 0)
        processados = int(job.get("processados") or 0)
        nao_processados = int(job.get("nao_processados") or 0)
        if status == "concluido" and (total == 0 or processados >= total):
            percentual = 100
        elif total > 0:
            percentual = min(100, round(100 * processados / total))
        else:
            percentual = 0
        inicio = job.get("_inicio_mono", time.monotonic())
        fim = job.get("_fim_mono") or time.monotonic()
        return {
            "id": job.get("id"),
            "status": status,
            "perfil": job.get("perfil"),
            "idioma": job.get("idioma"),
            "ordenacao": job.get("ordenacao") or "recentes",
            "total": total,
            "processados": processados,
            "sucessos": int(job.get("sucessos") or 0),
            "falhas": int(job.get("falhas") or 0),
            "nao_processados": nao_processados,
            "indice_atual": int(job.get("indice_atual") or 0),
            "percentual": percentual,
            "etapa": job.get("etapa") or "",
            "link_atual": job.get("link_atual"),
            "aviso": job.get("aviso"),
            "erro": job.get("erro"),
            "arquivo": job.get("arquivo"),
            "arquivo_atual": job.get("arquivo_atual") or ARQUIVO_ATUAL,
            "iniciado_em": job.get("iniciado_em"),
            "finalizado_em": job.get("finalizado_em"),
            "duracao_s": max(0, int(fim - inicio)),
            "cancelando": bool(job.get("cancelar_solicitado")),
        }


def _executar_job_perfil(
    job_id: str,
    username: str,
    idioma: Optional[str],
    limite: int,
    ordenacao: str = "recentes",
) -> None:
    with _jobs_lock:
        job = _jobs.get(job_id)
    if job is None:
        return

    status_final = "erro"
    erro_final: Optional[str] = None
    aviso_final: Optional[str] = None
    arquivo: Optional[str] = None
    cabecalho = ""
    secoes: list[str] = []
    total = 0
    processados = 0
    sucessos = 0
    falhas = 0
    consecutivas = 0
    nao_processados = 0
    motivo_parada: Optional[str] = None

    try:
        try:
            listagem = listar_reels_do_perfil(username, limite, job, ordenacao)
        except _TrabalhoCancelado:
            status_final = "cancelado"
            return
        except HTTPException as exc:
            erro_final = _limpar_detalhe(str(exc.detail), 400)
            status_final = "erro"
            return
        except Exception as exc:
            log.exception("Falha ao listar Reels de @%s", username)
            erro_final = f"Não foi possível listar os Reels de @{username}: {_limpar_detalhe(str(exc), 240)}"
            status_final = "erro"
            return

        links = list(listagem["links"])
        total = len(links)
        vistas_por_link = listagem.get("views") or {}
        aviso_final = listagem.get("aviso")
        cabecalho = _cabecalho_saida_perfil(
            listagem.get("username") or username, total, idioma, ordenacao
        )
        log.info(
            "Perfil @%s: %d Reels para transcrever (%s)",
            username,
            total,
            "mais vistos" if ordenacao == "vistos" else "mais recentes",
        )
        _atualizar_job(
            job_id,
            status="transcrevendo",
            total=total,
            aviso=aviso_final,
            etapa="Preparando o primeiro vídeo…",
        )

        def gravar_parcial() -> None:
            if arquivo is not None and sucessos > 0:
                texto_saida = _montar_saida_perfil(cabecalho, secoes)
                _gravar_arquivo_saida(arquivo, texto_saida, True)
            _atualizar_job(
                job_id,
                sucessos=sucessos,
                falhas=falhas,
                processados=processados,
                arquivo=arquivo,
                arquivo_atual=ARQUIVO_ATUAL,
            )

        for indice, link in enumerate(links, start=1):
            with _jobs_lock:
                if job.get("cancelar_solicitado"):
                    motivo_parada = "cancelado"
                    nao_processados = total - processados
                    break

            _atualizar_job(
                job_id,
                status="transcrevendo",
                indice_atual=indice,
                link_atual=link,
                etapa=f"Baixando o áudio do vídeo {indice} de {total}…",
            )
            texto: Optional[str] = None
            detalhe_erro: Optional[str] = None
            try:
                with tempfile.TemporaryDirectory(prefix="insta-transcritor-perfil-") as tmp:
                    tmp_dir = Path(tmp)
                    bruto = baixar_audio_yt_dlp(link, tmp_dir)
                    _atualizar_job(job_id, etapa=f"Transcrevendo o vídeo {indice} de {total}…")
                    wav = normalizar_audio(bruto, tmp_dir / "norm.wav")
                    texto = transcrever_local(wav, idioma)
                if not (texto or "").strip():
                    raise HTTPException(status_code=422, detail="Nenhuma fala detectada no áudio.")
            except HTTPException as exc:
                detalhe_erro = _limpar_detalhe(str(exc.detail), 300)
            except Exception as exc:
                log.exception("Erro inesperado no Reel %s do perfil @%s", link, username)
                detalhe_erro = _limpar_detalhe(str(exc), 300)

            if detalhe_erro is not None:
                falhas += 1
                consecutivas += 1
                secoes.append(
                    _secao_video(
                        indice, total, link, None, detalhe_erro,
                        visualizacoes=vistas_por_link.get(link),
                    )
                )
                processados += 1
                if _RE_LIMITE_INSTAGRAM.search(detalhe_erro):
                    aviso_final = (
                        f"Instagram limitou as requisições no vídeo {indice} ({detalhe_erro}). "
                        "A execução foi interrompida para evitar bloqueio; aguarde alguns minutos "
                        "ou configure cookies antes de tentar de novo."
                    )
                    motivo_parada = "limite"
                elif consecutivas >= 3:
                    aviso_final = (
                        "Três vídeos seguidos falharam (o Instagram pode estar limitando ou pedindo login). "
                        f"A execução foi interrompida para evitar bloqueio; último erro: {detalhe_erro}"
                    )
                    motivo_parada = "falhas"
                log.warning("Falha no vídeo %d/%d (%s): %s", indice, total, link, detalhe_erro)
            else:
                sucessos += 1
                consecutivas = 0
                if arquivo is None:
                    arquivo = _caminho_unico_saida()
                secoes.append(
                    _secao_video(
                        indice, total, link, texto,
                        visualizacoes=vistas_por_link.get(link),
                    )
                )
                processados += 1
                log.info("Vídeo %d/%d transcrito (%s)", indice, total, link)

            try:
                gravar_parcial()
            except OSError as exc:
                log.exception("Não foi possível gravar a saída do perfil")
                erro_final = f"Não foi possível gravar o arquivo .txt: {_limpar_detalhe(str(exc), 200)}"
                motivo_parada = "erro"
                break

            if motivo_parada:
                nao_processados = total - processados
                break

            with _jobs_lock:
                cancelou = bool(job.get("cancelar_solicitado"))
            if cancelou:
                motivo_parada = "cancelado"
                nao_processados = total - processados
                break

            if indice < total:
                pausa = _atraso_aleatorio(PROFILE_REEL_DELAY)
                if pausa > 0:
                    _atualizar_job(
                        job_id,
                        etapa=(
                            f"Aguardando {pausa:.0f}s antes do próximo vídeo "
                            "(pausa para não sobrecarregar o Instagram)…"
                        ),
                        link_atual=None,
                    )
                    if _dormir_job(job, pausa):
                        motivo_parada = "cancelado"
                        nao_processados = total - processados
                        break

        if motivo_parada == "erro":
            status_final = "erro" if sucessos == 0 else "concluido"
        elif motivo_parada == "cancelado":
            status_final = "cancelado"
            nao_processados = max(nao_processados, total - processados)
        else:
            status_final = "concluido"
            nao_processados = max(0, total - processados)

        if sucessos > 0:
            if status_final == "erro":
                status_final = "concluido"
            observacao = aviso_final
            if status_final == "cancelado":
                observacao = "Cancelado pelo usuário." + (f" {observacao}" if observacao else "")
            rodape = _rodape_perfil(sucessos, falhas, nao_processados, observacao)
            _gravar_arquivo_saida(
                arquivo, _montar_saida_perfil(cabecalho, secoes, rodape), True
            )
            log.info(
                "Perfil @%s finalizado: %s, %d transcritos, %d falhas, %d não processados",
                username,
                status_final,
                sucessos,
                falhas,
                nao_processados,
            )
        else:
            if arquivo:
                try:
                    (OUTPUT_DIR / arquivo).unlink(missing_ok=True)
                except OSError:
                    pass
                arquivo = None
            if status_final == "concluido":
                status_final = "erro"
            if status_final == "erro":
                erro_final = erro_final or aviso_final or (
                    f"Nenhum dos {total} Reels pôde ser transcrito. "
                    "O Instagram pode ter bloqueado os downloads ou os vídeos não têm fala."
                )
            log.info(
                "Perfil @%s finalizado sem transcrições: %s, %d falhas",
                username,
                status_final,
                falhas,
            )
    except Exception as exc:  # pragma: no cover - salvaguarda
        log.exception("Erro inesperado no job de perfil @%s", username)
        erro_final = f"Erro inesperado ao processar o perfil: {_limpar_detalhe(str(exc), 240)}"
        status_final = "erro" if sucessos == 0 else "concluido"
        if sucessos > 0 and arquivo and secoes:
            try:
                rodape = _rodape_perfil(sucessos, falhas, max(0, total - processados), erro_final)
                _gravar_arquivo_saida(arquivo, _montar_saida_perfil(cabecalho, secoes, rodape), True)
            except OSError:
                log.exception("Não foi possível gravar a saída parcial do perfil")
    finally:
        with _jobs_lock:
            job_atual = _jobs.get(job_id)
            if job_atual is not None:
                if status_final == "erro" and arquivo and sucessos == 0:
                    arquivo = None
                if status_final == "erro":
                    etapa_final = erro_final or "Erro."
                elif status_final == "cancelado":
                    etapa_final = "Cancelado."
                else:
                    etapa_final = "Concluído."
                job_atual.update(
                    {
                        "status": status_final,
                        "total": int(job_atual.get("total") or total or 0),
                        "processados": processados,
                        "sucessos": sucessos,
                        "falhas": falhas,
                        "nao_processados": nao_processados,
                        "etapa": etapa_final,
                        "aviso": aviso_final,
                        "erro": erro_final,
                        "arquivo": arquivo if sucessos > 0 else None,
                        "arquivo_atual": ARQUIVO_ATUAL,
                        "link_atual": None,
                        "finalizado_em": datetime.now().isoformat(timespec="seconds"),
                        "_fim_mono": time.monotonic(),
                        "cancelar_solicitado": False,
                    }
                )


# --------------------------------------------------------------------------
# Rotas
# --------------------------------------------------------------------------

@app.get("/")
def home():
    return FileResponse(
        INDEX_HTML,
        media_type="text/html; charset=utf-8",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/api/arquivo/{nome}")
def arquivo(nome: str, download: bool = False):
    """Serve uma transcrição já salva. Sem ?download=1 abre inline no navegador."""
    if not _ARQUIVO_RE.fullmatch(nome):
        raise HTTPException(status_code=404, detail="Arquivo não encontrado.")

    caminho = (OUTPUT_DIR / nome).resolve()
    try:
        caminho.relative_to(OUTPUT_DIR.resolve())
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Arquivo não encontrado.") from exc

    if not caminho.is_file():
        raise HTTPException(
            status_code=404,
            detail="Arquivo não encontrado. Gere uma transcrição primeiro.",
        )

    disposicao = "attachment" if download else "inline"
    return FileResponse(
        caminho,
        media_type="text/plain; charset=utf-8",
        headers={
            "Content-Disposition": f'{disposicao}; filename="{nome}"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/api/status")
def status():
    return {
        "ok": True,
        "modelo": MODEL_NAME,
        "tamanho_modelo_mb": TAMANHOS_MODELO_MB.get(MODEL_NAME.lower()),
        "dispositivo": DEVICE,
        "compute_type": COMPUTE_TYPE,
        "idioma_padrao": DEFAULT_LANGUAGE,
        "modelo_carregado": _model is not None,
        "ffmpeg": bool(encontrar_ffmpeg()),
        "yt_dlp": _versao_ytdlp(),
        "limite_mb": MAX_UPLOAD_BYTES // (1024 * 1024),
        "aceita_qualquer_url": ALLOW_ANY_URL,
    }


@app.post("/api/transcrever")
async def transcrever(
    url: Optional[str] = Form(default=None),
    file: Optional[UploadFile] = File(default=None),
    language: Optional[str] = Form(default=None),
):
    url = (url or "").strip()
    tem_arquivo = bool(file and file.filename)
    if not url and not tem_arquivo:
        raise HTTPException(
            status_code=400,
            detail="Envie um link do Instagram ou um arquivo de vídeo/áudio.",
        )

    idioma = _normalizar_idioma(language)

    with tempfile.TemporaryDirectory(prefix="insta-transcritor-") as tmp:
        tmp_dir = Path(tmp)
        raw_path: Optional[Path] = None

        try:
            if tem_arquivo:
                tamanho_informado = getattr(file, "size", None)
                if tamanho_informado and tamanho_informado > MAX_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=f"Arquivo maior que o limite de {MAX_UPLOAD_BYTES // (1024 * 1024)} MB.",
                    )

                raw_path = tmp_dir / f"upload{_sufixo_seguro(file.filename)}"
                total = 0
                with raw_path.open("wb") as saida:
                    while True:
                        bloco = await file.read(1024 * 1024)
                        if not bloco:
                            break
                        total += len(bloco)
                        if total > MAX_UPLOAD_BYTES:
                            raise HTTPException(
                                status_code=413,
                                detail=f"Arquivo maior que o limite de "
                                f"{MAX_UPLOAD_BYTES // (1024 * 1024)} MB.",
                            )
                        saida.write(bloco)
                if total == 0:
                    raise HTTPException(status_code=400, detail="O arquivo enviado está vazio.")
                log.info("Upload recebido: %s (%.1f MB)", file.filename, total / (1024 * 1024))
            else:
                url = _validar_url(url)

            # Pipeline bloqueante (download/ffmpeg/Whisper) fora do event loop.
            texto = await asyncio.to_thread(_processar, url if not tem_arquivo else None, raw_path, tmp_dir, idioma)
        except HTTPException:
            raise
        except Exception as exc:  # pragma: no cover - salvaguarda
            log.exception("Erro inesperado")
            raise HTTPException(
                status_code=500,
                detail=f"Erro inesperado ao processar o áudio: {_limpar_detalhe(str(exc), 200)}",
            ) from exc
        finally:
            if file is not None:
                await file.close()

    conteudo = (texto + "\n").encode("utf-8")
    salvo = _salvar_transcricao(texto)
    headers = {
        "Content-Disposition": 'attachment; filename="transcricao.txt"',
        "Cache-Control": "no-store",
        "X-Transcricao-Caracteres": str(len(texto)),
    }
    if salvo:
        headers["X-Arquivo-Salvo"] = salvo[0]
        headers["X-Arquivo-Atual"] = salvo[1]
    return Response(content=conteudo, media_type="text/plain; charset=utf-8", headers=headers)


@app.post("/api/perfil", status_code=202)
async def iniciar_perfil(
    perfil: str = Form(...),
    language: Optional[str] = Form(default=None),
    max_reels: Optional[str] = Form(default=None),
    ordenacao: str = Form(default="recentes"),
):
    username = _normalizar_perfil(perfil)
    idioma = _normalizar_idioma(language)
    ordenacao = (ordenacao or "recentes").strip().lower()
    if ordenacao not in {"recentes", "vistos"}:
        raise HTTPException(
            status_code=400,
            detail="Ordenação inválida. Use 'recentes' ou 'vistos'.",
        )

    limite = PROFILE_MAX_REELS
    if max_reels is not None and max_reels.strip() != "":
        try:
            limite = int(max_reels.strip())
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail="O limite de Reels deve ser um número inteiro (ou deixe vazio para todos).",
            ) from exc
        if limite < 0:
            raise HTTPException(status_code=400, detail="O limite de Reels não pode ser negativo.")
        if limite > 5000:
            raise HTTPException(status_code=400, detail="O limite máximo é 5000 Reels por execução.")

    job_id = uuid.uuid4().hex[:12]
    with _jobs_lock:
        for existente in _jobs.values():
            if existente.get("status") in _JOB_STATUS_ATIVO:
                raise HTTPException(
                    status_code=409,
                    detail=f"Já existe uma transcrição de perfil em andamento (@{existente.get('perfil')}). "
                    "Aguarde terminar ou cancele antes de iniciar outra.",
                )
        if len(_jobs) >= 30:
            concluidos = [
                jid for jid, j in _jobs.items() if j.get("status") not in _JOB_STATUS_ATIVO
            ]
            for jid in concluidos[: max(0, len(_jobs) - 29)]:
                _jobs.pop(jid, None)

        _jobs[job_id] = {
            "id": job_id,
            "status": "listando",
            "perfil": username,
            "idioma": idioma or "auto",
            "ordenacao": ordenacao,
            "total": 0,
            "processados": 0,
            "sucessos": 0,
            "falhas": 0,
            "nao_processados": 0,
            "indice_atual": 0,
            "link_atual": None,
            "etapa": "Abrindo o perfil no Instagram…",
            "aviso": None,
            "erro": None,
            "arquivo": None,
            "arquivo_atual": ARQUIVO_ATUAL,
            "iniciado_em": datetime.now().isoformat(timespec="seconds"),
            "finalizado_em": None,
            "cancelar_solicitado": False,
            "_inicio_mono": time.monotonic(),
            "_fim_mono": None,
        }
        estado = _estado_publico_job(_jobs[job_id])

    thread = threading.Thread(
        target=_executar_job_perfil,
        args=(job_id, username, idioma, limite, ordenacao),
        name=f"perfil-{job_id}",
        daemon=True,
    )
    thread.start()
    return estado


@app.get("/api/perfil/{job_id}")
def status_perfil(job_id: str):
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is None:
            raise HTTPException(
                status_code=404,
                detail="Job de perfil não encontrado. Se o servidor foi reiniciado, inicie de novo.",
            )
        return _estado_publico_job(job)


@app.post("/api/perfil/{job_id}/cancelar")
def cancelar_perfil(job_id: str):
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Job de perfil não encontrado.")
        if job.get("status") in _JOB_STATUS_ATIVO:
            job["cancelar_solicitado"] = True
            job["etapa"] = "Cancelando após o passo atual…"
        return _estado_publico_job(job)
