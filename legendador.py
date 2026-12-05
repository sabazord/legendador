# -*- coding: utf-8 -*-
"""
Legendador - transcreve, traduz e coloca legenda em videos.
Gratuito, sem limite e sem marca d'agua. A transcricao roda no seu PC (Whisper);
a traducao usa o Google Tradutor (precisa de internet).
"""
import os
import re
import sys
import json
import time
import queue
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


class Cancelled(Exception):
    pass


# ----------------------------------------------------------------- legenda
# Uma fala ("cue") e um dict: {"start": s, "end": s, "text": legenda, "orig": transcricao ou None}

def fmt_ts(t):
    ms = max(0, int(round(t * 1000)))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def parse_ts(s):
    """Aceita 00:01:02,500 / 01:02,5 / 62.5"""
    parts = s.strip().replace(",", ".").split(":")
    if not 1 <= len(parts) <= 3:
        raise ValueError(s)
    v = 0.0
    for p in parts:
        v = v * 60 + float(p)
    if v < 0:
        raise ValueError(s)
    return v


def is_cjk(text):
    return sum(1 for c in text if "　" <= c <= "鿿" or "가" <= c <= "힯") > len(text) / 3


def wrap_two_lines(text, width=MAX_CHARS_PER_LINE):
    """Quebra em 2 linhas equilibradas quando passa da largura."""
    cjk = is_cjk(text)
    if len(text) <= (width // 2 if cjk else width):
        return text
    words = text.split()
    if len(words) < 2:
        if cjk:  # idiomas sem espaco (ideogramas sao largos): corta no meio
            mid = (len(text) + 1) // 2
            return text[:mid] + "\n" + text[mid:]
        return text
    best = None
    for i in range(1, len(words)):
        a, b = " ".join(words[:i]), " ".join(words[i:])
        score = max(len(a), len(b))
        if best is None or score < best[0]:
            best = (score, a, b)
    return best[1] + "\n" + best[2]


def split_text_half(text):
    """Divide um texto em duas partes de tamanho parecido (para o botao Dividir)."""
    text = " ".join(text.split())
    words = text.split()
    if len(words) >= 2:
        best = None
        for i in range(1, len(words)):
            a, b = " ".join(words[:i]), " ".join(words[i:])
            score = abs(len(a) - len(b))
            if best is None or score < best[0]:
                best = (score, a, b)
        return best[1], best[2]
    mid = (len(text) + 1) // 2
    return text[:mid], text[mid:]


def split_cue(start, end, text, max_chars=MAX_CHARS_PER_CUE):
    """Divide falas longas em varias legendas, repartindo o tempo pelo tamanho do texto."""
    text = " ".join(text.split())
    limit = max_chars * 3 // 7 if is_cjk(text) else max_chars  # ~36 ideogramas
    if len(text) <= limit:
        return [(start, end, text)]
    n_parts = -(-len(text) // limit)
    target = min(limit, len(text) / n_parts + 10)
    pieces = []
    if " " in text:
        cur = ""
        for w in text.split():
            cand = (cur + " " + w).strip()
            if cur and len(cand) > target:
                pieces.append(cur)
                cur = w
            else:
                cur = cand
        if cur:
            pieces.append(cur)
    else:
        step = int(target)
        pieces = [text[i:i + step] for i in range(0, len(text), step)]
    total = sum(len(p) for p in pieces)
    out, t = [], start
    for i, p in enumerate(pieces):
        e = end if i == len(pieces) - 1 else t + (end - start) * len(p) / total
        out.append((t, e, p))
        t = e
    return out


def write_srt(cues, path, key="text"):
    """Grava as falas. Texto com quebra de linha manual e mantido como esta;
    o resto e quebrado/dividido automaticamente."""
    n = 0
    with open(path, "w", encoding="utf-8") as f:
        for c in sorted(cues, key=lambda c: c["start"]):
            txt = (c.get(key) or "").strip()
            if not txt:
                continue
            parts = [(c["start"], c["end"], txt)] if "\n" in txt else split_cue(c["start"], c["end"], txt)
            for s, e, t in parts:
                n += 1
                body = t if "\n" in t else wrap_two_lines(t)
                f.write(f"{n}\n{fmt_ts(s)} --> {fmt_ts(e)}\n{body}\n\n")
    return n


_TS_LINE = re.compile(r"(\d+:\d{1,2}:\d{1,2}[,.]\d{1,3})\s*-->\s*(\d+:\d{1,2}:\d{1,2}[,.]\d{1,3})")


def parse_srt(path):
    raw = open(path, "rb").read()
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            content = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    content = content.replace("\r\n", "\n").replace("\r", "\n")
    cues = []
    for block in re.split(r"\n\s*\n", content.strip()):
        lines = block.split("\n")
        for i, line in enumerate(lines):
            m = _TS_LINE.search(line)
            if m:
                text = "\n".join(x.strip() for x in lines[i + 1:] if x.strip())
                text = re.sub(r"</?[ibu]>|\{\\[^}]*\}", "", text)  # tira <i>, <b>, {\an8}...
                if text:
                    cues.append({"start": parse_ts(m.group(1)), "end": parse_ts(m.group(2)),
                                 "text": text, "orig": None})
                break
    return cues


# ----------------------------------------------------------------- traducao
def _google(text, target):
    url = ("https://translate.googleapis.com/translate_a/single?client=gtx&sl=auto&tl="
           + urllib.parse.quote(target) + "&dt=t&q=" + urllib.parse.quote(text))
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = json.loads(r.read().decode("utf-8"))
    return "".join(part[0] for part in data[0] if part and part[0])


def _retry(fn, tries=4):
    for i in range(tries):
        try:
            return fn()
        except Exception:
            if i == tries - 1:
                return None
            time.sleep(2 * (i + 1))


def translate_lines(lines, target, progress, stop, log, translator=_google):
    """Traduz em blocos (uma fala por linha) mantendo a correspondencia com o tempo."""
    out = list(lines)
    chunks, cur, size = [], [], 0
    for i, line in enumerate(lines):
        line = " ".join(line.split())
        if cur and size + len(line) + 1 > 1500:
            chunks.append(cur)
            cur, size = [], 0
        cur.append((i, line))
        size += len(line) + 1
    if cur:
        chunks.append(cur)

    failed = 0
    for ci, ch in enumerate(chunks):
        if stop.is_set():
            raise Cancelled()
        joined = "\n".join(l for _, l in ch)
        res = _retry(lambda: translator(joined, target))
        parts = res.strip("\n").split("\n") if res else []
        if len(parts) != len(ch):
            parts = []
            for _, l in ch:
                if stop.is_set():
                    raise Cancelled()
                t = _retry(lambda l=l: translator(l, target))
                if t is None:
                    failed += 1
                parts.append(t if t else l)
        for (i, _), p in zip(ch, parts):
            out[i] = p.strip()
        progress((ci + 1) / len(chunks))
    if failed:
        log(f"  Aviso: {failed} fala(s) não foram traduzidas (sem internet?) e ficaram no original.")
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


def run_ffmpeg(args, duration, progress, stop, cwd=None):
    cmd = [get_ffmpeg(), "-y", "-hide_banner", "-loglevel", "error",
           "-nostats", "-progress", "pipe:1"] + args
    p = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         text=True, encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
    err = []
    t = threading.Thread(target=lambda: err.extend(p.stderr.readlines()), daemon=True)
    t.start()
    for line in p.stdout:
        if stop.is_set():
            p.kill()
            raise Cancelled()
        if line.startswith(("out_time_us=", "out_time_ms=")) and duration:
            try:
                progress(min(int(line.split("=")[1]) / 1e6 / duration, 1))
            except ValueError:
                pass
    p.wait()
    t.join(timeout=5)
    if p.returncode != 0:
        raise RuntimeError("FFmpeg falhou:\n" + "".join(err[-15:]))


def burn_subtitles(video, srt, out, lang, font_size, progress, stop):
    font = FONT_BY_LANG.get((lang or "").split("-")[0], "Arial")
    style = (f"FontName={font},FontSize={font_size},PrimaryColour=&H00FFFFFF,"
             "OutlineColour=&H00000000,BorderStyle=1,Outline=2,Shadow=0,MarginV=18")
    tmp = tempfile.mkdtemp(prefix="legendador_")
    try:
        # Copia com nome simples: evita problemas de caminho do Windows no filtro do FFmpeg
        shutil.copy(srt, os.path.join(tmp, "legenda.srt"))
        run_ffmpeg(["-i", os.path.abspath(video),
                    "-vf", f"subtitles=legenda.srt:charenc=UTF-8:force_style='{style}'",
                    "-map", "0:v:0", "-map", "0:a?",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
                    os.path.abspath(out)],
                   probe_duration(video), progress, stop, cwd=tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def mux_subtitles(video, srt, out, lang, lang_name, progress, stop):
    iso = ISO3.get((lang or "").split("-")[0], "und")
    run_ffmpeg(["-i", os.path.abspath(video), "-i", os.path.abspath(srt),
                "-map", "0:v", "-map", "0:a?", "-map", "1:0",
                "-c", "copy", "-c:s", "srt",
                "-metadata:s:s:0", f"language={iso}", "-metadata:s:s:0", f"title={lang_name}",
                "-disposition:s:0", "default", os.path.abspath(out)],
               probe_duration(video), progress, stop)


def extract_clip_wav(video, start, end, path):
    """Recorta o audio de um trecho para ouvir no editor."""
    subprocess.run([get_ffmpeg(), "-y", "-hide_banner", "-loglevel", "error",
                    "-ss", f"{max(0, start - 0.2):.3f}", "-t", f"{max(0.3, end - start + 0.4):.3f}",
                    "-i", os.path.abspath(video), "-vn", "-ac", "1", "-ar", "22050", path],
                   check=True, capture_output=True, creationflags=NO_WINDOW)


# ----------------------------------------------------------------- whisper
def load_model(name, log):
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    log(f"Carregando o modelo '{name}' (na primeira vez ele é baixado, pode demorar)...")
    from faster_whisper import WhisperModel
    return WhisperModel(name, device="cpu", compute_type="int8", cpu_threads=os.cpu_count() or 4)


def load_audio_16k(path):
    """Extrai o audio (mono, 16 kHz) com o FFmpeg, no formato que o Whisper usa.
    Evita depender do leitor de audio do faster-whisper, que quebra com versoes novas do PyAV."""
    import numpy as np
    p = subprocess.run([get_ffmpeg(), "-nostdin", "-loglevel", "error", "-i", os.path.abspath(path),
                        "-vn", "-ac", "1", "-ar", "16000", "-f", "f32le", "-"],
                       capture_output=True, creationflags=NO_WINDOW)
    if p.returncode != 0:
        raise RuntimeError("Não consegui ler o áudio do arquivo:\n" + p.stderr.decode("utf-8", "replace")[-800:])
    audio = np.frombuffer(p.stdout, dtype=np.float32)
    if audio.size == 0:
        raise RuntimeError("O arquivo não tem áudio.")
    return audio


def transcribe(model, path, src_lang, progress, stop, log):
    audio = load_audio_16k(path)
    segments, info = model.transcribe(audio, language=src_lang, vad_filter=True, beam_size=5)
    if src_lang is None:
        log(f"  Idioma detectado: {info.language} ({info.language_probability:.0%} de certeza)")
    cues = []
    for seg in segments:
        if stop.is_set():
            raise Cancelled()
        text = seg.text.strip()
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
        self._tmpdir = tempfile.mkdtemp(prefix="legendador_audio_")
        self._play_n = 0
        self.protocol("WM_DELETE_WINDOW", self.cancel)
        self._build()
        self.refresh(0)
        self.transient(master)
        self.grab_set()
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
            ttk.Button(ed, text="Traduzir de novo", command=self.retranslate).grid(
                row=row, column=2, sticky="n", padx=(6, 0))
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
        if not self.commit():
            self._loading = True
            self.tv.selection_set(str(self.cur))
            self._loading = False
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
        c["text"] = self.txt.get("1.0", "end-1c").strip()
        if self.orig_txt:
            c["orig"] = self.orig_txt.get("1.0", "end-1c").strip()
        self.tv.item(str(self.cur), values=self._row_values(self.cur))
        return True

    # --- operacoes
    def merge_next(self):
        if self.cur is None or not self.commit():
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
        if self.cur is None or not self.commit():
            return
        i = self.cur
        c = self.cues[i]
        t1, t2 = split_text_half(c["text"])
        if not t2:
            return
        mid = c["start"] + (c["end"] - c["start"]) * len(t1) / max(1, len(t1) + len(t2))
        o1 = o2 = None
        if c.get("orig"):
            o1, o2 = split_text_half(c["orig"])
        self.cues[i:i + 1] = [{"start": c["start"], "end": mid, "text": t1, "orig": o1},
                              {"start": mid, "end": c["end"], "text": t2, "orig": o2}]
        self.refresh(i)

    def insert_after(self):
        if self.cues and (self.cur is None or not self.commit()):
            return
        if not self.cues:
            self.cues.append({"start": 0.0, "end": 2.0, "text": "", "orig": "" if self.translated else None})
            self.refresh(0)
        else:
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
        if not (self.orig_txt and self.target):
            return
        src = self.orig_txt.get("1.0", "end-1c").strip()
        if not src:
            return
        self.config(cursor="watch")
        self.update_idletasks()
        try:
            t = _google(" ".join(src.split()), self.target)
            self.txt.delete("1.0", "end")
            self.txt.insert("1.0", t.strip())
        except Exception as e:
            messagebox.showerror(APP, f"Não consegui traduzir agora (internet?).\n{e}", parent=self)
        finally:
            self.config(cursor="")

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
        shutil.rmtree(self._tmpdir, ignore_errors=True)
        self.on_done(result)

    def finish(self):
        if not self.commit():
            return
        cues = [c for c in self.cues if (c.get("text") or "").strip()]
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
        self.minsize(660, 600)
        self.files = []
        self.last_output_dir = None
        self.msgs = queue.Queue()
        self.stop = threading.Event()
        self.worker = None
        self._loaded = None
        self._build()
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
        self.model_var = self._combo(f, 3, "Precisão:", MODELS)
        self.out_var = self._combo(f, 4, "Resultado:", OUTPUTS)
        self.size_var = self._combo(f, 5, "Tamanho da letra:", FONT_SIZES)

        self.review_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(f, text="Abrir o editor para revisar a legenda antes de salvar",
                        variable=self.review_var).grid(row=6, column=0, columnspan=3, sticky="w", pady=(8, 4))

        bar = ttk.Frame(f)
        bar.grid(row=7, column=0, columnspan=3, sticky="ew", pady=(8, 4))
        self.start_btn = ttk.Button(bar, text="Iniciar", command=self.start)
        self.start_btn.pack(side="left")
        self.cancel_btn = ttk.Button(bar, text="Cancelar", command=self.cancel, state="disabled")
        self.cancel_btn.pack(side="left", padx=6)
        self.open_btn = ttk.Button(bar, text="Abrir pasta do resultado", command=self.open_folder,
                                   state="disabled")
        self.open_btn.pack(side="right")

        bar2 = ttk.Frame(f)
        bar2.grid(row=8, column=0, columnspan=3, sticky="ew", pady=(2, 4))
        self.existing_btn = ttk.Button(bar2, text="Usar uma legenda .srt que já tenho...",
                                       command=self.start_existing)
        self.existing_btn.pack(side="left")
        ttk.Label(bar2, text="(pula a transcrição e a tradução)", foreground="#666").pack(side="left", padx=6)

        self.stage_var = tk.StringVar(value="Pronto.")
        ttk.Label(f, textvariable=self.stage_var).grid(row=9, column=0, columnspan=3, sticky="w", pady=(6, 2))
        self.pbar = ttk.Progressbar(f, maximum=100)
        self.pbar.grid(row=10, column=0, columnspan=3, sticky="ew")

        self.log_box = tk.Text(f, height=10, wrap="word", state="disabled", font=("Consolas", 9))
        self.log_box.grid(row=11, column=0, columnspan=3, sticky="nsew", pady=(10, 0))
        f.rowconfigure(11, weight=1)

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
            self.files = list(files)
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
        ev.wait()
        return ans.get("cues")

    def _poll(self):
        try:
            while True:
                kind, data = self.msgs.get_nowait()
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
                    Editor(self, cues, video, translated, target, done)
                elif kind == "done":
                    self.start_btn.config(state="normal")
                    self.existing_btn.config(state="normal")
                    self.cancel_btn.config(state="disabled")
                    if self.last_output_dir:
                        self.open_btn.config(state="normal")
                    if data:
                        messagebox.showinfo(APP, data)
        except queue.Empty:
            pass
        self.after(100, self._poll)

    # --- trabalho
    def _run(self, job, *args):
        final = None
        try:
            self.stage("Preparando...")
            job(*args)
            final = "Concluído! Clique em 'Abrir pasta do resultado' para ver os arquivos."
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
        if self._loaded is None or self._loaded[0] != name:
            self._loaded = (name, load_model(name, self.log))
        return self._loaded[1]

    def _job_transcribe(self, files, cfg):
        for n, video in enumerate(files, 1):
            tag = f"[{n}/{len(files)}] " if len(files) > 1 else ""
            self.log(f"\n{tag}{os.path.basename(video)}")
            self._process(video, cfg, tag)

    def _process(self, video, cfg, tag):
        base, _ = os.path.splitext(video)
        self.last_output_dir = os.path.dirname(os.path.abspath(video))

        model = self._model(cfg["model"])
        self.stage(f"{tag}Etapa 1: transcrevendo o áudio...")
        cues, spoken = transcribe(model, video, cfg["src"], self.progress, self.stop, self.log)
        if not cues:
            self.log("  Nenhuma fala encontrada neste arquivo.")
            return
        orig_srt = f"{base}.{spoken}.srt"
        write_srt(cues, orig_srt, key="orig")
        self.log(f"  Transcrição salva: {os.path.basename(orig_srt)}")

        tgt = cfg["tgt"]
        translated = bool(tgt and tgt.split("-")[0] != spoken)
        if translated:
            self.stage(f"{tag}Etapa 2: traduzindo...")
            texts = translate_lines([c["orig"] for c in cues], tgt, self.progress, self.stop, self.log)
            for c, t in zip(cues, texts):
                c["text"] = t
            srt = f"{base}.{tgt}.srt"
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
                self.log("  Parado no editor, como pedido. Os arquivos .srt sem a revisão ficaram salvos.")
                return
            cues = edited
            if translated:
                write_srt(cues, orig_srt, key="orig")
            self.log("  Revisão aplicada.")
        write_srt(cues, srt)
        if translated:
            self.log(f"  Tradução salva: {os.path.basename(srt)}")
        elif cfg["review"]:
            self.log(f"  Legenda revisada salva: {os.path.basename(srt)}")

        self._render(video, srt, cfg, lang, lang_name, tag)

    def _job_existing(self, video, srt_in, cfg):
        self.log(os.path.basename(srt_in))
        cues = parse_srt(srt_in)
        if not cues:
            raise RuntimeError("Não encontrei falas nesse arquivo .srt.")
        self.log(f"  {len(cues)} falas lidas.")
        srt = srt_in
        if cfg["review"]:
            edited = self.ask_edit(cues, video, False, None)
            if edited is None:
                self.log("  Parado no editor, como pedido. Nada foi alterado.")
                return
            srt = os.path.splitext(srt_in)[0] + "_editado.srt"
            write_srt(edited, srt)
            cues = edited
            self.log(f"  Legenda revisada salva: {os.path.basename(srt)}")
        self.last_output_dir = os.path.dirname(os.path.abspath(video or srt))
        if not video:
            return
        lang = cfg["tgt"]
        if lang is None:
            lang = "zh" if is_cjk(" ".join(c["text"] for c in cues)) else None
        self._render(video, srt, cfg, lang, cfg["tgt_name"] if cfg["tgt"] else "Legenda", "")

    def _render(self, video, srt, cfg, lang, lang_name, tag):
        if cfg["out"] == "srt":
            return
        base, _ = os.path.splitext(video)
        if cfg["out"] == "burn":
            out = f"{base}_legendado.mp4"
            self.stage(f"{tag}Etapa 3: gravando a legenda no vídeo...")
            burn_subtitles(video, srt, out, lang, cfg["size"], self.progress, self.stop)
        else:
            out = f"{base}_legendado.mkv"
            self.stage(f"{tag}Etapa 3: adicionando a faixa de legenda...")
            mux_subtitles(video, srt, out, lang, lang_name, self.progress, self.stop)
        self.log(f"  Vídeo pronto: {os.path.basename(out)}")


# ----------------------------------------------------------------- autoteste
def _gray_frame(video, t, w=640, h=360):
    out = subprocess.run([get_ffmpeg(), "-loglevel", "error", "-ss", f"{t:.2f}", "-i", video,
                          "-frames:v", "1", "-vf", f"scale={w}:{h}", "-f", "rawvideo", "-pix_fmt", "gray", "-"],
                         capture_output=True, check=True, creationflags=NO_WINDOW).stdout
    return out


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
        subprocess.run([ff, "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                        "testsrc2=size=640x360:rate=25:duration=60", *audio, "-shortest",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", video],
                       check=True, creationflags=NO_WINDOW)
        rep("OK", f"vídeo de teste criado ({probe_duration(video):.1f} s)")

        cues = []
        if speech:
            model = load_model("tiny", nop)
            cues, lang = transcribe(model, video, None, nop, stop, nop)
            rep("OK" if cues else "FALHA", f"transcrição [{lang}]: " + " | ".join(c["orig"] for c in cues))
            if cues:
                try:
                    texts = [_google(c["orig"], "pt") for c in cues]
                    for c, t in zip(cues, texts):
                        c["text"] = t
                    rep("OK", "tradução para pt: " + " | ".join(texts))
                except Exception as e:
                    rep("AVISO", f"tradução indisponível nesta máquina: {e}")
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
