"""AI Upscale tab: lightweight Real-ESRGAN (compact) upscaling of old / low-res videos to HD 720p or Full HD 1080p.

Pipeline (fully streamed, no temporary PNG frames on disk):
    ffmpeg decode -> raw RGB frames -> CUDA fp16 AI model (x4) -> GPU resize to target -> ffmpeg NVENC/x265 encode
Audio, subtitles and attachments are copied from the source file.
"""

import importlib.util
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import urllib.request
import zipfile
from datetime import datetime
from tkinter import messagebox, ttk

from modules.config import even, unique_output_path
from modules.media_probe import ffprobe_json, parse_fps, supports_nvenc

os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
os.environ.setdefault("HF_HUB_DISABLE_IMPLICIT_TOKEN", "1")
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")


def _ensure_packages():
    """Install missing lightweight dependencies (torch must be installed manually with CUDA support)."""
    for mod, pkg in (("numpy", "numpy"), ("spandrel", "spandrel"), ("huggingface_hub", "huggingface_hub")):
        if importlib.util.find_spec(mod) is None:
            try:
                subprocess.check_call([sys.executable, "-m", "pip", "install", pkg])
            except Exception:
                pass


_ensure_packages()

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LOCAL_MODEL_DIR = os.path.join(ROOT_DIR, "models")

# Small, fast Real-ESRGAN "compact" models (a few MB, run in ~0.3-1 GB VRAM)
MODELS = {
    "Real video - realesr-general-x4v3 (recommended, ~5 MB)": ("jhj0517/realesr-general-x4v3", "realesr-general-x4v3.pth"),
    "Anime / cartoon - realesr-animevideov3 (fastest, ~2.5 MB)": ("leonelhs/realesrgan", "realesr-animevideov3.pth"),
    "Anime / cartoon - 2x_AnimeJaNai_HD_V3_Compact (better detail, fast, ~5 MB, 2x)": (
        "https://github.com/the-database/mpv-upscale-2x_animejanai/releases/download/3.0.0/2x_AnimeJaNai_HD_V3_ModelsOnly.zip",
        "2x_AnimeJaNai_HD_V3_ModelsOnly/2x_AnimeJaNai_HD_V3_Compact.pth",
    ),
    "Live action - 2xLiveActionV1 SPAN (old DVD/TV footage, fast, ~2 MB, 2x)": ("MonsterMMORPG/BestImageUpscalers", "2xLiveActionV1_SPAN_490000.pth"),
    "Live action - 4x-UltraSharpV2 Lite (sharper detail, slower, 4x)": ("Kim2091/UltraSharpV2", "4x-UltraSharpV2_Lite.safetensors"),
}
TARGETS = {"Full HD 1080p": 1080, "HD 720p": 720}
# Pause after each GPU batch = compute_time * factor  ->  keeps average GPU load below 100 %
LOAD_LIMITS = {"Eco (~50 % GPU)": 1.0, "Balanced (~75 % GPU)": 0.33, "Max speed (100 % GPU)": 0.0}
DEINTERLACE_MODES = ("Auto", "Always", "Never")
MKV_COPY_AUDIO = {"aac", "mp3", "mp2", "ac3", "eac3", "dts", "truehd", "flac", "opus", "vorbis",
                  "pcm_s16le", "pcm_s24le", "pcm_s32le", "pcm_f32le", "pcm_u8", "alac"}
MKV_COPY_SUBS = {"subrip", "ass", "ssa", "hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "webvtt"}
TEXT_SUBS = {"mov_text", "text", "srt"}
PRIORITY_FLAGS = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)

_model_cache = {"path": None, "model": None, "scale": 4, "half": False}


# ---------------------------------------------------------------- model handling
def list_model_choices():
    choices = list(MODELS)
    builtin_names = {os.path.basename(v[1]) for v in MODELS.values()}
    if os.path.isdir(LOCAL_MODEL_DIR):
        for f in sorted(os.listdir(LOCAL_MODEL_DIR)):
            if f.lower().endswith((".pth", ".safetensors")) and f not in builtin_names:
                choices.append(f"Local: {f}")
    return choices


