# Video Batch Processor 🎬✂️

A lightweight and powerful Python Tkinter GUI tool designed for batch and individual video processing, cutting, cropping, resolution scaling, HDR tonemapping, and conversion powered by **FFmpeg**.

---

## 🚀 Features
> ⚠️ **Disclaimer:** This tool was developed solely for quick, personal home video editing. It is not intended for any illicit, unauthorized, or malicious activities. See the [Disclaimer](#-disclaimer--legal-notice) below.

- **Batch & Single-File Processing:** Process multiple videos simultaneously with either global settings or custom per-video overrides.
- **HDR to SDR Tonemapping:**
  - Automatic detection of HDR10, HLG, and Dolby Vision metadata.
  - High-quality tonemapping to standard SDR (BT.709) using FFmpeg's `libplacebo` (BT.2390 tonemapping algorithm).
- **Visual CROP Tool:**
  - Crop boundaries in **pixels** or **percentages** (Left, Right, Top, Bottom).
  - Real-time visual canvas preview with an exact bounding box overlay.
  - Apply globally across all videos or save specific crop overrides per file.
- **Visual CUT & Trim:**
  - Precise Start and End time trimming (`HH:MM:SS`).
  - Integrated in-window video player and timeline slider for seeking exact frames.
  - Quick-action buttons: *Set START = current frame* and *Set END = current frame*.
- **AI Upscale (new tab):**
  - Upscales old / low-res videos (VHS, DVD, old cameras) to **HD 720p** or **Full HD 1080p** with lightweight Real-ESRGAN compact models (`realesr-general-x4v3` for real footage, `realesr-animevideov3` and `2x_AnimeJaNai_HD_V3_Compact` for anime/cartoons, `2xLiveActionV1_SPAN` for old live-action DVD/TV footage, `4x-UltraSharpV2_Lite` for sharper live-action detail; all small). Some community models are non-commercial licensed (personal use only).
  - CUDA fp16, fully streamed (no temporary frames on disk), NVENC encode, audio/subtitles copied, anamorphic aspect ratio preserved, auto deinterlace.
  - System-load limiter (Balanced / Eco / Max) and before/after preview. Models are downloaded once into the local Hugging Face cache; custom models can be dropped into `models/`.
  - Requires PyTorch with CUDA (`spandrel`, `huggingface_hub`, `numpy` are auto-installed).
- **Profile-Based Resolution Scaling:**
  - Automatically groups files by their source dimensions.
  - Customize output resolutions per aspect ratio / input profile using high-quality **Lanczos** scaling.
- **Video & Audio Encoding:**
  - **Hardware Acceleration:** Auto-detects **NVIDIA NVENC** (`hevc_nvenc`) with tunable CQ quality and NVENC presets (`p1`–`p7`).
  - **Software Encoding:** High-efficiency CPU encoding with `libx265` (`CRF` + `medium` preset).
  - **Audio Conversion:** Convert incompatible EAC3 tracks to AAC (160 kbps) or perform lossless stream copying (`copy`).
  - **Smart Audio Track Management:**
    - Dedicated **Audio** tab to batch keep or remove audio tracks by normalized language tags (`cze`/`cs`, `slo`/`sk`, `eng`, etc.).
    - **Single-Track Safety Protection:** Videos with only 1 audio track are automatically protected and hidden from filtering so videos are never accidentally left silent.
    - **Zero-Audio Fallback Guard:** If filtering would remove all tracks from a video, the default track is preserved.
    - **Fast Standalone Stream-Copy:** "⚡ Run Audio Filtering Only" button strips audio tracks in seconds without video re-encoding.
    - **Synchronized Cut Compatibility:** When video trimming/cutting is active, `atrim` is applied only to the surviving audio tracks, preventing desync.
    - Export raw audio directly to `.m4a`.
  - **Container Selection:** Export to `.mkv`, `.mp4`, `.mov`, or `.webm`.
- **Smart Subtitle Management:**
  - **Normalized Language Filtering:** Standardizes language tags (`cs`/`cze`/`ces`/`cz`, `sk`/`slo`/`slk`, `en`/`eng`, `zh`/`chi`/`zho`, etc.) so filtering works consistently across mixed batch files.
  - **Automatic WebVTT to SRT Conversion:** Automatically detects and converts problematic MKV `S_TEXT/WEBVTT` tracks into clean `.srt` without language swapping or desync.
  - **Subtitle Extraction:** Extract subtitles from MKV into standalone files (`.srt`, `.ass`, `.sup`).
  - **External SRT Muxing:** Automatically merges external `.srt` subtitles matching the video filename.

---

## 📦 Requirements

### 1. System Dependencies (External Tools)

These external command-line binaries must be installed and accessible in your system **PATH**:

| Tool | Purpose | Required |
| :--- | :--- | :--- |
| **FFmpeg** | Video, audio, subtitle encoding/filtering (built with `libplacebo` for HDR tonemapping) | **Yes** |
| **FFprobe** | Extracting media stream metadata and technical info | **Yes** |
| **MKVToolNix** (`mkvextract`) | Fast subtitle track extraction from MKV files | *Optional* (has built-in Python EBML parser fallback) |

> 💡 **Windows Tip:** You can quickly install full FFmpeg via winget:  
> ```powershell
> winget install Gyan.FFmpeg
> ```  
> or download full builds from [ffmpeg.org](https://ffmpeg.org/download.html) / [gyan.dev](https://www.gyan.dev/ffmpeg/builds/).

---

### 2. Python Dependencies

- **Python 3.8+**
- Standard library modules used: `tkinter`, `subprocess`, `json`, `threading`, `tempfile`, `base64`, `re`, `shutil`, `os`, `time`.

The only external Python package required (for smooth in-app frame rendering and playback):

```bash
pip install pillow
```

*(Note for Linux users: You may also need to install the system Tkinter package: `sudo apt install python3-tk`)*

---

## 🛠️ Usage
1. Clone or download this repository.
2. Place the script in your working directory or open it directly:
   ```bash
   python main.py
   ```
3. Click "Add videos..." or let it automatically load videos from the current folder via "Refresh videos".
4. Configure your desired operations (Crop, Cut, Resolution, Audio/Video convert, HDR Tonemapping, Subtitles).
5. Click "START PROCESSING". Output files will be saved with the _processed suffix in the same directory.

---

## ⚠️ Disclaimer & Legal Notice

This software is provided as open-source purely for personal and educational use. It was developed specifically as a lightweight tool for **cutting, cropping, and managing personal home videos**.

- **No Malicious Intent:** This tool is not intended, designed, or encouraged for copyright infringement, unauthorized redistribution of media, or any other illegal or harmful activities.
- **User Responsibility:** The author accepts **no liability** for any misuse of this software, data loss, or legal consequences arising from how it is used. Users are solely responsible for ensuring that their use complies with local laws and copyright regulations.
- **"AS IS":** The software is provided "AS IS", without warranties of any kind.