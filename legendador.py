# -*- coding: utf-8 -*-
"""
Legendador - transcreve, traduz e coloca legenda em videos.
Gratuito, sem limite e sem marca d'agua. A transcricao roda no seu PC (Whisper);
a traducao usa o Google Tradutor (precisa de internet; o texto das falas e enviado ao Google).
"""
import os
import re
import sys
import json
import math
import queue
import atexit
import shutil
import threading
import tempfile
import subprocess
import traceback
import urllib.parse
import urllib.request

import tkinter as tk
from tkinter import ttk, filedialog, messagebox

try:
    import winsound  # so existe no Windows (usado para ouvir trechos no editor)
except ImportError:
    winsound = None

# Sem janela de terminal (pythonw / .exe) o Python nao tem saida de texto;
# algumas bibliotecas (barras de progresso do download do modelo) quebrariam.
for _name in ("stdout", "stderr"):
    if getattr(sys, _name) is None:
        setattr(sys, _name, open(os.devnull, "w", encoding="utf-8"))
os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

APP = "Legendador"

SRC_LANGS = [
    ("Detectar automaticamente", None),
    ("Português", "pt"), ("Inglês", "en"), ("Espanhol", "es"),
    ("Chinês", "zh"), ("Francês", "fr"), ("Alemão", "de"), ("Italiano", "it"),
    ("Japonês", "ja"), ("Coreano", "ko"), ("Russo", "ru"), ("Árabe", "ar"),
]
TGT_LANGS = [
    ("Português", "pt"), ("Inglês", "en"), ("Espanhol", "es"),
    ("Chinês (simplificado)", "zh-CN"), ("Francês", "fr"), ("Alemão", "de"),
    ("Italiano", "it"), ("Japonês", "ja"), ("Coreano", "ko"), ("Russo", "ru"),
    ("Árabe", "ar"), ("Não traduzir (manter o idioma falado)", None),
]
MODELS = [
    ("small - equilibrado (recomendado)", "small"),
    ("base - rápido, menos preciso", "base"),
    ("tiny - muito rápido, impreciso", "tiny"),
    ("medium - mais preciso, lento", "medium"),
    ("large-v3-turbo - o mais preciso, exige PC bom", "large-v3-turbo"),
]
OUTPUTS = [
    ("Vídeo com a legenda gravada na imagem (.mp4)", "burn"),
    ("Vídeo com a legenda como faixa liga/desliga (.mkv, rápido)", "soft"),
    ("Só o arquivo de legenda (.srt)", "srt"),
]
FONT_SIZES = [("Média", 18), ("Pequena", 14), ("Grande", 24)]

# Fonte usada ao gravar a legenda (Arial nao tem ideogramas CJK)
FONT_BY_LANG = {"zh": "Microsoft YaHei", "ja": "Yu Gothic", "ko": "Malgun Gothic"}
ISO3 = {"pt": "por", "en": "eng", "es": "spa", "zh": "chi", "fr": "fre", "de": "ger",
        "it": "ita", "ja": "jpn", "ko": "kor", "ru": "rus", "ar": "ara"}

MAX_CHARS_PER_LINE = 42
MAX_CHARS_PER_CUE = 84
VIDEO_TYPES = [("Vídeos e áudios", "*.mp4 *.mkv *.mov *.avi *.webm *.m4v *.wmv *.flv *.mp3 *.wav *.m4a *.ogg"),
               ("Todos os arquivos", "*.*")]
SRT_TYPES = [("Legenda SRT", "*.srt"), ("Todos os arquivos", "*.*")]
NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
NET_TIMEOUT = 15


class Cancelled(Exception):
    pass


# ----------------------------------------------------------------- processos e temporarios
# Tudo que e aberto fica registrado para ser encerrado/apagado ao cancelar ou fechar o programa.
_ACTIVE_PROCS = set()
_TEMP_DIRS = set()
_REG_LOCK = threading.Lock()


def _popen(cmd, **kw):
    p = subprocess.Popen(cmd, creationflags=NO_WINDOW, **kw)
    with _REG_LOCK:
        _ACTIVE_PROCS.add(p)
    return p


def _forget(p):
    with _REG_LOCK:
        _ACTIVE_PROCS.discard(p)


def _kill(p):
    try:
        p.kill()
        p.wait(timeout=10)
    except Exception:
        pass
    _forget(p)


def make_temp_dir(prefix):
    d = tempfile.mkdtemp(prefix=prefix)
    with _REG_LOCK:
        _TEMP_DIRS.add(d)
    return d


def remove_temp_dir(d):
    shutil.rmtree(d, ignore_errors=True)
    with _REG_LOCK:
        _TEMP_DIRS.discard(d)


def cleanup_all():
    with _REG_LOCK:
        procs, dirs = list(_ACTIVE_PROCS), list(_TEMP_DIRS)
    for p in procs:
        _kill(p)
    for d in dirs:
        remove_temp_dir(d)


atexit.register(cleanup_all)


# ----------------------------------------------------------------- arquivos
def unique_path(path, avoid=()):
    """Nunca sobrescreve: se o nome ja existe (ou e um dos arquivos de entrada), usa 'nome (2).ext'."""
    avoid_n = {os.path.normcase(os.path.abspath(a)) for a in avoid}
    base, ext = os.path.splitext(path)
    cand, n = path, 2
    while os.path.exists(cand) or os.path.normcase(os.path.abspath(cand)) in avoid_n:
        cand = f"{base} ({n}){ext}"
        n += 1
    return cand


def check_writable(folder):
    try:
        with tempfile.NamedTemporaryFile(dir=folder, prefix=".legendador_teste_"):
            pass
    except OSError:
        raise RuntimeError(f"Não consigo salvar arquivos na pasta do vídeo ({folder}). "
                           "Copie o vídeo para outra pasta (por exemplo, Documentos) e tente de novo.")


# ----------------------------------------------------------------- legenda
# Uma fala ("cue") e um dict: {"start": s, "end": s, "text": legenda, "orig": transcricao ou None}

def fmt_ts(t):
    ms = max(0, int(round(t * 1000)))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def parse_ts(s):
    """Aceita 00:01:02,500 / 01:02,5 / 62.5 (sem negativos, nan ou infinito)."""
    parts = s.strip().replace(",", ".").split(":")
    if not 1 <= len(parts) <= 3:
        raise ValueError(s)
    v = 0.0
    for p in parts:
        f = float(p)
        if not math.isfinite(f) or f < 0:
            raise ValueError(s)
        v = v * 60 + f
    if not math.isfinite(v) or v > 360000:
        raise ValueError(s)
    return v


def detect_script(text):
    """Detecta chines/japones/coreano pelo tipo de caractere (para escolher a fonte)."""
    kana = sum(1 for c in text if "\u3040" <= c <= "\u30ff")
    hangul = sum(1 for c in text if "\uac00" <= c <= "\ud7af" or "\u1100" <= c <= "\u11ff")
    han = sum(1 for c in text if "\u4e00" <= c <= "\u9fff" or "\u3400" <= c <= "\u4dbf")
    if kana:
        return "ja"
    if hangul > han:
        return "ko"
    if han:
        return "zh"
    return None


def is_cjk(text):
    n = sum(1 for c in text if "\u3000" <= c <= "\u9fff" or "\uac00" <= c <= "\ud7af")
    return n > len(text) / 3