def find_cached_model(choice):
    """Return local path of model if available offline, else None (never touches the network)."""
    if choice.startswith("Local: "):
        base = os.path.realpath(LOCAL_MODEL_DIR)
        path = os.path.realpath(os.path.join(base, choice[len("Local: "):]))
        if not path.startswith(base + os.sep) or not os.path.isfile(path):
            raise ValueError("Invalid local model path.")
        return path
    source, filename = MODELS[choice]
    if source.startswith("https://"):
        path = os.path.join(LOCAL_MODEL_DIR, os.path.basename(filename))
        return path if os.path.isfile(path) else None
    from huggingface_hub import hf_hub_download
    try:
        return hf_hub_download(source, filename, local_files_only=True)
    except Exception:
        return None


def download_model(choice):
    """One-time download of the selected model into the local cache or models/ folder."""
    source, filename = MODELS[choice]
    if source.startswith("https://"):
        os.makedirs(LOCAL_MODEL_DIR, exist_ok=True)
        out_path = os.path.join(LOCAL_MODEL_DIR, os.path.basename(filename))
        fd, tmp_zip = tempfile.mkstemp(suffix=".zip")
        os.close(fd)
        try:
            with urllib.request.urlopen(source, timeout=60) as resp, open(tmp_zip, "wb") as f:
                shutil.copyfileobj(resp, f)
            with zipfile.ZipFile(tmp_zip) as zf, zf.open(filename) as src_f, open(out_path, "wb") as dst_f:
                shutil.copyfileobj(src_f, dst_f)
        finally:
            if os.path.exists(tmp_zip):
                os.remove(tmp_zip)
        return out_path
    from huggingface_hub import hf_hub_download
    return hf_hub_download(source, filename)


def get_model(path):
    """Load (or reuse cached) model on CUDA in fp16."""
    import torch
    from spandrel import ModelLoader

    if _model_cache["path"] == path and _model_cache["model"] is not None:
        return _model_cache["model"], _model_cache["scale"], _model_cache["half"]
    release_model()
    if not torch.cuda.is_available():
        raise RuntimeError("CUDA GPU not available - AI upscale requires an NVIDIA GPU with CUDA PyTorch.")
    torch.backends.cudnn.benchmark = True
    desc = ModelLoader(device=torch.device("cuda")).load_from_file(path)
    if getattr(desc, "purpose", "SR") != "SR" or int(getattr(desc, "scale", 1)) < 2:
        raise RuntimeError("Selected model is not a super-resolution (upscale) model.")
    model = desc.model.eval()
    half = bool(getattr(desc, "supports_half", True))
    model = model.half() if half else model.float()
    model = model.to(memory_format=torch.channels_last)
    _model_cache.update(path=path, model=model, scale=int(desc.scale), half=half)
    return model, int(desc.scale), half


def release_model():
    _model_cache.update(path=None, model=None)
    try:
        import gc

        import torch
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:
        pass


# ---------------------------------------------------------------- probing & sizing
def probe_video(path):
    data = ffprobe_json(path)
    streams = data.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not v:
        raise RuntimeError("Video stream not found")
    rate = v.get("r_frame_rate") or "0/1"
    if not re.fullmatch(r"\d+(/\d+)?", rate) or parse_fps(rate) <= 0 or parse_fps(rate) > 240:
        rate = v.get("avg_frame_rate") or "25/1"
        if not re.fullmatch(r"\d+(/\d+)?", rate) or parse_fps(rate) <= 0:
            rate = "25/1"
    sar = 1.0
    m = re.fullmatch(r"(\d+):(\d+)", str(v.get("sample_aspect_ratio", "1:1")))
    if m and int(m.group(1)) > 0 and int(m.group(2)) > 0:
        sar = int(m.group(1)) / int(m.group(2))
    duration = float(v.get("duration") or data.get("format", {}).get("duration") or 0)
    return {
        "width": int(v.get("width") or 0),
        "height": int(v.get("height") or 0),
        "sar": sar,
        "rate": rate,
        "fps": parse_fps(rate),
        "duration": duration,
        "interlaced": str(v.get("field_order", "progressive")).lower() in ("tt", "bb", "tb", "bt"),
        "audio": [s for s in streams if s.get("codec_type") == "audio"],
        "subs": [s for s in streams if s.get("codec_type") == "subtitle"],
    }


