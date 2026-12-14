#!/usr/bin/env python3
"""
Veo Watermark Remover & Transcriber — Interfaz gráfica
------------------------------------------------------
Dos herramientas:
  1. Quitar la marca de agua "Veo" de un video.
  2. Transcribir un video usando Whisper local (JSON + TXT + SRT).

Requisitos: FFmpeg en el sistema y `pip install openai-whisper`.
"""

import json
import re
import subprocess
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk


# ----------------------------------------------------------------------
# Watermark
# ----------------------------------------------------------------------

# Watermark "Veo" en la esquina inferior derecha.
# Proporciones medidas sobre un export real de Veo a 854×480
# (x=790, y=440, w=62, h=28) y aplicadas a cualquier resolución.
WATERMARK_REL = {
    "x": 790 / 854,
    "y": 440 / 480,
    "w": 62 / 854,
    "h": 28 / 480,
}

# Orden importa: "Auto-detectar" primero como default.
RESOLUTIONS: dict[str, tuple[int, int] | None] = {
    "Auto-detectar": None,
    "4K (3840×2160)": (3840, 2160),
    "1440p (2560×1440)": (2560, 1440),
    "1080p (1920×1080)": (1920, 1080),
    "720p (1280×720)": (1280, 720),
    "480p (854×480)": (854, 480),
    "360p (640×360)": (640, 360),
}


# ----------------------------------------------------------------------
# Whisper
# ----------------------------------------------------------------------

WHISPER_MODELS = ["tiny", "base", "small", "medium", "large-v3"]
DEFAULT_WHISPER_MODEL = "small"

LANGUAGES: dict[str, str | None] = {
    "Auto-detectar": None,
    "Español": "es",
    "Inglés": "en",
    "Portugués": "pt",
    "Italiano": "it",
    "Francés": "fr",
    "Alemán": "de",
}

# Cache global: cargar el modelo es caro, lo reutilizamos entre transcripciones.
_WHISPER_MODEL_CACHE: dict[str, object] = {}


# ----------------------------------------------------------------------
# Ventana
# ----------------------------------------------------------------------

WINDOW_TITLE = "Veo Toolkit"
WINDOW_WIDTH = 620
WINDOW_HEIGHT = 460


# ----------------------------------------------------------------------
# Helpers ffmpeg
# ----------------------------------------------------------------------


def check_ffmpeg() -> bool:
    try:
        result = subprocess.run(["ffmpeg", "-version"], capture_output=True)
        return result.returncode == 0
    except FileNotFoundError:
        return False


def get_duration_seconds(input_path: str) -> float:
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                input_path,
            ],
            capture_output=True, text=True,
        )
        return float(result.stdout.strip())
    except Exception:
        return 0.0


def get_video_dimensions(path: str) -> tuple[int, int] | None:
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-select_streams", "v:0",
                "-show_entries", "stream=width,height",
                "-of", "csv=p=0",
                path,
            ],
            capture_output=True, text=True,
        )
        parts = result.stdout.strip().split(",")
        return int(parts[0]), int(parts[1])
    except Exception:
        return None


def parse_time_seconds(line: str) -> float | None:
    match = re.search(r"time=(\d+):(\d+):(\d+\.\d+)", line)
    if match:
        h, m, s = match.groups()
        return int(h) * 3600 + int(m) * 60 + float(s)
    return None


def build_delogo_filter(width: int, height: int) -> str:
    x = max(int(width * WATERMARK_REL["x"]), 1)
    y = max(int(height * WATERMARK_REL["y"]), 1)
    w = max(int(width * WATERMARK_REL["w"]), 4)
    h = max(int(height * WATERMARK_REL["h"]), 4)
    if x + w >= width:
        w = width - x - 1
    if y + h >= height:
        h = height - y - 1
    return f"delogo=x={x}:y={y}:w={w}:h={h}:show=0"


# ----------------------------------------------------------------------
# Transcripción: formato de salida
# ----------------------------------------------------------------------