# Marcas que o FFmpeg/libass interpretariam: {\an8}, <font ...>, <i>, <b>, <u>, <s>
_TAGS = re.compile(r"\{[^{}]*\\[^{}]*\}|</?\s*(?:i|b|u|s|font)\b[^>]*>", re.IGNORECASE)


def clean_text(t):
    """Remove marcas de formatacao (repetindo ate nao sobrar nenhuma), espacos extras e
    linhas em branco (uma linha em branco dentro da fala quebraria o arquivo .srt)."""
    t = t or ""
    while True:
        n = _TAGS.sub("", t)
        if n == t:
            break
        t = n
    # "-->" dentro do texto seria lido como linha de tempo de uma fala nova
    t = t.replace("-->", "->")
    lines = (" ".join(l.split()) for l in t.replace("\r", "\n").split("\n"))
    return "\n".join(l for l in lines if l)


def wrap_two_lines(text, width=MAX_CHARS_PER_LINE):
    """Quebra em 2 linhas equilibradas quando passa da largura."""
    if is_cjk(text):  # ideogramas sao largos: metade da largura, corte por caractere
        if len(text) <= width // 2:
            return text
        mid = (len(text) + 1) // 2
        return text[:mid].strip() + "\n" + text[mid:].strip()
    if len(text) <= width:
        return text
    words = text.split()
    if len(words) < 2:
        return text
    best = None
    for i in range(1, len(words)):
        a, b = " ".join(words[:i]), " ".join(words[i:])
        score = max(len(a), len(b))
        if best is None or score < best[0]:
            best = (score, a, b)
    return best[1] + "\n" + best[2]


def split_text_half(text):
    """Divide um texto em duas partes de tamanho parecido (botao Dividir).
    Uma palavra so (em idiomas com espaco) nao e cortada: devolve (texto, '')."""
    text = " ".join(text.split())
    if is_cjk(text):
        if len(text) < 2:
            return text, ""
        mid = (len(text) + 1) // 2
        return text[:mid].strip(), text[mid:].strip()
    words = text.split()
    if len(words) < 2:
        return text, ""
    best = None
    for i in range(1, len(words)):
        a, b = " ".join(words[:i]), " ".join(words[i:])
        score = abs(len(a) - len(b))
        if best is None or score < best[0]:
            best = (score, a, b)
    return best[1], best[2]