def output_size(width, height, sar, target_h):
    """Square-pixel output size with correct display aspect, limited to 1280x720 / 1920x1080 box."""
    dar = (width * sar) / max(1, height)
    max_w = 1920 if target_h >= 1080 else 1280
    oh = target_h
    ow = even(round(oh * dar))
    if ow > max_w:
        ow = max_w
        oh = even(round(ow / dar))
    return max(2, ow), max(2, oh)


def build_output_path(src, out_h):
    src_abs = os.path.realpath(src)
    folder = os.path.dirname(src_abs)
    name = os.path.splitext(os.path.basename(src_abs))[0]
    out = os.path.realpath(unique_output_path(os.path.join(folder, name), f"_upscaled_{out_h}p", ".mkv"))
    if os.path.dirname(out) != folder:
        raise ValueError("Output path escapes the source directory.")
    return out


# ---------------------------------------------------------------- ffmpeg commands
def decoder_cmd(src, info, deinterlace, start=None, frames=None):
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin"]
    if start is not None:
        cmd += ["-ss", f"{max(0.0, start):.3f}"]
    cmd += ["-i", src, "-map", "0:v:0"]
    if deinterlace:
        cmd += ["-vf", "bwdif=mode=send_frame:parity=auto:deint=all"]
    if frames:
        cmd += ["-frames:v", str(frames)]
    else:
        cmd += ["-r", info["rate"]]
    cmd += ["-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"]
    return cmd


def encoder_cmd(src, info, out_w, out_h, out_path, opts):
    q = str(int(opts["quality"]))
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-n",
           "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{out_w}x{out_h}", "-r", info["rate"], "-i", "pipe:0",
           "-i", src, "-map", "0:v:0",
           "-vf", "scale=out_color_matrix=bt709:out_range=tv,setsar=1,format=yuv420p"]
    if opts["encoder"] in ("auto", "nvenc") and supports_nvenc(preset=opts["nvenc_preset"], tune="hq"):
        cmd += ["-c:v", "hevc_nvenc", "-preset", opts["nvenc_preset"], "-tune", "hq", "-rc", "vbr", "-cq", q, "-b:v", "0"]
    else:
        cmd += ["-c:v", "libx265", "-preset", "medium", "-crf", q]
    cmd += ["-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709", "-color_range", "tv"]

    for i, a in enumerate(info["audio"]):
        cmd += ["-map", f"1:{a['index']}"]
        if (a.get("codec_name") or "").lower() in MKV_COPY_AUDIO:
            cmd += [f"-c:a:{i}", "copy"]
        else:
            cmd += [f"-c:a:{i}", "aac", f"-b:a:{i}", "192k"]
    out_s = 0
    for s in info["subs"]:
        codec = (s.get("codec_name") or "").lower()
        if codec in MKV_COPY_SUBS:
            cmd += ["-map", f"1:{s['index']}", f"-c:s:{out_s}", "copy"]
        elif codec in TEXT_SUBS:
            cmd += ["-map", f"1:{s['index']}", f"-c:s:{out_s}", "srt"]
        else:
            continue
        out_s += 1
    cmd += ["-map", "1:t?", "-c:t", "copy", "-map_metadata", "1", out_path]
    return cmd


def _drain(stream, sink):
    try:
        for line in iter(stream.readline, b""):
            sink.append(line.decode("utf-8", errors="replace").strip())
            del sink[:-20]
    except Exception:
        pass


def _batch_size(px):
    return 4 if px <= 400_000 else 2 if px <= 1_000_000 else 1