def format_timestamp_srt(seconds: float) -> str:
    ms = int(round(seconds * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def whisper_result_to_json(result: dict, video_path: str, model_name: str) -> dict:
    """Estructura plana, optimizada para pegarle a un LLM como contexto."""
    segments_out = []
    for seg in result.get("segments", []):
        segments_out.append({
            "id": seg.get("id"),
            "start": round(float(seg.get("start", 0.0)), 2),
            "end": round(float(seg.get("end", 0.0)), 2),
            "text": (seg.get("text") or "").strip(),
        })
    return {
        "video": Path(video_path).name,
        "model": model_name,
        "language": result.get("language"),
        "duration": round(get_duration_seconds(video_path), 2),
        "text": (result.get("text") or "").strip(),
        "segments": segments_out,
    }


def whisper_result_to_srt(result: dict) -> str:
    lines = []
    for i, seg in enumerate(result.get("segments", []), start=1):
        start = format_timestamp_srt(float(seg.get("start", 0.0)))
        end = format_timestamp_srt(float(seg.get("end", 0.0)))
        text = (seg.get("text") or "").strip()
        lines.append(f"{i}\n{start} --> {end}\n{text}\n")
    return "\n".join(lines)


# ----------------------------------------------------------------------
# Tab 1: Quitar marca de agua
# ----------------------------------------------------------------------


class WatermarkTab(ttk.Frame):
    def __init__(self, master):
        super().__init__(master, padding=12)
        self.input_var = tk.StringVar()
        self.output_var = tk.StringVar()
        self.resolution_var = tk.StringVar(value=next(iter(RESOLUTIONS.keys())))
        self.progress_var = tk.DoubleVar(value=0)
        self.status_var = tk.StringVar(value="")
        self._build()

    def _build(self):
        ttk.Label(self, text="Video de entrada:").pack(anchor="w")
        row_in = ttk.Frame(self)
        row_in.pack(fill="x", pady=(0, 8))
        ttk.Entry(row_in, textvariable=self.input_var, state="readonly").pack(side="left", fill="x", expand=True)
        ttk.Button(row_in, text="Elegir", width=8, command=self._choose_input).pack(side="left", padx=(6, 0))

        ttk.Label(self, text="Guardar como:").pack(anchor="w")
        row_out = ttk.Frame(self)
        row_out.pack(fill="x", pady=(0, 8))
        ttk.Entry(row_out, textvariable=self.output_var, state="readonly").pack(side="left", fill="x", expand=True)
        ttk.Button(row_out, text="Elegir", width=8, command=self._choose_output).pack(side="left", padx=(6, 0))

        ttk.Label(self, text="Resolución del video:").pack(anchor="w")
        ttk.Combobox(
            self,
            textvariable=self.resolution_var,
            values=list(RESOLUTIONS.keys()),
            state="readonly",
        ).pack(fill="x", pady=(0, 12))

        self.progress_bar = ttk.Progressbar(self, variable=self.progress_var, maximum=100)
        self.progress_bar.pack(fill="x")
        ttk.Label(self, textvariable=self.status_var, foreground="#666").pack(anchor="w", pady=(2, 10))

        self.run_button = ttk.Button(self, text="Quitar marca de agua", command=self._start)
        self.run_button.pack(pady=(4, 0))

    def _choose_input(self):
        path = filedialog.askopenfilename(
            title="Elige el video de entrada",
            filetypes=[("Videos MP4", "*.mp4"), ("Todos los archivos", "*.*")],
        )
        if not path:
            return
        self.input_var.set(path)
        if not self.output_var.get():
            p = Path(path)
            self.output_var.set(str(p.parent / f"{p.stem}_sin_marca{p.suffix}"))

    def _choose_output(self):
        initial = self.output_var.get() or self.input_var.get() or ""
        p = Path(initial) if initial else Path.home()
        path = filedialog.asksaveasfilename(
            title="Guardar video procesado",
            initialdir=str(p.parent),
            initialfile=p.name if initial else "video_sin_marca.mp4",
            defaultextension=".mp4",
            filetypes=[("Videos MP4", "*.mp4")],
        )
        if path:
            self.output_var.set(path)

    def _resolve_dimensions(self, input_path: str) -> tuple[int, int] | None:
        preset = RESOLUTIONS.get(self.resolution_var.get())
        if preset is not None:
            return preset
        return get_video_dimensions(input_path)

    def _start(self):
        input_path = self.input_var.get().strip()
        output_path = self.output_var.get().strip()

        if not input_path:
            messagebox.showerror("Error", "Por favor elige un video de entrada.")
            return
        if not Path(input_path).exists():
            messagebox.showerror("Error", "No se encontró el archivo seleccionado.")
            return
        if not output_path:
            messagebox.showerror("Error", "Por favor elige dónde guardar el resultado.")
            return
        if not check_ffmpeg():
            messagebox.showerror(
                "FFmpeg no encontrado",
                "FFmpeg no está instalado.\n\nMac:     brew install ffmpeg\nWindows: winget install ffmpeg",
            )
            return

        self.run_button.config(state="disabled")
        self.progress_var.set(0)
        self.status_var.set("Iniciando...")
        threading.Thread(target=self._run, args=(input_path, output_path), daemon=True).start()

    def _run(self, input_path: str, output_path: str):
        duration = get_duration_seconds(input_path)
        dims = self._resolve_dimensions(input_path)
        if dims is None:
            self.after(0, self._on_finish, False, output_path, "No se pudo leer la resolución. Elegí una del menú.")
            return
        delogo = build_delogo_filter(*dims)

        cmd = [
            "ffmpeg", "-y", "-i", input_path,
            "-vf", delogo,
            "-c:v", "libx264", "-preset", "fast", "-crf", "18",
            "-c:a", "copy",
            output_path,
        ]

        stderr_tail: list[str] = []
        try:
            process = subprocess.Popen(cmd, stderr=subprocess.PIPE, stdout=subprocess.DEVNULL, text=True, bufsize=1)
            for line in process.stderr:
                stderr_tail.append(line.rstrip())
                if len(stderr_tail) > 40:
                    stderr_tail.pop(0)
                elapsed = parse_time_seconds(line)
                if elapsed is not None and duration > 0:
                    pct = min(elapsed / duration * 100, 99)
                    remaining = max(duration - elapsed, 0)
                    self.after(0, self._update_progress, pct, remaining)
            process.wait()
            success = process.returncode == 0
            error_detail = None if success else "\n".join(stderr_tail[-12:])
        except Exception as exc:
            success = False
            error_detail = str(exc)

        self.after(0, self._on_finish, success, output_path, error_detail)

    def _update_progress(self, pct: float, remaining_secs: float):
        self.progress_var.set(pct)
        mins, secs = divmod(int(remaining_secs), 60)
        if mins > 0:
            self.status_var.set(f"Procesando... (~{mins} min {secs} s restantes)")
        else:
            self.status_var.set(f"Procesando... (~{secs} s restantes)")

    def _on_finish(self, success: bool, output_path: str, error_detail: str | None = None):
        self.run_button.config(state="normal")
        if success:
            self.progress_var.set(100)
            self.status_var.set("Listo.")
            messagebox.showinfo("Completado", f"Video guardado en:\n{output_path}")
        else:
            self.progress_var.set(0)
            self.status_var.set("Error al procesar el video.")
            msg = "FFmpeg no pudo procesar el video."
            if error_detail:
                msg += f"\n\nDetalle:\n{error_detail}"
            messagebox.showerror("Error", msg)


# ----------------------------------------------------------------------
# Tab 2: Transcribir video
# ----------------------------------------------------------------------


class TranscribeTab(ttk.Frame):
    def __init__(self, master):
        super().__init__(master, padding=12)
        self.input_var = tk.StringVar()
        self.output_dir_var = tk.StringVar()
        self.language_var = tk.StringVar(value=next(iter(LANGUAGES.keys())))
        self.model_var = tk.StringVar(value=DEFAULT_WHISPER_MODEL)
        self.format_json = tk.BooleanVar(value=True)
        self.format_txt = tk.BooleanVar(value=True)
        self.format_srt = tk.BooleanVar(value=True)
        self.status_var = tk.StringVar(value="")
        self._build()

    def _build(self):
        ttk.Label(self, text="Video a transcribir:").pack(anchor="w")
        row_in = ttk.Frame(self)
        row_in.pack(fill="x", pady=(0, 8))
        ttk.Entry(row_in, textvariable=self.input_var, state="readonly").pack(side="left", fill="x", expand=True)
        ttk.Button(row_in, text="Elegir", width=8, command=self._choose_input).pack(side="left", padx=(6, 0))

        ttk.Label(self, text="Carpeta de salida:").pack(anchor="w")
        row_out = ttk.Frame(self)
        row_out.pack(fill="x", pady=(0, 8))
        ttk.Entry(row_out, textvariable=self.output_dir_var, state="readonly").pack(side="left", fill="x", expand=True)
        ttk.Button(row_out, text="Elegir", width=8, command=self._choose_output_dir).pack(side="left", padx=(6, 0))

        row_opts = ttk.Frame(self)
        row_opts.pack(fill="x", pady=(0, 8))
        col_lang = ttk.Frame(row_opts)
        col_lang.pack(side="left", fill="x", expand=True, padx=(0, 6))
        ttk.Label(col_lang, text="Idioma:").pack(anchor="w")
        ttk.Combobox(col_lang, textvariable=self.language_var, values=list(LANGUAGES.keys()), state="readonly").pack(fill="x")
        col_model = ttk.Frame(row_opts)
        col_model.pack(side="left", fill="x", expand=True, padx=(6, 0))
        ttk.Label(col_model, text="Modelo Whisper:").pack(anchor="w")
        ttk.Combobox(col_model, textvariable=self.model_var, values=WHISPER_MODELS, state="readonly").pack(fill="x")

        ttk.Label(self, text="Formatos de salida:").pack(anchor="w", pady=(4, 0))
        row_formats = ttk.Frame(self)
        row_formats.pack(fill="x", pady=(0, 8))
        ttk.Checkbutton(row_formats, text="JSON (segmentos + timestamps)", variable=self.format_json).pack(side="left")
        ttk.Checkbutton(row_formats, text="TXT", variable=self.format_txt).pack(side="left", padx=(12, 0))
        ttk.Checkbutton(row_formats, text="SRT", variable=self.format_srt).pack(side="left", padx=(12, 0))

        self.progress = ttk.Progressbar(self, mode="indeterminate")
        self.progress.pack(fill="x", pady=(8, 2))
        ttk.Label(self, textvariable=self.status_var, foreground="#666").pack(anchor="w", pady=(0, 8))

        self.run_button = ttk.Button(self, text="Transcribir video", command=self._start)
        self.run_button.pack()

    def _choose_input(self):
        path = filedialog.askopenfilename(
            title="Elige el video a transcribir",
            filetypes=[("Videos", "*.mp4 *.mov *.mkv *.webm *.m4v"), ("Audio", "*.mp3 *.wav *.m4a"), ("Todos", "*.*")],
        )
        if not path:
            return
        self.input_var.set(path)
        if not self.output_dir_var.get():
            self.output_dir_var.set(str(Path(path).parent))

    def _choose_output_dir(self):
        initial = self.output_dir_var.get() or str(Path.home())
        path = filedialog.askdirectory(title="Carpeta donde guardar la transcripción", initialdir=initial)
        if path:
            self.output_dir_var.set(path)

    def _start(self):
        input_path = self.input_var.get().strip()
        output_dir = self.output_dir_var.get().strip()

        if not input_path or not Path(input_path).exists():
            messagebox.showerror("Error", "Elegí un video válido.")
            return
        if not output_dir:
            messagebox.showerror("Error", "Elegí una carpeta de salida.")
            return
        if not (self.format_json.get() or self.format_txt.get() or self.format_srt.get()):
            messagebox.showerror("Error", "Marcá al menos un formato de salida.")
            return

        try:
            import whisper  # noqa: F401
        except ImportError:
            messagebox.showerror(
                "Whisper no encontrado",
                "Whisper no está instalado.\n\nInstalalo con:\n  pip3 install openai-whisper",
            )
            return

        self.run_button.config(state="disabled")
        self.status_var.set("Cargando modelo Whisper (puede tardar la primera vez)...")
        self.progress.start(10)
        threading.Thread(target=self._run, args=(input_path, output_dir), daemon=True).start()

    def _run(self, input_path: str, output_dir: str):
        import whisper

        model_name = self.model_var.get()
        language = LANGUAGES.get(self.language_var.get())
        try:
            if model_name not in _WHISPER_MODEL_CACHE:
                self.after(0, self.status_var.set, f"Cargando modelo '{model_name}'...")
                _WHISPER_MODEL_CACHE[model_name] = whisper.load_model(model_name)
            model = _WHISPER_MODEL_CACHE[model_name]

            self.after(0, self.status_var.set, "Transcribiendo... (puede tardar varios minutos)")
            kwargs = {"verbose": False}
            if language:
                kwargs["language"] = language
            result = model.transcribe(input_path, **kwargs)

            self.after(0, self.status_var.set, "Guardando archivos...")
            stem = Path(input_path).stem
            out = Path(output_dir)
            written: list[Path] = []

            if self.format_json.get():
                p = out / f"{stem}.transcripcion.json"
                data = whisper_result_to_json(result, input_path, model_name)
                p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
                written.append(p)

            if self.format_txt.get():
                p = out / f"{stem}.transcripcion.txt"
                p.write_text((result.get("text") or "").strip() + "\n", encoding="utf-8")
                written.append(p)

            if self.format_srt.get():
                p = out / f"{stem}.transcripcion.srt"
                p.write_text(whisper_result_to_srt(result), encoding="utf-8")
                written.append(p)

            self.after(0, self._on_finish, True, written, None)
        except Exception as exc:
            self.after(0, self._on_finish, False, [], str(exc))

    def _on_finish(self, success: bool, files: list[Path], error_detail: str | None):
        self.progress.stop()
        self.run_button.config(state="normal")
        if success:
            self.status_var.set("Listo.")
            files_str = "\n".join(str(p) for p in files)
            messagebox.showinfo("Transcripción lista", f"Archivos guardados:\n\n{files_str}")
        else:
            self.status_var.set("Error al transcribir.")
            msg = "No se pudo transcribir el video."
            if error_detail:
                msg += f"\n\nDetalle:\n{error_detail}"
            messagebox.showerror("Error", msg)


# ----------------------------------------------------------------------
# App principal
# ----------------------------------------------------------------------


class VeoToolkitApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title(WINDOW_TITLE)
        self.root.geometry(f"{WINDOW_WIDTH}x{WINDOW_HEIGHT}")
        self.root.resizable(False, False)
        self._center_window()

        notebook = ttk.Notebook(root)
        notebook.pack(fill="both", expand=True, padx=8, pady=8)
        notebook.add(WatermarkTab(notebook), text="Quitar marca de agua")
        notebook.add(TranscribeTab(notebook), text="Transcribir video")

    def _center_window(self):
        self.root.update_idletasks()
        x = (self.root.winfo_screenwidth() - WINDOW_WIDTH) // 2
        y = (self.root.winfo_screenheight() - WINDOW_HEIGHT) // 2
        self.root.geometry(f"{WINDOW_WIDTH}x{WINDOW_HEIGHT}+{x}+{y}")


if __name__ == "__main__":
    root = tk.Tk()
    VeoToolkitApp(root)
    root.mainloop()