def split_cue(start, end, text, max_chars=MAX_CHARS_PER_CUE):
    """Divide falas longas em varias legendas, repartindo o tempo pelo tamanho do texto."""
    text = " ".join(text.split())
    cjk = is_cjk(text)
    limit = max_chars * 3 // 7 if cjk else max_chars  # ~36 ideogramas
    if len(text) <= limit:
        return [(start, end, text)]
    n_parts = -(-len(text) // limit)
    target = min(limit, len(text) / n_parts + (2 if cjk else 10))
    if cjk:
        step = max(1, int(target))
        pieces = [p.strip() for p in (text[i:i + step] for i in range(0, len(text), step)) if p.strip()]
    else:
        pieces, cur = [], ""
        for w in text.split():
            cand = (cur + " " + w).strip()
            if cur and len(cand) > target:
                pieces.append(cur)
                cur = w
            else:
                cur = cand
        if cur:
            pieces.append(cur)
    total = sum(len(p) for p in pieces)
    out, t = [], start
    for i, p in enumerate(pieces):
        e = end if i == len(pieces) - 1 else t + (end - start) * len(p) / total
        out.append((t, e, p))
        t = e
    return out


def write_srt(cues, path, key="text"):
    """Grava as falas em UTF-8, em ordem de tempo, ja limpas. Texto com quebra de linha
    manual e mantido; o resto e quebrado/dividido automaticamente."""
    items = []
    for c in cues:
        txt = clean_text(c.get(key))
        s, e = float(c["start"]), float(c["end"])
        if not txt or not math.isfinite(s) or not math.isfinite(e):
            continue
        s = max(0.0, s)
        if e <= s:
            e = s + 1.0
        items.append((s, e, txt))
    items.sort(key=lambda x: x[0])
    n = 0
    with open(path, "w", encoding="utf-8") as f:
        for s, e, txt in items:
            parts = [(s, e, txt)] if "\n" in txt else split_cue(s, e, txt)
            for s2, e2, t2 in parts:
                n += 1
                body = t2 if "\n" in t2 else wrap_two_lines(t2)
                f.write(f"{n}\n{fmt_ts(s2)} --> {fmt_ts(e2)}\n{body}\n\n")
    return n


# Linha de tempo: ancorada e com tamanhos limitados (nao trava com linhas gigantes)
_TS_LINE = re.compile(r"\s*(\d{1,3}:\d{1,2}:\d{1,2}(?:[,.]\d{1,3})?)\s*-->\s*"
                      r"(\d{1,3}:\d{1,2}:\d{1,2}(?:[,.]\d{1,3})?)")


def _decode_text(raw):
    if raw[:3] == b"\xef\xbb\xbf":
        return raw[3:].decode("utf-8", "replace")
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", "replace")
    for enc in ("utf-8", "cp1252"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            pass
    return raw.decode("latin-1")


def parse_srt(path):
    """Le um .srt (UTF-8, UTF-16, Windows-1252...). Tolera numeracao ausente, tempos sem
    milissegundos e falta de linha em branco entre falas."""
    with open(path, "rb") as fh:
        content = _decode_text(fh.read())
    lines = content.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    blocks, cur = [], None
    for line in lines:
        m = _TS_LINE.match(line)
        if m:
            try:
                s, e = parse_ts(m.group(1)), parse_ts(m.group(2))
            except ValueError:
                continue
            if cur is not None:
                blocks.append(cur)
            cur = {"start": s, "end": e, "lines": []}
        elif cur is not None:
            cur["lines"].append(line)
    if cur is not None:
        blocks.append(cur)
    cues = []
    for b in blocks:
        ls = b["lines"]
        while ls and not ls[-1].strip():
            ls.pop()
        if ls and ls[-1].strip().isdigit():  # numero da proxima fala
            ls.pop()
        text = clean_text("\n".join(ls))
        if text:
            cues.append({"start": b["start"], "end": b["end"], "text": text, "orig": None})
    return cues


# ----------------------------------------------------------------- traducao
def _google(text, target, timeout=NET_TIMEOUT):
    """Google Tradutor (endpoint publico). O texto vai no corpo da requisicao (POST, HTTPS)."""
    url = ("https://translate.googleapis.com/translate_a/single?client=gtx&sl=auto&dt=t&tl="
           + urllib.parse.quote(target))
    data = urllib.parse.urlencode({"q": text}).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={
        "User-Agent": "Mozilla/5.0",
        "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        payload = json.loads(r.read(5_000_000).decode("utf-8"))
    out = "".join(part[0] for part in payload[0] if isinstance(part, list) and part
                  and isinstance(part[0], str))
    if not out:
        raise ValueError("resposta vazia")
    return out


def _retry(fn, stop, tries=3):
    """Tenta de novo (espera 1 s, depois 3 s). Para na hora se o usuario cancelar."""
    for i in range(tries):
        if stop.is_set():
            raise Cancelled()
        try:
            return fn()
        except Cancelled:
            raise
        except Exception:
            if i == tries - 1:
                return None
            if stop.wait(1 + 2 * i):
                raise Cancelled()


def translate_lines(lines, target, progress, stop, log, translator=_google):
    """Traduz em blocos (uma fala por linha) mantendo a correspondencia com o tempo.
    Sem internet, desiste rapido e mantem o original."""
    out = [" ".join((l or "").split()) for l in lines]
    chunks, cur, size = [], [], 0
    for i, line in enumerate(out):
        if cur and size + len(line) + 1 > 1500:
            chunks.append(cur)
            cur, size = [], 0
        cur.append((i, line))
        size += len(line) + 1
    if cur:
        chunks.append(cur)

    net_fail = line_fail = 0
    for ci, ch in enumerate(chunks):
        joined = "\n".join(l for _, l in ch)
        res = _retry(lambda: translator(joined, target), stop)
        if res is None:  # falha de rede: nao adianta tentar linha por linha
            net_fail += 1
            if ci == 0 or net_fail >= 2:
                log("  Aviso: não consegui acessar o Google Tradutor (sem internet?). "
                    "As falas não traduzidas ficaram no idioma original.")
                return out
            continue
        parts = res.strip("\n").split("\n")
        if len(parts) != len(ch):  # o tradutor juntou/separou linhas: traduz uma a uma
            parts = []
            for _, l in ch:
                t = _retry(lambda l=l: translator(l, target), stop, tries=2)
                if t is None:
                    line_fail += 1
                parts.append(t if t else l)
        for (i, _), p in zip(ch, parts):
            p = " ".join(p.split())
            if p:
                out[i] = p
        progress((ci + 1) / len(chunks))
    if line_fail or net_fail:
        log(f"  Aviso: {line_fail + net_fail} trecho(s) não foram traduzidos e ficaram no original.")
    return out


# ----------------------------------------------------------------- ffmpeg
def get_ffmpeg():
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        exe = shutil.which("ffmpeg")
        if exe:
            return exe
        raise RuntimeError("FFmpeg não encontrado. Rode o instalador de novo.")


def probe_duration(path):
    try:
        import av
        with av.open(path) as c:
            if c.duration:
                return c.duration / 1_000_000
    except Exception:
        pass
    return None


def has_real_video(path):
    """True se o arquivo tem imagem de verdade (capa de MP3 nao conta)."""
    p = subprocess.run([get_ffmpeg(), "-hide_banner", "-nostdin", "-i", os.path.abspath(path)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace",
                       creationflags=NO_WINDOW)
    return any("Stream #" in l and "Video:" in l and "attached pic" not in l
               for l in p.stderr.splitlines())


def run_ffmpeg(args, duration, progress, stop, cwd=None):
    cmd = [get_ffmpeg(), "-y", "-hide_banner", "-nostdin", "-loglevel", "error",
           "-nostats", "-progress", "pipe:1"] + args
    p = _popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
               text=True, encoding="utf-8", errors="replace")
    err = []
    t = threading.Thread(target=lambda: err.extend(p.stderr.readlines()), daemon=True)
    t.start()
    try:
        for line in p.stdout:
            if stop.is_set():
                _kill(p)
                raise Cancelled()
            if line.startswith(("out_time_us=", "out_time_ms=")) and duration:
                try:
                    progress(min(int(line.split("=")[1]) / 1e6 / duration, 1))
                except ValueError:
                    pass
        p.wait()
    finally:
        _forget(p)
    t.join(timeout=5)
    if stop.is_set():
        raise Cancelled()
    if p.returncode != 0:
        raise RuntimeError("FFmpeg falhou:\n" + "".join(err[-15:]))


def _partial_name(out):
    base, ext = os.path.splitext(out)
    return f"{base}.parcial{ext}"


def _finish_output(tmp_out, out):
    os.replace(tmp_out, out)


def burn_subtitles(video, srt, out, lang, font_size, progress, stop):
    """Grava a legenda na imagem. Arquivo so de audio vira video com fundo preto.
    Os metadados do original (ex.: localizacao GPS) nao sao copiados."""
    font = FONT_BY_LANG.get((lang or "").split("-")[0], "Arial")
    style = (f"FontName={font},FontSize={font_size},PrimaryColour=&H00FFFFFF,"
             "OutlineColour=&H00000000,BorderStyle=1,Outline=2,Shadow=0,MarginV=18")
    vf = f"subtitles=legenda.srt:charenc=UTF-8:force_style='{style}'"
    tmp = make_temp_dir("legendador_")
    part = _partial_name(out)
    try:
        # Copia com nome simples: evita problemas de caminho do Windows no filtro do FFmpeg
        shutil.copy(srt, os.path.join(tmp, "legenda.srt"))
        if has_real_video(video):
            inputs = ["-i", os.path.abspath(video)]
            maps = ["-map", "0:V:0", "-map", "0:a?"]
        else:
            inputs = ["-f", "lavfi", "-i", "color=c=black:s=1280x720:r=25",
                      "-i", os.path.abspath(video)]
            maps = ["-map", "0:v", "-map", "1:a:0", "-shortest"]
        run_ffmpeg(inputs + ["-vf", vf] + maps +
                   ["-map_metadata", "-1",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
                    os.path.abspath(part)],
                   probe_duration(video), progress, stop, cwd=tmp)
        _finish_output(part, out)
    except BaseException:
        try:
            os.remove(part)
        except OSError:
            pass
        raise
    finally:
        remove_temp_dir(tmp)


def mux_subtitles(video, srt, out, lang, lang_name, progress, stop):
    """Adiciona a legenda como faixa liga/desliga (.mkv), sem recodificar o video."""
    iso = ISO3.get((lang or "").split("-")[0], "und")
    part = _partial_name(out)
    try:
        run_ffmpeg(["-i", os.path.abspath(video), "-i", os.path.abspath(srt),
                    "-map", "0:V", "-map", "0:a?", "-map", "1:0",
                    "-map_metadata", "-1",
                    "-c", "copy", "-c:s", "srt",
                    "-metadata:s:s:0", f"language={iso}", "-metadata:s:s:0", f"title={lang_name}",
                    "-disposition:s:0", "default", os.path.abspath(part)],
                   probe_duration(video), progress, stop)
        _finish_output(part, out)
    except BaseException:
        try:
            os.remove(part)
        except OSError:
            pass
        raise


def extract_clip_wav(video, start, end, path):
    """Recorta o audio de um trecho para ouvir no editor."""
    subprocess.run([get_ffmpeg(), "-y", "-hide_banner", "-nostdin", "-loglevel", "error",
                    "-ss", f"{max(0, start - 0.2):.3f}", "-t", f"{max(0.3, end - start + 0.4):.3f}",
                    "-i", os.path.abspath(video), "-vn", "-ac", "1", "-ar", "22050", path],
                   check=True, capture_output=True, creationflags=NO_WINDOW, timeout=60)


# ----------------------------------------------------------------- whisper
def load_model(name, log):
    from faster_whisper import WhisperModel
    kw = dict(device="cpu", compute_type="int8", cpu_threads=os.cpu_count() or 4)
    try:  # ja baixado: abre sem acessar a internet
        return WhisperModel(name, local_files_only=True, **kw)
    except Exception:
        pass
    log(f"Baixando o modelo '{name}' (só na primeira vez; pode demorar)...")
    return WhisperModel(name, **kw)


def load_audio_16k(path, stop=None):
    """Extrai o audio (mono, 16 kHz) com o FFmpeg, no formato que o Whisper usa.
    Evita o leitor de audio do faster-whisper, que quebra com versoes novas do PyAV."""
    import numpy as np
    p = _popen([get_ffmpeg(), "-nostdin", "-loglevel", "error", "-i", os.path.abspath(path),
                "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "-"],
               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    err = []
    t = threading.Thread(target=lambda: err.append(p.stderr.read()), daemon=True)
    t.start()
    buf = bytearray()
    try:
        while True:
            if stop is not None and stop.is_set():
                _kill(p)
                raise Cancelled()
            chunk = p.stdout.read(1 << 20)
            if not chunk:
                break
            buf += chunk
        p.wait()
    finally:
        _forget(p)
    t.join(timeout=5)
    if stop is not None and stop.is_set():
        raise Cancelled()
    if p.returncode != 0:
        msg = (err[0] if err else b"").decode("utf-8", "replace")[-800:]
        raise RuntimeError("Não consegui ler o áudio do arquivo:\n" + msg)
    if len(buf) % 2:
        del buf[-1]
    if not buf:
        raise RuntimeError("O arquivo não tem áudio.")
    audio = np.frombuffer(buf, dtype=np.int16).astype(np.float32) / 32768.0
    del buf
    return audio


def transcribe(model, path, src_lang, progress, stop, log):
    audio = load_audio_16k(path, stop)
    if stop.is_set():
        raise Cancelled()
    segments, info = model.transcribe(audio, language=src_lang, vad_filter=True, beam_size=5)
    if src_lang is None:
        log(f"  Idioma detectado: {info.language} ({info.language_probability:.0%} de certeza)")
    cues = []
    for seg in segments:
        if stop.is_set():
            raise Cancelled()
        text = " ".join(seg.text.split())
        if text:
            cues.append({"start": seg.start, "end": seg.end, "text": text, "orig": text})
        if info.duration:
            progress(min(seg.end / info.duration, 1))
    return cues, info.language


# ----------------------------------------------------------------- editor
class Editor(tk.Toplevel):
    """Editor das falas: tabela + painel de edicao. Devolve a lista editada via on_done
    (ou None se cancelado)."""

    def __init__(self, master, cues, video, translated, target, on_done):
        super().__init__(master)
        self.title("Editor de legenda" + (f" - {os.path.basename(video)}" if video else ""))
        self.geometry("1050x680")
        self.minsize(820, 520)
        self.cues = sorted((dict(c) for c in cues), key=lambda c: c["start"])
        self.video, self.translated, self.target = video, translated, target
        self.on_done = on_done
        self.cur = None
        self._loading = False
        self._finished = False
        self._tmpdir = make_temp_dir("legendador_audio_")
        self._play_n = 0
        self.protocol("WM_DELETE_WINDOW", self.cancel)
        self._build()
        self.refresh(0)
        self.transient(master)
        try:
            self.grab_set()
        except tk.TclError:
            pass
        self.focus_set()

    # --- montagem
    def _build(self):
        f = ttk.Frame(self, padding=10)
        f.pack(fill="both", expand=True)
        ttk.Label(f, text="Clique numa fala para editar. Duplo clique toca o trecho. "
                          "As alterações são aplicadas ao trocar de linha ou concluir.").pack(anchor="w")

        tf = ttk.Frame(f)
        tf.pack(fill="both", expand=True, pady=(6, 8))
        cols = ["n", "ini", "fim"] + (["orig"] if self.translated else []) + ["txt"]
        self.tv = ttk.Treeview(tf, columns=cols, show="headings", selectmode="browse")
        heads = {"n": ("#", 45, False), "ini": ("Início", 100, False), "fim": ("Fim", 100, False),
                 "orig": ("Original (transcrição)", 330, True), "txt": ("Legenda", 330, True)}
        for c in cols:
            title, w, stretch = heads[c]
            self.tv.heading(c, text=title)
            self.tv.column(c, width=w, stretch=stretch, anchor="w")
        sb = ttk.Scrollbar(tf, orient="vertical", command=self.tv.yview)
        self.tv.configure(yscrollcommand=sb.set)
        self.tv.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tv.bind("<<TreeviewSelect>>", self._on_select)
        self.tv.bind("<Double-1>", lambda e: self.play())

        ed = ttk.LabelFrame(f, text="Fala selecionada", padding=8)
        ed.pack(fill="x")
        ed.columnconfigure(1, weight=1)

        r0 = ttk.Frame(ed)
        r0.grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 6))
        ttk.Label(r0, text="Início:").pack(side="left")
        self.ini_var = tk.StringVar()
        ttk.Entry(r0, textvariable=self.ini_var, width=14).pack(side="left", padx=(4, 12))
        ttk.Label(r0, text="Fim:").pack(side="left")
        self.fim_var = tk.StringVar()
        ttk.Entry(r0, textvariable=self.fim_var, width=14).pack(side="left", padx=(4, 12))
        self.play_btn = ttk.Button(r0, text="Ouvir trecho", command=self.play)
        self.play_btn.pack(side="left")
        ttk.Button(r0, text="Parar", command=self.stop_audio).pack(side="left", padx=4)
        if not (winsound and self.video):
            self.play_btn.config(state="disabled")

        row = 1
        self.orig_txt = None
        if self.translated:
            ttk.Label(ed, text="Original:").grid(row=row, column=0, sticky="nw", padx=(0, 6))
            self.orig_txt = tk.Text(ed, height=2, wrap="word", font=("Segoe UI", 10), undo=True)
            self.orig_txt.grid(row=row, column=1, sticky="ew", pady=2)
            self.retr_btn = ttk.Button(ed, text="Traduzir de novo", command=self.retranslate)
            self.retr_btn.grid(row=row, column=2, sticky="n", padx=(6, 0))
            row += 1
        ttk.Label(ed, text="Legenda:").grid(row=row, column=0, sticky="nw", padx=(0, 6))
        self.txt = tk.Text(ed, height=3, wrap="word", font=("Segoe UI", 11), undo=True)
        self.txt.grid(row=row, column=1, sticky="ew", pady=2)
        ttk.Label(ed, text="Enter = quebra\nde linha manual", foreground="#666").grid(
            row=row, column=2, sticky="nw", padx=(6, 0))
        row += 1

        ops = ttk.Frame(ed)
        ops.grid(row=row, column=0, columnspan=3, sticky="w", pady=(8, 0))
        for label, cmd in (("Juntar com a próxima", self.merge_next), ("Dividir em duas", self.split),
                           ("Nova fala depois desta", self.insert_after), ("Apagar fala", self.delete)):
            ttk.Button(ops, text=label, command=cmd).pack(side="left", padx=(0, 6))

        bottom = ttk.Frame(f)
        bottom.pack(fill="x", pady=(10, 0))
        self.count_var = tk.StringVar()
        ttk.Label(bottom, textvariable=self.count_var).pack(side="left")
        ttk.Button(bottom, text="Concluir", command=self.finish).pack(side="right")
        ttk.Button(bottom, text="Cancelar", command=self.cancel).pack(side="right", padx=6)

    # --- tabela
    def _row_values(self, i):
        c = self.cues[i]
        vals = [i + 1, fmt_ts(c["start"]), fmt_ts(c["end"])]
        if self.translated:
            vals.append((c.get("orig") or "").replace("\n", " / "))
        vals.append((c.get("text") or "").replace("\n", " / "))
        return vals

    def refresh(self, select=None):
        self._loading = True
        self.tv.delete(*self.tv.get_children())
        for i in range(len(self.cues)):
            self.tv.insert("", "end", iid=str(i), values=self._row_values(i))
        self.cur = None
        self._loading = False
        self.count_var.set(f"{len(self.cues)} falas")
        if self.cues:
            i = max(0, min(select or 0, len(self.cues) - 1))
            self.tv.selection_set(str(i))
            self.tv.see(str(i))
            self._load(i)
        else:
            self._clear_fields()

    def _clear_fields(self):
        self.ini_var.set("")
        self.fim_var.set("")
        self.txt.delete("1.0", "end")
        if self.orig_txt:
            self.orig_txt.delete("1.0", "end")

    def _load(self, i):
        c = self.cues[i]
        self.cur = i
        self.ini_var.set(fmt_ts(c["start"]))
        self.fim_var.set(fmt_ts(c["end"]))
        self.txt.delete("1.0", "end")
        self.txt.insert("1.0", c.get("text") or "")
        self.txt.edit_reset()
        if self.orig_txt:
            self.orig_txt.delete("1.0", "end")
            self.orig_txt.insert("1.0", c.get("orig") or "")
            self.orig_txt.edit_reset()

    def _on_select(self, _e=None):
        if self._loading:
            return
        sel = self.tv.selection()
        if not sel:
            return
        i = int(sel[0])
        if i == self.cur:
            return
        target = self.cues[i]
        if not self.commit():
            self._loading = True
            self.tv.selection_set(str(self.cur))
            self._loading = False
            return
        if self._resort():
            self.refresh(self.cues.index(target))
            return
        self._load(i)

    def commit(self):
        """Aplica os campos na fala atual. Devolve False se algo estiver invalido."""
        if self.cur is None or self.cur >= len(self.cues):
            return True
        try:
            s, e = parse_ts(self.ini_var.get()), parse_ts(self.fim_var.get())
        except ValueError:
            messagebox.showerror(APP, "Tempo inválido. Use o formato 00:01:02,500.", parent=self)
            return False
        if e <= s:
            messagebox.showerror(APP, "O fim precisa ser depois do início.", parent=self)
            return False
        c = self.cues[self.cur]
        c["start"], c["end"] = s, e
        c["text"] = clean_text(self.txt.get("1.0", "end-1c"))
        if self.orig_txt:
            c["orig"] = clean_text(self.orig_txt.get("1.0", "end-1c"))
        self.tv.item(str(self.cur), values=self._row_values(self.cur))
        return True

    def _resort(self):
        """Se um tempo editado mudou a ordem, reordena. Devolve True se mudou."""
        order = sorted(self.cues, key=lambda c: c["start"])
        if all(a is b for a, b in zip(order, self.cues)):
            return False
        self.cues = order
        return True

    def _commit_sorted(self):
        """commit() + reordenacao, mantendo a fala atual selecionada."""
        if self.cur is None:
            return True
        c = self.cues[self.cur]
        if not self.commit():
            return False
        if self._resort():
            self.refresh(self.cues.index(c))
        return True

    # --- operacoes
    def merge_next(self):
        if self.cur is None or not self._commit_sorted():
            return
        i = self.cur
        if i + 1 >= len(self.cues):
            return
        a, b = self.cues[i], self.cues[i + 1]
        a["end"] = max(a["end"], b["end"])
        a["text"] = " ".join(x for x in (a["text"], b["text"]) if x)
        if a.get("orig") is not None or b.get("orig") is not None:
            a["orig"] = " ".join(x for x in (a.get("orig"), b.get("orig")) if x)
        del self.cues[i + 1]
        self.refresh(i)

    def split(self):
        if self.cur is None or not self._commit_sorted():
            return
        i = self.cur
        c = self.cues[i]
        t1, t2 = split_text_half(c["text"])
        if not t2:
            messagebox.showinfo(APP, "Esta fala tem uma palavra só; não há onde dividir.", parent=self)
            return
        mid = c["start"] + (c["end"] - c["start"]) * len(t1) / max(1, len(t1) + len(t2))
        o1 = o2 = None
        if c.get("orig"):
            o1, o2 = split_text_half(c["orig"])
        self.cues[i:i + 1] = [{"start": c["start"], "end": mid, "text": t1, "orig": o1},
                              {"start": mid, "end": c["end"], "text": t2, "orig": o2}]
        self.refresh(i)

    def insert_after(self):
        if not self.cues:
            self.cues.append({"start": 0.0, "end": 2.0, "text": "", "orig": "" if self.translated else None})
            self.refresh(0)
            self.txt.focus_set()
            return
        if self.cur is None or not self._commit_sorted():
            return
        i = self.cur
        s = self.cues[i]["end"]
        nxt = self.cues[i + 1]["start"] if i + 1 < len(self.cues) else None
        e = nxt if nxt is not None and nxt - s >= 0.5 else s + 2.0
        self.cues.insert(i + 1, {"start": s, "end": e, "text": "",
                                 "orig": "" if self.translated else None})
        self.refresh(i + 1)
        self.txt.focus_set()

    def delete(self):
        if self.cur is None:
            return
        i = self.cur
        del self.cues[i]
        self.cur = None
        self.refresh(i)

    def retranslate(self):
        """Traduz a fala de novo sem travar a janela (a internet pode demorar)."""
        if not (self.orig_txt and self.target) or self.cur is None:
            return
        src = " ".join(self.orig_txt.get("1.0", "end-1c").split())
        if not src:
            return
        cue = self.cues[self.cur]
        res = {}

        def work():
            try:
                res["t"] = _google(src, self.target)
            except Exception as e:
                res["e"] = e
        th = threading.Thread(target=work, daemon=True)
        th.start()
        self.retr_btn.config(state="disabled", text="Traduzindo...")

        def check():
            if self._finished:
                return
            if th.is_alive():
                self.after(150, check)
                return
            self.retr_btn.config(state="normal", text="Traduzir de novo")
            if "e" in res:
                messagebox.showerror(APP, f"Não consegui traduzir agora (internet?).\n{res['e']}", parent=self)
            elif self.cur is not None and self.cues[self.cur] is cue:
                self.txt.delete("1.0", "end")
                self.txt.insert("1.0", res["t"].strip())
        self.after(150, check)

    # --- audio
    def play(self):
        if not (winsound and self.video):
            return
        try:
            s, e = parse_ts(self.ini_var.get()), parse_ts(self.fim_var.get())
        except ValueError:
            return
        self.stop_audio()
        self._play_n += 1
        path = os.path.join(self._tmpdir, f"trecho{self._play_n}.wav")

        def work():
            try:
                extract_clip_wav(self.video, s, e, path)
                winsound.PlaySound(path, winsound.SND_FILENAME | winsound.SND_ASYNC)
            except Exception:
                pass
        threading.Thread(target=work, daemon=True).start()

    def stop_audio(self):
        if winsound:
            try:
                winsound.PlaySound(None, 0)
            except Exception:
                pass

    # --- saida
    def _close(self, result):
        if self._finished:
            return
        self._finished = True
        self.stop_audio()
        try:
            self.grab_release()
        except Exception:
            pass
        self.destroy()
        remove_temp_dir(self._tmpdir)
        self.on_done(result)

    def finish(self):
        if not self.commit():
            return
        cues = [c for c in self.cues if clean_text(c.get("text"))]
        if not cues:
            messagebox.showerror(APP, "A legenda ficou vazia.", parent=self)
            return
        self._close(sorted(cues, key=lambda c: c["start"]))

    def cancel(self):
        if messagebox.askyesno(APP, "Descartar as alterações e parar?", parent=self):
            self._close(None)


# ----------------------------------------------------------------- janela principal
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(APP)
        self.minsize(660, 620)
        self.files = []
        self.last_output_dir = None
        self.msgs = queue.Queue()
        self.stop = threading.Event()
        self.worker = None
        self._loaded = None
        self._build()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(100, self._poll)

    def _combo(self, parent, row, label, options):
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", pady=4)
        var = tk.StringVar(value=options[0][0])
        cb = ttk.Combobox(parent, textvariable=var, values=[o[0] for o in options],
                          state="readonly", width=48)
        cb.grid(row=row, column=1, columnspan=2, sticky="ew", pady=4)
        return var

    def _build(self):
        f = ttk.Frame(self, padding=14)
        f.pack(fill="both", expand=True)
        f.columnconfigure(1, weight=1)

        ttk.Label(f, text="Vídeo(s):").grid(row=0, column=0, sticky="w", pady=4)
        self.file_var = tk.StringVar(value="Nenhum arquivo escolhido")
        ttk.Entry(f, textvariable=self.file_var, state="readonly").grid(row=0, column=1, sticky="ew", pady=4)
        ttk.Button(f, text="Escolher...", command=self.pick).grid(row=0, column=2, padx=(6, 0), pady=4)

        self.src_var = self._combo(f, 1, "Idioma falado:", SRC_LANGS)
        self.tgt_var = self._combo(f, 2, "Traduzir para:", TGT_LANGS)
        ttk.Label(f, text="Para traduzir, o texto das falas é enviado ao Google Tradutor. "
                          "A transcrição acontece só no seu PC.",
                  foreground="#666").grid(row=3, column=1, columnspan=2, sticky="w")
        self.model_var = self._combo(f, 4, "Precisão:", MODELS)
        self.out_var = self._combo(f, 5, "Resultado:", OUTPUTS)
        self.size_var = self._combo(f, 6, "Tamanho da letra:", FONT_SIZES)

        self.review_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(f, text="Abrir o editor para revisar a legenda antes de salvar",
                        variable=self.review_var).grid(row=7, column=0, columnspan=3, sticky="w", pady=(8, 4))

        bar = ttk.Frame(f)
        bar.grid(row=8, column=0, columnspan=3, sticky="ew", pady=(8, 4))
        self.start_btn = ttk.Button(bar, text="Iniciar", command=self.start)
        self.start_btn.pack(side="left")
        self.cancel_btn = ttk.Button(bar, text="Cancelar", command=self.cancel, state="disabled")
        self.cancel_btn.pack(side="left", padx=6)
        self.open_btn = ttk.Button(bar, text="Abrir pasta do resultado", command=self.open_folder,
                                   state="disabled")
        self.open_btn.pack(side="right")

        bar2 = ttk.Frame(f)
        bar2.grid(row=9, column=0, columnspan=3, sticky="ew", pady=(2, 4))
        self.existing_btn = ttk.Button(bar2, text="Usar uma legenda .srt que já tenho...",
                                       command=self.start_existing)
        self.existing_btn.pack(side="left")
        ttk.Label(bar2, text="(pula a transcrição e a tradução)", foreground="#666").pack(side="left", padx=6)

        self.stage_var = tk.StringVar(value="Pronto.")
        ttk.Label(f, textvariable=self.stage_var).grid(row=10, column=0, columnspan=3, sticky="w", pady=(6, 2))
        self.pbar = ttk.Progressbar(f, maximum=100)
        self.pbar.grid(row=11, column=0, columnspan=3, sticky="ew")

        self.log_box = tk.Text(f, height=10, wrap="word", state="disabled", font=("Consolas", 9))
        self.log_box.grid(row=12, column=0, columnspan=3, sticky="nsew", pady=(10, 0))
        f.rowconfigure(12, weight=1)

    @staticmethod
    def _value(var, options):
        return dict(options)[var.get()]

    def _cfg(self):
        return {
            "src": self._value(self.src_var, SRC_LANGS),
            "tgt": self._value(self.tgt_var, TGT_LANGS),
            "tgt_name": self.tgt_var.get(),
            "model": self._value(self.model_var, MODELS),
            "out": self._value(self.out_var, OUTPUTS),
            "size": self._value(self.size_var, FONT_SIZES),
            "review": self.review_var.get(),
        }

    # --- acoes
    def pick(self):
        files = filedialog.askopenfilenames(title="Escolha o(s) vídeo(s)", filetypes=VIDEO_TYPES)
        if files:
            seen, uniq = set(), []
            for f in files:
                k = os.path.normcase(os.path.abspath(f))
                if k not in seen:
                    seen.add(k)
                    uniq.append(f)
            self.files = uniq
            self.file_var.set(self.files[0] if len(self.files) == 1
                              else f"{len(self.files)} arquivos escolhidos")

    def _begin(self, target, *args):
        self.stop.clear()
        for b in (self.start_btn, self.existing_btn, self.open_btn):
            b.config(state="disabled")
        self.cancel_btn.config(state="normal")
        self.log_box.config(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.config(state="disabled")
        self.worker = threading.Thread(target=self._run, args=(target,) + args, daemon=True)
        self.worker.start()

    def start(self):
        if not self.files:
            messagebox.showwarning(APP, "Escolha pelo menos um vídeo primeiro.")
            return
        self._begin(self._job_transcribe, list(self.files), self._cfg())

    def start_existing(self):
        if len(self.files) > 1:
            messagebox.showwarning(APP, "Para usar uma legenda pronta, escolha só um vídeo.")
            return
        cfg = self._cfg()
        if not self.files and cfg["out"] != "srt":
            messagebox.showwarning(APP, "Escolha primeiro o vídeo onde a legenda vai entrar.\n"
                                        "(Para só editar o .srt, mude o Resultado para 'Só o arquivo de legenda'.)")
            return
        srt = filedialog.askopenfilename(title="Escolha a legenda .srt", filetypes=SRT_TYPES,
                                         initialdir=os.path.dirname(self.files[0]) if self.files else None)
        if srt:
            self._begin(self._job_existing, self.files[0] if self.files else None, srt, cfg)

    def cancel(self):
        self.stop.set()
        self.stage_var.set("Cancelando...")
        with _REG_LOCK:
            procs = list(_ACTIVE_PROCS)
        for p in procs:
            _kill(p)

    def _on_close(self):
        if self.worker and self.worker.is_alive():
            if not messagebox.askyesno(APP, "Um trabalho está em andamento.\n"
                                            "Cancelar e fechar? O que ainda não foi salvo será perdido."):
                return
            self.stop.set()
        cleanup_all()
        self.destroy()

    def open_folder(self):
        if self.last_output_dir and os.name == "nt":
            os.startfile(self.last_output_dir)

    # --- comunicacao com a thread de trabalho
    def log(self, text):
        self.msgs.put(("log", text))

    def stage(self, text):
        self.msgs.put(("stage", text))
        self.msgs.put(("progress", 0))

    def progress(self, frac):
        self.msgs.put(("progress", frac * 100))

    def ask_edit(self, cues, video, translated, target):
        """Abre o editor na thread da interface e espera o resultado."""
        ev, ans = threading.Event(), {}
        self.msgs.put(("edit", (cues, video, translated, target, ev, ans)))
        self.stage("Aguardando a revisão no editor...")
        while not ev.wait(0.2):
            if self.stop.is_set():
                raise Cancelled()
        return ans.get("cues")

    def _handle(self, kind, data):
        if kind == "log":
            self.log_box.config(state="normal")
            self.log_box.insert("end", data + "\n")
            self.log_box.see("end")
            self.log_box.config(state="disabled")
        elif kind == "stage":
            self.stage_var.set(data)
        elif kind == "progress":
            self.pbar["value"] = data
        elif kind == "edit":
            cues, video, translated, target, ev, ans = data

            def done(result, ev=ev, ans=ans):
                ans["cues"] = result
                ev.set()
            try:
                Editor(self, cues, video, translated, target, done)
            except Exception as e:
                self._handle("log", f"ERRO ao abrir o editor: {e}")
                done(None)
        elif kind == "done":
            self.start_btn.config(state="normal")
            self.existing_btn.config(state="normal")
            self.cancel_btn.config(state="disabled")
            if self.last_output_dir:
                self.open_btn.config(state="normal")
            if data:
                messagebox.showinfo(APP, data)

    def _poll(self):
        try:
            while True:
                try:
                    kind, data = self.msgs.get_nowait()
                except queue.Empty:
                    break
                try:
                    self._handle(kind, data)
                except Exception:
                    traceback.print_exc()
        finally:
            try:
                self.after(100, self._poll)
            except tk.TclError:
                pass  # janela fechada

    # --- trabalho
    def _run(self, job, *args):
        final = None
        try:
            self.stage("Preparando...")
            final = job(*args) or "Concluído! Clique em 'Abrir pasta do resultado' para ver os arquivos."
            self.stage("Concluído.")
            self.progress(1)
        except Cancelled:
            self.stage("Cancelado.")
            self.log("Cancelado.")
        except Exception as e:
            self.stage("Erro.")
            self.log("ERRO: " + str(e))
            self.log(traceback.format_exc())
            final = "Deu erro. Veja os detalhes na caixa de mensagens."
        self.msgs.put(("done", final))

    def _model(self, name):
        if self._loaded is not None and self._loaded[0] == name:
            return self._loaded[1]
        self._loaded = None  # libera o modelo anterior antes de carregar outro
        self.log(f"Carregando o modelo '{name}'...")
        res = {}

        def work():
            try:
                res["m"] = load_model(name, self.log)
            except BaseException as e:
                res["e"] = e
        th = threading.Thread(target=work, daemon=True)
        th.start()
        while th.is_alive():
            if self.stop.is_set():
                raise Cancelled()
            th.join(0.2)
        if "e" in res:
            raise res["e"]
        self._loaded = (name, res["m"])
        return res["m"]

    def _job_transcribe(self, files, cfg):
        errors = []
        for n, video in enumerate(files, 1):
            tag = f"[{n}/{len(files)}] " if len(files) > 1 else ""
            self.log(f"\n{tag}{os.path.basename(video)}")
            try:
                self._process(video, cfg, tag, files)
            except Cancelled:
                raise
            except Exception as e:
                errors.append(os.path.basename(video))
                self.log(f"  ERRO neste arquivo: {e}")
                self.log("  " + traceback.format_exc().strip().splitlines()[-1])
        if errors:
            ok = len(files) - len(errors)
            return (f"Terminado: {ok} de {len(files)} arquivo(s) deram certo.\n"
                    f"Com erro: {', '.join(errors)}\nVeja os detalhes na caixa de mensagens.")
        return None

    def _process(self, video, cfg, tag, all_inputs):
        base, _ = os.path.splitext(video)
        folder = os.path.dirname(os.path.abspath(video))
        check_writable(folder)
        self.last_output_dir = folder

        model = self._model(cfg["model"])
        if self.stop.is_set():
            raise Cancelled()
        self.stage(f"{tag}Etapa 1: transcrevendo o áudio...")
        cues, spoken = transcribe(model, video, cfg["src"], self.progress, self.stop, self.log)
        if not cues:
            self.log("  Nenhuma fala encontrada neste arquivo.")
            return
        orig_srt = unique_path(f"{base}.{spoken}.srt", all_inputs)
        write_srt(cues, orig_srt, key="orig")
        self.log(f"  Transcrição salva: {os.path.basename(orig_srt)}")

        tgt = cfg["tgt"]
        translated = bool(tgt and tgt.split("-")[0] != spoken)
        if translated:
            self.stage(f"{tag}Etapa 2: traduzindo...")
            texts = translate_lines([c["orig"] for c in cues], tgt, self.progress, self.stop, self.log)
            for c, t in zip(cues, texts):
                c["text"] = t
            srt = unique_path(f"{base}.{tgt}.srt", all_inputs)
            lang, lang_name = tgt, cfg["tgt_name"]
        else:
            if tgt:
                self.log("  O vídeo já está no idioma escolhido; sem tradução.")
            srt, lang = orig_srt, spoken
            lang_name = dict((v, k) for k, v in SRC_LANGS).get(spoken, spoken)
            for c in cues:
                c["orig"] = None

        if cfg["review"]:
            edited = self.ask_edit(cues, video, translated, tgt if translated else None)
            if edited is None:
                if translated:
                    write_srt(cues, srt)
                    self.log(f"  Tradução sem revisão salva: {os.path.basename(srt)}")
                self.log("  Parado no editor, como pedido.")
                raise Cancelled()
            cues = edited
            if translated:
                write_srt(cues, orig_srt, key="orig")
            self.log("  Revisão aplicada.")
        write_srt(cues, srt)
        if translated:
            self.log(f"  Tradução salva: {os.path.basename(srt)}")
        elif cfg["review"]:
            self.log(f"  Legenda revisada salva: {os.path.basename(srt)}")

        self._render(video, srt, cfg, lang, lang_name, tag, all_inputs)

    def _job_existing(self, video, srt_in, cfg):
        self.log(os.path.basename(srt_in))
        cues = parse_srt(srt_in)
        if not cues:
            raise RuntimeError("Não encontrei falas nesse arquivo .srt.")
        self.log(f"  {len(cues)} falas lidas.")
        out_dir = os.path.dirname(os.path.abspath(video or srt_in))
        check_writable(out_dir)
        self.last_output_dir = out_dir
        inputs = [p for p in (video, srt_in) if p]
        if cfg["review"]:
            edited = self.ask_edit(cues, video, False, None)
            if edited is None:
                self.log("  Parado no editor, como pedido. Nada foi alterado.")
                raise Cancelled()
            cues = edited
            base = re.sub(r"_editado( \(\d+\))?$", "", os.path.splitext(srt_in)[0])
            saved = unique_path(base + "_editado.srt", inputs)
            write_srt(cues, saved)
            self.log(f"  Legenda revisada salva: {os.path.basename(saved)}")
        if not video or cfg["out"] == "srt":
            return None
        # Sempre grava a partir de uma copia normalizada (UTF-8, sem marcas de formatacao)
        tmp = make_temp_dir("legendador_srt_")
        try:
            norm = os.path.join(tmp, "legenda.srt")
            write_srt(cues, norm)
            lang = detect_script(" ".join(c["text"] for c in cues))
            self._render(video, norm, cfg, lang, "Legenda", "", inputs)
        finally:
            remove_temp_dir(tmp)
        return None

    def _render(self, video, srt, cfg, lang, lang_name, tag, all_inputs):
        if cfg["out"] == "srt":
            return
        base, _ = os.path.splitext(video)
        mode = cfg["out"]
        if mode == "soft" and not has_real_video(video):
            self.log("  Arquivo só de áudio: vou gerar um vídeo com fundo preto e a legenda gravada.")
            mode = "burn"
        if mode == "burn":
            out = unique_path(f"{base}_legendado.mp4", all_inputs)
            self.stage(f"{tag}Etapa 3: gravando a legenda no vídeo...")
            burn_subtitles(video, srt, out, lang, cfg["size"], self.progress, self.stop)
        else:
            out = unique_path(f"{base}_legendado.mkv", all_inputs)
            self.stage(f"{tag}Etapa 3: adicionando a faixa de legenda...")
            mux_subtitles(video, srt, out, lang, lang_name, self.progress, self.stop)
        self.log(f"  Vídeo pronto: {os.path.basename(out)}")


# ----------------------------------------------------------------- autoteste
def _gray_frame(video, t, w=640, h=360):
    return subprocess.run([get_ffmpeg(), "-nostdin", "-loglevel", "error", "-ss", f"{t:.2f}", "-i", video,
                           "-frames:v", "1", "-vf", f"scale={w}:{h}", "-f", "rawvideo", "-pix_fmt", "gray", "-"],
                          capture_output=True, check=True, creationflags=NO_WINDOW).stdout


def _changed_pixels(a, b, t, w=640, h=360):
    """Pixels que mudaram no terco de baixo e no terco de cima (controle)."""
    fa, fb = _gray_frame(a, t, w, h), _gray_frame(b, t, w, h)
    third = w * (h // 3)
    top = sum(1 for x, y in zip(fa[:third], fb[:third]) if abs(x - y) > 60)
    bottom = sum(1 for x, y in zip(fa[-third:], fb[-third:]) if abs(x - y) > 60)
    return bottom, top


def selftest(outdir, speech=None):
    """Teste de ponta a ponta usado pelo GitHub Actions para validar o .exe."""
    os.makedirs(outdir, exist_ok=True)
    lines = []
    rep = lambda status, msg: lines.append(f"{status}: {msg}")
    stop = threading.Event()
    nop = lambda *a: None
    try:
        import faster_whisper
        import ctranslate2
        import av
        assets = os.path.join(os.path.dirname(faster_whisper.__file__), "assets")
        rep("OK", f"bibliotecas: faster-whisper {faster_whisper.__version__}, ctranslate2 "
                  f"{ctranslate2.__version__}, av {av.__version__}, assets {os.listdir(assets)}")
        ff = get_ffmpeg()
        ver = subprocess.run([ff, "-version"], capture_output=True, text=True,
                             creationflags=NO_WINDOW).stdout.splitlines()[0]
        rep("OK", f"ffmpeg: {ver}")

        video = os.path.join(outdir, "video de teste.mp4")
        audio = ["-i", speech] if speech else ["-f", "lavfi", "-i", "sine=frequency=440:duration=6"]
        subprocess.run([ff, "-y", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                        "testsrc2=size=640x360:rate=25:duration=60", *audio, "-shortest",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                        "-metadata", "location=-01.4558-048.4902/", video],
                       check=True, creationflags=NO_WINDOW)
        rep("OK", f"vídeo de teste criado ({probe_duration(video):.1f} s, com GPS falso nos metadados)")

        cues = []
        if speech:
            model = load_model("tiny", nop)
            cues, lang = transcribe(model, video, None, nop, stop, nop)
            rep("OK" if cues else "FALHA", f"transcrição [{lang}]: " + " | ".join(c["orig"] for c in cues))
            if cues:
                logs = []
                texts = translate_lines([c["orig"] for c in cues], "pt", nop, stop, logs.append)
                if logs:
                    rep("AVISO", "tradução: " + " ".join(logs))
                else:
                    for c, t in zip(cues, texts):
                        c["text"] = t
                    rep("OK", "tradução para pt (POST): " + " | ".join(texts))
        if not cues:
            cues = [{"start": 0.3, "end": 5.5, "text": "Teste de legenda: ação, informação, você", "orig": None}]

        srt = os.path.join(outdir, "teste.srt")
        write_srt(cues, srt)
        t_mid = (cues[0]["start"] + cues[0]["end"]) / 2
        out = os.path.join(outdir, "teste_legendado.mp4")
        burn_subtitles(video, srt, out, "pt", 18, nop, stop)
        bottom, top = _changed_pixels(video, out, t_mid)
        rep("OK" if bottom > 400 and bottom > 3 * top else "FALHA",
            f"legenda gravada no vídeo (pixels alterados: embaixo {bottom}, em cima {top})")
        meta = subprocess.run([ff, "-hide_banner", "-i", out], capture_output=True, text=True,
                              encoding="utf-8", errors="replace").stderr
        rep("FALHA" if "048.4902" in meta else "OK", "metadados de localização removidos do vídeo final")
        rep("OK" if not os.path.exists(_partial_name(out)) else "FALHA", "sem arquivo .parcial sobrando")

        zh_srt = os.path.join(outdir, "teste_zh.srt")
        write_srt([{"start": 0.3, "end": 5.5, "text": "铁路工程课程，欢迎大家", "orig": None}], zh_srt)
        zh_out = os.path.join(outdir, "teste_zh_legendado.mp4")
        burn_subtitles(video, zh_srt, zh_out, "zh-CN", 18, nop, stop)
        bottom, top = _changed_pixels(video, zh_out, 2.0)
        font_ok = os.path.exists(os.path.join(os.environ.get("WINDIR", "C:\\Windows"), "Fonts", "msyh.ttc"))
        rep("OK" if bottom > 200 and bottom > 3 * top else "FALHA",
            f"legenda em chinês gravada (pixels alterados: embaixo {bottom}; fonte Microsoft YaHei "
            f"{'presente' if font_ok else 'ausente'} nesta máquina)")

        mkv = os.path.join(outdir, "teste_legendado.mkv")
        mux_subtitles(video, srt, mkv, "pt", "Português", nop, stop)
        with av.open(mkv) as c:
            n_sub = len(c.streams.subtitles)
        rep("OK" if n_sub == 1 else "FALHA", f"faixa de legenda no .mkv ({n_sub} faixa)")

        mp3 = os.path.join(outdir, "so audio.mp3")
        subprocess.run([ff, "-y", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "sine=duration=4",
                        mp3], check=True, creationflags=NO_WINDOW)
        mp3_out = os.path.join(outdir, "so audio_legendado.mp4")
        burn_subtitles(mp3, srt, mp3_out, "pt", 18, nop, stop)
        rep("OK" if has_real_video(mp3_out) else "FALHA", "arquivo só de áudio vira vídeo legendado")

        back = parse_srt(srt)
        rep("OK" if len(back) >= 1 else "FALHA", f"leitura de .srt ({len(back)} falas)")

        wav = os.path.join(outdir, "trecho.wav")
        extract_clip_wav(video, 0.5, 2.0, wav)
        rep("OK" if os.path.getsize(wav) > 1000 else "FALHA", "recorte de áudio para o editor")
    except Exception:
        rep("FALHA", traceback.format_exc())
    with open(os.path.join(outdir, "relatorio.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return 1 if any(l.startswith("FALHA") for l in lines) else 0


def main():
    if len(sys.argv) >= 3 and sys.argv[1] == "--selftest":
        sys.exit(selftest(sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else None))
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    App().mainloop()


if __name__ == "__main__":
    main()