def _run_model(model, half, frames_np, out_w, out_h):
    """frames_np: (N,H,W,3) uint8 -> (N,out_h,out_w,3) uint8 numpy."""
    import torch
    import torch.nn.functional as F

    dtype = torch.float16 if half else torch.float32
    x = torch.from_numpy(frames_np).cuda(non_blocking=True).permute(0, 3, 1, 2).to(dtype).div_(255.0)
    x = x.contiguous(memory_format=torch.channels_last)
    y = model(x)
    del x
    if y.shape[-2:] != (out_h, out_w):
        y = F.interpolate(y.float(), size=(out_h, out_w), mode="bicubic", align_corners=False, antialias=True)
    y = y.clamp_(0, 1).mul_(255).round_().to(torch.uint8).permute(0, 2, 3, 1).contiguous().cpu().numpy()
    return y


def _put_cancellable(q, item, stop_event, abort_event):
    while not (stop_event.is_set() or abort_event.is_set()):
        try:
            q.put(item, timeout=0.1)
            return True
        except queue.Full:
            continue
    return False


def _get_cancellable(q, stop_event, abort_event):
    while not (stop_event.is_set() or abort_event.is_set()):
        try:
            return True, q.get(timeout=0.1)
        except queue.Empty:
            continue
    return False, None


def _drain_queue(q):
    while True:
        try:
            q.get_nowait()
        except queue.Empty:
            break


def _terminate_process(proc, timeout=2.0):
    if proc is None:
        return
    if proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=timeout)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=timeout)
            except Exception:
                pass


