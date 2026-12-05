# -*- coding: utf-8 -*-
"""
Legendador - transcreve, traduz e coloca legenda em videos.
Gratuito, sem limite e sem marca d'agua. A transcricao roda no seu PC (Whisper);
a traducao usa o Google Tradutor (precisa de internet).
"""
import os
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


class Cancelled(Exception):
    pass


# ----------------------------------------------------------------- legenda
def fmt_ts(t):
    ms = max(0, int(round(t * 1000)))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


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


def write_srt(cues, path):
    n = 0
    with open(path, "w", encoding="utf-8") as f:
        for s, e, txt in cues:
            for s2, e2, t2 in split_cue(s, e, txt):
                n += 1
                f.write(f"{n}\n{fmt_ts(s2)} --> {fmt_ts(e2)}\n{wrap_two_lines(t2)}\n\n")
    return n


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
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    p = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         text=True, encoding="utf-8", errors="replace", creationflags=flags)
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


# ----------------------------------------------------------------- whisper
def load_model(name, log):
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    log(f"Carregando o modelo '{name}' (na primeira vez ele é baixado, pode demorar)...")
    from faster_whisper import WhisperModel
    return WhisperModel(name, device="cpu", compute_type="int8", cpu_threads=os.cpu_count() or 4)


def transcribe(model, path, src_lang, progress, stop, log):
    segments, info = model.transcribe(path, language=src_lang, vad_filter=True, beam_size=5)
    if src_lang is None:
        log(f"  Idioma detectado: {info.language} ({info.language_probability:.0%} de certeza)")
    cues = []
    for seg in segments:
        if stop.is_set():
            raise Cancelled()
        text = seg.text.strip()
        if text:
            cues.append((seg.start, seg.end, text))
        if info.duration:
            progress(min(seg.end / info.duration, 1))
    return cues, info.language