# ---------------------------------------------------------------- processing
def upscale_file(src, opts, model_path, stop_event, on_progress):
    import numpy as np
    import torch

    info = probe_video(src)
    w, h = info["width"], info["height"]
    target_h = opts["target_h"]
    if h >= target_h:
        return "skipped", f"already {w}x{h}"
    out_w, out_h = output_size(w, h, info["sar"], target_h)
    deint = opts["deinterlace"] == "Always" or (opts["deinterlace"] == "Auto" and info["interlaced"])
    model, _, half = get_model(model_path)
    out_path = build_output_path(src, out_h)

    frame_bytes = w * h * 3
    total = max(1, int(info["duration"] * info["fps"]))
    batch = _batch_size(w * h)
    throttle = opts["throttle"]

    dec_err, enc_err = [], []
    dec = subprocess.Popen(decoder_cmd(src, info, deint), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           shell=False, creationflags=PRIORITY_FLAGS)
    enc = subprocess.Popen(encoder_cmd(src, info, out_w, out_h, out_path, opts), stdin=subprocess.PIPE,
                           stderr=subprocess.PIPE, shell=False, creationflags=PRIORITY_FLAGS)
    threading.Thread(target=_drain, args=(dec.stderr, dec_err), daemon=True).start()
    threading.Thread(target=_drain, args=(enc.stderr, enc_err), daemon=True).start()

    in_q, out_q = queue.Queue(maxsize=batch * 3), queue.Queue(maxsize=3)
    write_error = []
    abort_event = threading.Event()

    def reader():
        try:
            while not (stop_event.is_set() or abort_event.is_set()):
                buf = dec.stdout.read(frame_bytes)
                if not buf or len(buf) < frame_bytes:
                    break
                frame = np.frombuffer(buf, dtype=np.uint8).reshape(h, w, 3)
                if not _put_cancellable(in_q, frame, stop_event, abort_event):
                    break
        finally:
            try:
                in_q.put(None, timeout=0.2)
            except queue.Full:
                pass

    def writer():
        while not (stop_event.is_set() or abort_event.is_set()):
            try:
                item = out_q.get(timeout=0.1)
            except queue.Empty:
                continue
            if item is None:
                break
            try:
                enc.stdin.write(item)
            except Exception as e:
                if not stop_event.is_set():
                    write_error.append(str(e))
                    abort_event.set()
                break

    rt = threading.Thread(target=reader, daemon=True)
    wt = threading.Thread(target=writer, daemon=True)
    rt.start()
    wt.start()

    done, t_start, finished = 0, time.perf_counter(), False
    try:
        with torch.inference_mode():
            while not (stop_event.is_set() or abort_event.is_set()):
                ok, first = _get_cancellable(in_q, stop_event, abort_event)
                if not ok or first is None:
                    if first is None and ok:
                        finished = True
                    break
                frames = [first]
                while len(frames) < batch:
                    ok, nxt = _get_cancellable(in_q, stop_event, abort_event)
                    if not ok:
                        break
                    if nxt is None:
                        finished = True
                        break
                    frames.append(nxt)
                if stop_event.is_set() or abort_event.is_set():
                    break
                t0 = time.perf_counter()
                out = _run_model(model, half, np.stack(frames), out_w, out_h)
                dt = time.perf_counter() - t0
                if not _put_cancellable(out_q, out.tobytes(), stop_event, abort_event):
                    break
                done += len(frames)
                elapsed = time.perf_counter() - t_start
                on_progress(done, total, done / max(elapsed, 1e-6))
                if finished:
                    break
                if throttle > 0:
                    if stop_event.wait(dt * throttle):
                        break
    except Exception:
        abort_event.set()
        raise
    finally:
        aborted = stop_event.is_set() or abort_event.is_set()
        if aborted:
            _terminate_process(dec)
            _terminate_process(enc)
            _drain_queue(in_q)
            _drain_queue(out_q)
            for stream in (dec.stdout, enc.stdin):
                try:
                    if stream:
                        stream.close()
                except Exception:
                    pass
            rt.join(timeout=2.0)
            wt.join(timeout=2.0)
        else:
            _put_cancellable(out_q, None, stop_event, abort_event)
            while wt.is_alive():
                wt.join(timeout=0.1)
                if stop_event.is_set() or abort_event.is_set():
                    _terminate_process(enc)
                    _drain_queue(out_q)
                    break
            for stream in (enc.stdin, dec.stdout):
                try:
                    if stream:
                        stream.close()
                except Exception:
                    pass
            rt.join(timeout=2.0)
            try:
                dec.wait(timeout=5.0)
            except Exception:
                _terminate_process(dec)
            while True:
                try:
                    enc.wait(timeout=0.2)
                    break
                except subprocess.TimeoutExpired:
                    if stop_event.is_set() or abort_event.is_set():
                        _terminate_process(enc)
                        break

        cleanup_needed = (
            stop_event.is_set()
            or abort_event.is_set()
            or enc.returncode != 0
            or (dec.returncode not in (0, None))
            or bool(write_error)
            or done == 0
        )
        if cleanup_needed:
            try:
                if os.path.exists(out_path):
                    os.remove(out_path)
            except Exception:
                pass

    if stop_event.is_set() and not write_error and not abort_event.is_set():
        return "cancelled", ""
    if enc.returncode != 0 or (dec.returncode not in (0, None)) or write_error or done == 0:
        raise RuntimeError("FFmpeg failed: " + " | ".join((enc_err[-4:] + dec_err[-4:]) or write_error or ["no frames decoded"]))
    return "done", f"{w}x{h} -> {out_w}x{out_h}: {os.path.basename(out_path)}"


# ---------------------------------------------------------------- UI
def build_upscale_tab(app):
    tab = ttk.Frame(app.notebook, padding=12)
    app.notebook.add(tab, text="AI Upscale")
    app.upscale_stop = threading.Event()
    app.upscale_running = False
    app.upscale_photo = None
    choices = list_model_choices()
    app.upscale_vars = {
        "target": tk.StringVar(value="Full HD 1080p"),
        "model": tk.StringVar(value=choices[0]),
        "load": tk.StringVar(value=next(iter(LOAD_LIMITS))),
        "deinterlace": tk.StringVar(value="Auto"),
        "scope": tk.StringVar(value="all"),
        "quality": tk.IntVar(value=22),
        "status": tk.StringVar(value="Ready."),
    }
    v = app.upscale_vars

    ttk.Label(tab, text="AI Upscale (Real-ESRGAN compact, CUDA)", font=("TkDefaultFont", 11, "bold")).pack(anchor="w")
    ttk.Label(tab, foreground="#555", wraplength=900, text=(
        "Upscales low-resolution videos (VHS/DVD/old camera, 240p-576p) to HD or Full HD with a small, fast AI model. "
        "Aspect ratio (incl. anamorphic DVD) is preserved. Audio and subtitles are copied. Output: <name>_upscaled_1080p_<time>.mkv "
        "next to the source. Encoder / NVENC preset are taken from the Operations tab. "
        "Extra models (.pth/.safetensors) can be placed into the 'models' folder.")).pack(anchor="w", pady=(2, 8))

    grid = ttk.Frame(tab)
    grid.pack(anchor="w", fill="x")
    ttk.Label(grid, text="Target:").grid(row=0, column=0, sticky="w", pady=3)
    ttk.Combobox(grid, textvariable=v["target"], values=list(TARGETS), state="readonly", width=18).grid(row=0, column=1, sticky="w", padx=6)
    ttk.Label(grid, text="Model:").grid(row=0, column=2, sticky="w", padx=(18, 0))
    app.upscale_model_cb = ttk.Combobox(grid, textvariable=v["model"], values=choices, state="readonly", width=55)
    app.upscale_model_cb.grid(row=0, column=3, sticky="w", padx=6)

    ttk.Label(grid, text="System load:").grid(row=1, column=0, sticky="w", pady=3)
    ttk.Combobox(grid, textvariable=v["load"], values=list(LOAD_LIMITS), state="readonly", width=18).grid(row=1, column=1, sticky="w", padx=6)
    ttk.Label(grid, text="Deinterlace:").grid(row=1, column=2, sticky="w", padx=(18, 0))
    di = ttk.Frame(grid)
    di.grid(row=1, column=3, sticky="w", padx=6)
    ttk.Combobox(di, textvariable=v["deinterlace"], values=DEINTERLACE_MODES, state="readonly", width=10).pack(side="left")
    ttk.Label(di, text="(Auto = only for interlaced TV/DVD/camcorder sources)", foreground="#555").pack(side="left", padx=6)

    ttk.Label(grid, text="Quality (CQ/CRF):").grid(row=2, column=0, sticky="w", pady=3)
    qf = ttk.Frame(grid)
    qf.grid(row=2, column=1, columnspan=3, sticky="w", padx=6)
    ttk.Scale(qf, from_=16, to=30, variable=v["quality"], orient="horizontal", length=220,
              command=lambda val: v["quality"].set(int(float(val)))).pack(side="left")
    ttk.Label(qf, textvariable=v["quality"], width=4).pack(side="left", padx=4)
    ttk.Label(qf, text="lower = better quality / bigger file", foreground="#555").pack(side="left")

    ttk.Label(grid, text="Process:").grid(row=3, column=0, sticky="w", pady=3)
    sf = ttk.Frame(grid)
    sf.grid(row=3, column=1, columnspan=3, sticky="w", padx=6)
    ttk.Radiobutton(sf, text="All listed videos", variable=v["scope"], value="all").pack(side="left")
    ttk.Radiobutton(sf, text="Selected video only", variable=v["scope"], value="selected").pack(side="left", padx=10)

    btns = ttk.Frame(tab)
    btns.pack(fill="x", pady=(10, 4))
    app.upscale_preview_btn = ttk.Button(btns, text="Preview (selected video)", command=lambda: start_upscale_preview(app))
    app.upscale_preview_btn.pack(side="left")
    app.upscale_run_btn = ttk.Button(btns, text="START AI UPSCALE", command=lambda: start_upscale(app))
    app.upscale_run_btn.pack(side="left", padx=8, ipadx=12)
    app.upscale_cancel_btn = ttk.Button(btns, text="Cancel", state="disabled", command=lambda: app.upscale_stop.set())
    app.upscale_cancel_btn.pack(side="left")

    app.upscale_progress = ttk.Progressbar(tab, mode="determinate", maximum=1000)
    app.upscale_progress.pack(fill="x", pady=4)
    ttk.Label(tab, textvariable=v["status"]).pack(anchor="w")

    ttk.Label(tab, text="Preview - left: classic bicubic resize | right: AI upscale (1:1 pixel crop from center)",
              foreground="#555").pack(anchor="w", pady=(8, 2))
    app.upscale_canvas = tk.Canvas(tab, bg="#202020", highlightthickness=0, height=360)
    app.upscale_canvas.pack(fill="both", expand=True)