# ----------------------------------------------------------------- interface
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(APP)
        self.minsize(640, 560)
        self.files = []
        self.last_output_dir = None
        self.msgs = queue.Queue()
        self.stop = threading.Event()
        self.worker = None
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
        ttk.Checkbutton(f, text="Abrir a legenda no Bloco de Notas para eu revisar antes de gravar no vídeo",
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

        self.stage_var = tk.StringVar(value="Pronto.")
        ttk.Label(f, textvariable=self.stage_var).grid(row=8, column=0, columnspan=3, sticky="w", pady=(6, 2))
        self.pbar = ttk.Progressbar(f, maximum=100)
        self.pbar.grid(row=9, column=0, columnspan=3, sticky="ew")

        self.log_box = tk.Text(f, height=12, wrap="word", state="disabled", font=("Consolas", 9))
        self.log_box.grid(row=10, column=0, columnspan=3, sticky="nsew", pady=(10, 0))
        f.rowconfigure(10, weight=1)

    @staticmethod
    def _value(var, options):
        return dict(options)[var.get()]

    # --- acoes
    def pick(self):
        files = filedialog.askopenfilenames(title="Escolha o(s) vídeo(s)", filetypes=VIDEO_TYPES)
        if files:
            self.files = list(files)
            self.file_var.set(self.files[0] if len(self.files) == 1
                              else f"{len(self.files)} arquivos escolhidos")

    def start(self):
        if not self.files:
            messagebox.showwarning(APP, "Escolha pelo menos um vídeo primeiro.")
            return
        cfg = {
            "src": self._value(self.src_var, SRC_LANGS),
            "tgt": self._value(self.tgt_var, TGT_LANGS),
            "tgt_name": self.tgt_var.get(),
            "model": self._value(self.model_var, MODELS),
            "out": self._value(self.out_var, OUTPUTS),
            "size": self._value(self.size_var, FONT_SIZES),
            "review": self.review_var.get(),
        }
        self.stop.clear()
        self.start_btn.config(state="disabled")
        self.cancel_btn.config(state="normal")
        self.open_btn.config(state="disabled")
        self.log_box.config(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.config(state="disabled")
        self.worker = threading.Thread(target=self._run, args=(list(self.files), cfg), daemon=True)
        self.worker.start()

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

    def ask_review(self, srt_path):
        ev, ans = threading.Event(), {}
        self.msgs.put(("review", (srt_path, ev, ans)))
        ev.wait()
        return ans.get("ok", False)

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
                elif kind == "review":
                    path, ev, ans = data
                    try:
                        subprocess.Popen(["notepad.exe", path])
                    except Exception:
                        pass
                    ans["ok"] = messagebox.askokcancel(
                        APP, "A legenda foi aberta no Bloco de Notas.\n\n"
                             "Corrija o que quiser, salve (Ctrl+S) e feche.\n"
                             "Depois clique OK para gravar no vídeo, ou Cancelar para parar aqui.")
                    ev.set()
                elif kind == "done":
                    self.start_btn.config(state="normal")
                    self.cancel_btn.config(state="disabled")
                    if self.last_output_dir:
                        self.open_btn.config(state="normal")
                    if data:
                        messagebox.showinfo(APP, data)
        except queue.Empty:
            pass
        self.after(100, self._poll)

    # --- trabalho
    def _run(self, files, cfg):
        final = None
        try:
            self.stage("Preparando...")
            for n, video in enumerate(files, 1):
                tag = f"[{n}/{len(files)}] " if len(files) > 1 else ""
                self.log(f"\n{tag}{os.path.basename(video)}")
                self._process(video, cfg, tag)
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

    def _process(self, video, cfg, tag):
        base, _ = os.path.splitext(video)
        self.last_output_dir = os.path.dirname(os.path.abspath(video))

        model = self._model(cfg)
        self.stage(f"{tag}Etapa 1: transcrevendo o áudio...")
        cues, spoken = transcribe(model, video, cfg["src"], self.progress, self.stop, self.log)
        if not cues:
            self.log("  Nenhuma fala encontrada neste arquivo.")
            return
        orig_srt = f"{base}.{spoken}.srt"
        write_srt(cues, orig_srt)
        self.log(f"  Transcrição salva: {os.path.basename(orig_srt)}")

        tgt = cfg["tgt"]
        if tgt and tgt.split("-")[0] != spoken:
            self.stage(f"{tag}Etapa 2: traduzindo...")
            texts = translate_lines([c[2] for c in cues], tgt, self.progress, self.stop, self.log)
            cues = [(s, e, t) for (s, e, _), t in zip(cues, texts)]
            srt = f"{base}.{tgt}.srt"
            write_srt(cues, srt)
            self.log(f"  Tradução salva: {os.path.basename(srt)}")
            lang, lang_name = tgt, cfg["tgt_name"]
        else:
            if tgt:
                self.log("  O vídeo já está no idioma escolhido; sem tradução.")
            srt, lang, lang_name = orig_srt, spoken, dict((v, k) for k, v in SRC_LANGS).get(spoken, spoken)

        if cfg["out"] == "srt":
            return
        if cfg["review"] and not self.ask_review(srt):
            self.log("  Parado antes de gravar, como pedido. Os arquivos .srt ficaram salvos.")
            return

        if cfg["out"] == "burn":
            out = f"{base}_legendado.mp4"
            self.stage(f"{tag}Etapa 3: gravando a legenda no vídeo...")
            burn_subtitles(video, srt, out, lang, cfg["size"], self.progress, self.stop)
        else:
            out = f"{base}_legendado.mkv"
            self.stage(f"{tag}Etapa 3: adicionando a faixa de legenda...")
            mux_subtitles(video, srt, out, lang, lang_name, self.progress, self.stop)
        self.log(f"  Vídeo pronto: {os.path.basename(out)}")

    def _model(self, cfg):
        if getattr(self, "_loaded", None) is None or self._loaded[0] != cfg["model"]:
            self._loaded = (cfg["model"], load_model(cfg["model"], self.log))
        return self._loaded[1]


def main():
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    App().mainloop()


if __name__ == "__main__":
    main()