def _collect_upscale_opts(app):
    v = app.upscale_vars
    return {
        "target_h": TARGETS[v["target"].get()],
        "model": v["model"].get(),
        "throttle": LOAD_LIMITS[v["load"].get()],
        "deinterlace": v["deinterlace"].get(),
        "quality": int(v["quality"].get()),
        "encoder": app.vars["encoder"].get(),
        "nvenc_preset": app.vars["nvenc_preset"].get(),
    }


def _ensure_model_available(app, choice):
    """Main thread: returns local model path, None if user declined. May ask for a one-time download."""
    try:
        path = find_cached_model(choice)
    except Exception as e:
        messagebox.showerror("AI Upscale", str(e))
        return None
    if path:
        return path
    if not messagebox.askyesno("AI Upscale - model download",
                               f"The model is not in the local cache yet:\n\n{choice}\n\n"
                               "Download it once from Hugging Face (a few MB)? It will then work fully offline."):
        return None
    return "__download__"


def _set_busy(app, busy):
    app.upscale_running = busy
    state = "disabled" if busy else "normal"
    app.upscale_run_btn.configure(state=state)
    app.upscale_preview_btn.configure(state=state)
    app.upscale_cancel_btn.configure(state="normal" if busy else "disabled")
    try:
        app.run_btn.configure(state=state)
    except Exception:
        pass


def _check_torch():
    if importlib.util.find_spec("torch") is None:
        messagebox.showerror("AI Upscale", "PyTorch with CUDA is required:\n\npip install torch --index-url https://download.pytorch.org/whl/cu129")
        return False
    return True


def start_upscale(app):
    if app.upscale_running or not _check_torch():
        return
    if app.upscale_vars["scope"].get() == "selected":
        f = app.selected_file()
        files = [f] if f else []
    else:
        files = list(app.files)
    if not files:
        messagebox.showwarning("AI Upscale", "No videos to process.")
        return
    opts = _collect_upscale_opts(app)
    model_path = _ensure_model_available(app, opts["model"])
    if not model_path:
        return
    app.upscale_stop.clear()
    _set_busy(app, True)
    threading.Thread(target=_upscale_worker, args=(app, files, opts, model_path), daemon=True).start()


def _ui(app, fn, *args):
    app.root.after(0, lambda: fn(*args))


def _set_status(app, text, frac=None):
    app.upscale_vars["status"].set(text)
    if frac is not None:
        app.upscale_progress["value"] = int(max(0.0, min(1.0, frac)) * 1000)


def _upscale_worker(app, files, opts, model_path):
    results, errors = [], []
    try:
        if model_path == "__download__":
            _ui(app, _set_status, app, "Downloading model (one-time)...", 0)
            model_path = download_model(opts["model"])
        _ui(app, _set_status, app, "Loading AI model on GPU...", 0)
        get_model(model_path)
        for n, f in enumerate(files, 1):
            if app.upscale_stop.is_set():
                break
            name = os.path.basename(f)

            def on_progress(done, total, fps, n=n, name=name):
                eta = max(0, (total - done) / max(fps, 1e-6))
                text = (f"[{n}/{len(files)}] {name}: {done}/{total} frames | {fps:.1f} fps | "
                        f"ETA {int(eta // 3600):02d}:{int(eta % 3600 // 60):02d}:{int(eta % 60):02d}")
                _ui(app, _set_status, app, text, done / total)

            _ui(app, _set_status, app, f"[{n}/{len(files)}] {name}: starting...", 0)
            try:
                status, msg = upscale_file(f, opts, model_path, app.upscale_stop, on_progress)
                results.append(f"{name}: {status} {msg}".strip())
            except Exception as e:
                errors.append(f"{name}: {e}")
    except Exception as e:
        errors.append(str(e))
    finally:
        release_model()

    def finish():
        _set_busy(app, False)
        cancelled = app.upscale_stop.is_set()
        _set_status(app, "Cancelled." if cancelled else "Done.", 0 if cancelled else 1)
        body = "\n".join(results + (["", "Errors:"] + errors if errors else []))
        if errors:
            messagebox.showerror("AI Upscale finished with errors", body)
        elif not cancelled:
            messagebox.showinfo("AI Upscale done", body or "Nothing processed.")
        try:
            app.refresh_files()
        except Exception:
            pass

    app.root.after(0, finish)


# ---------------------------------------------------------------- preview
def start_upscale_preview(app):
    if app.upscale_running or not _check_torch():
        return
    f = app.selected_file()
    if not f:
        messagebox.showwarning("AI Upscale", "Select a video first.")
        return
    opts = _collect_upscale_opts(app)
    model_path = _ensure_model_available(app, opts["model"])
    if not model_path:
        return
    seconds = float(getattr(app, "preview_seconds", 0) or 0)
    _set_busy(app, True)
    _set_status(app, "Rendering preview...")
    threading.Thread(target=_preview_worker, args=(app, f, opts, model_path, seconds), daemon=True).start()


def _preview_worker(app, f, opts, model_path, seconds):
    try:
        import numpy as np
        from PIL import Image

        if model_path == "__download__":
            _ui(app, _set_status, app, "Downloading model (one-time)...")
            model_path = download_model(opts["model"])
        info = probe_video(f)
        if seconds <= 0:
            seconds = info["duration"] / 3
        w, h = info["width"], info["height"]
        out_w, out_h = output_size(w, h, info["sar"], opts["target_h"])
        deint = opts["deinterlace"] == "Always" or (opts["deinterlace"] == "Auto" and info["interlaced"])
        r = subprocess.run(decoder_cmd(f, info, deint, start=seconds, frames=1), stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, shell=False)
        if r.returncode or len(r.stdout) < w * h * 3:
            raise RuntimeError(r.stderr.decode("utf-8", errors="replace").strip() or "Frame extraction failed.")
        frame = np.frombuffer(r.stdout[: w * h * 3], dtype=np.uint8).reshape(h, w, 3)

        import torch
        model, _, half = get_model(model_path)
        torch.cuda.synchronize()
        t0 = time.perf_counter()
        with torch.inference_mode():
            ai = _run_model(model, half, frame[None], out_w, out_h)[0]
        ms = (time.perf_counter() - t0) * 1000
        bicubic = Image.fromarray(frame).resize((out_w, out_h), Image.BICUBIC)
        ai_img = Image.fromarray(ai)
        app.root.after(0, _show_preview, app, bicubic, ai_img, f"Preview {w}x{h} -> {out_w}x{out_h} | AI frame time {ms:.0f} ms")
    except Exception as e:
        app.root.after(0, lambda e=e: (_set_busy(app, False), _set_status(app, f"Preview failed: {e}")))


def _show_preview(app, left_img, right_img, text):
    from PIL import Image, ImageTk

    _set_busy(app, False)
    _set_status(app, text)
    c = app.upscale_canvas
    c.update_idletasks()
    cw, ch = max(200, c.winfo_width()), max(150, c.winfo_height())
    half_w = (cw - 6) // 2
    iw, ih = right_img.size
    cx, cy = iw // 2, ih // 2
    box = (max(0, cx - half_w // 2), max(0, cy - ch // 2), min(iw, cx + half_w // 2), min(ih, cy + ch // 2))
    combo = Image.new("RGB", (cw, ch), (32, 32, 32))
    lc, rc = left_img.crop(box), right_img.crop(box)
    combo.paste(lc, (0, 0))
    combo.paste(rc, (half_w + 6, 0))
    app.upscale_photo = ImageTk.PhotoImage(combo)
    c.delete("all")
    c.create_image(0, 0, anchor="nw", image=app.upscale_photo)
    c.create_text(8, 8, anchor="nw", text="Bicubic", fill="yellow", font=("TkDefaultFont", 10, "bold"))
    c.create_text(half_w + 14, 8, anchor="nw", text="AI", fill="yellow", font=("TkDefaultFont", 10, "bold"))
