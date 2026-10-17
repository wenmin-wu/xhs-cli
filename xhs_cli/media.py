"""Video note media: download the stream, extract the audio track, transcribe it.

Stdlib only plus the ``ffmpeg`` binary. Transcription goes to an OpenAI-compatible
``/v1/audio/transcriptions`` endpoint, by default the local ASR server
(``local-asr`` on 127.0.0.1:8370, which splits long audio itself).

Configuration (all optional):
  XHS_MEDIA_DIR   where ``read --video`` saves files (default ~/.xhs-cli/media)
  XHS_ASR_URL     transcription endpoint (default http://127.0.0.1:8370/v1/audio/transcriptions)
  XHS_ASR_MODEL   model id sent to it (default qwen3-asr-1.7b)
  XHS_ASR_KEY     bearer key; else read from ~/.config/local-asr/api_key
"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import urllib.error
import urllib.request
import uuid

from .exceptions import XhsError

DEFAULT_MEDIA_DIR = pathlib.Path.home() / ".xhs-cli" / "media"
DEFAULT_ASR_URL = "http://127.0.0.1:8370/v1/audio/transcriptions"
DEFAULT_ASR_MODEL = "qwen3-asr-1.7b"
ASR_KEY_FILE = pathlib.Path.home() / ".config" / "local-asr" / "api_key"

# The CDN answers 200 without these today, but images on the same CDN 403 without a
# Referer, so send both.
_HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://www.rednote.com/"}


class MediaError(XhsError):
    """A media step failed. ``code`` follows the CLI's exit codes:
    1 = the step ran and failed, 2 = something it needs is missing."""

    def __init__(self, msg: str, code: int = 1):
        super().__init__(msg)
        self.code = code


def media_dir(override: str | None = None) -> pathlib.Path:
    raw = override or os.environ.get("XHS_MEDIA_DIR", "").strip()
    return pathlib.Path(raw).expanduser() if raw else DEFAULT_MEDIA_DIR


def candidate_urls(video: dict) -> list[str]:
    """Every downloadable URL for a note's ``video`` dict, best first, no ``blob:``."""
    urls: list[str] = []
    for st in video.get("streams") or []:
        urls.append(st.get("url", ""))
        urls.extend(st.get("backupUrls") or [])
    urls.append(video.get("url", ""))
    urls.extend(video.get("fetchedUrls") or [])
    out: list[str] = []
    for u in urls:
        if u and u.startswith("http") and u not in out:
            out.append(u)
    return out


def download_video(video: dict, dest: pathlib.Path, timeout: float = 60) -> dict:
    """Download the best available stream to ``dest``. Tries each candidate URL in
    turn and checks the byte count against the stream's declared size when known."""
    urls = candidate_urls(video)
    if not urls:
        raise MediaError(
            "no downloadable video URL (only a blob: src) — the page state carried no "
            "stream list and the player fetched nothing; rerun, or report the note id.",
            code=2)
    expected = 0
    if video.get("streams"):
        expected = int(video["streams"][0].get("size") or 0)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    errors = []
    for url in urls:
        try:
            req = urllib.request.Request(url, headers=_HEADERS)
            with urllib.request.urlopen(req, timeout=timeout) as resp, open(tmp, "wb") as f:
                shutil.copyfileobj(resp, f, length=1 << 20)
            got = tmp.stat().st_size
            if got == 0:
                raise MediaError("empty body")
            # Declared size belongs to the first stream only; backups of it share it.
            if expected and url in _urls_of_first_stream(video) and got != expected:
                raise MediaError(f"size {got} != declared {expected}")
            tmp.replace(dest)
            return {"path": str(dest), "bytes": got, "url": url}
        except (OSError, urllib.error.URLError, MediaError) as exc:
            errors.append(f"{url[:80]}: {exc}")
            tmp.unlink(missing_ok=True)
    raise MediaError("video download failed on every URL — " + " | ".join(errors))


def _urls_of_first_stream(video: dict) -> list[str]:
    streams = video.get("streams") or []
    if not streams:
        return []
    return [streams[0].get("url", "")] + list(streams[0].get("backupUrls") or [])


def extract_audio(video_path: pathlib.Path) -> dict:
    """Copy the audio track out without re-encoding (AAC → .m4a); fall back to an
    AAC re-encode when the track cannot be stream-copied."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise MediaError("ffmpeg not found on PATH — install it (brew install ffmpeg).", code=2)
    out = video_path.with_suffix(".m4a")
    for codec in (["-acodec", "copy"], ["-acodec", "aac", "-b:a", "96k"]):
        r = subprocess.run([ffmpeg, "-loglevel", "error", "-y", "-i", str(video_path),
                            "-vn", *codec, str(out)], capture_output=True, text=True)
        if r.returncode == 0 and out.exists() and out.stat().st_size > 0:
            return {"path": str(out), "bytes": out.stat().st_size}
    raise MediaError(f"ffmpeg could not extract audio: {r.stderr.strip()[-300:]}")


def _asr_key() -> str:
    key = os.environ.get("XHS_ASR_KEY", "").strip()
    if key:
        return key
    try:
        return ASR_KEY_FILE.read_text().strip()
    except OSError:
        return ""


def transcribe(audio_path: pathlib.Path, timeout: float = 900) -> dict:
    """POST the audio to the transcription endpoint (multipart, stdlib) → text."""
    url = os.environ.get("XHS_ASR_URL", "").strip() or DEFAULT_ASR_URL
    model = os.environ.get("XHS_ASR_MODEL", "").strip() or DEFAULT_ASR_MODEL
    key = _asr_key()
    if not key:
        raise MediaError(f"no ASR key — set XHS_ASR_KEY or create {ASR_KEY_FILE}.", code=2)
    boundary = uuid.uuid4().hex
    data = audio_path.read_bytes()
    parts = []
    for name, value in (("model", model), ("response_format", "json")):
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"'
                     f'\r\n\r\n{value}\r\n'.encode())
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
                 f'filename="{audio_path.name}"\r\nContent-Type: application/octet-stream'
                 '\r\n\r\n'.encode() + data + b"\r\n")
    body = b"".join(parts) + f"--{boundary}--\r\n".encode()
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Authorization": f"Bearer {key}",
        "Content-Type": f"multipart/form-data; boundary={boundary}",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise MediaError(f"ASR {url} returned HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise MediaError(f"ASR endpoint {url} unreachable ({exc.reason}) — is local-asr "
                         "running? Or point XHS_ASR_URL at another server.", code=2) from exc
    text = (payload.get("text") or "").strip()
    if not text:
        raise MediaError(f"ASR returned no text: {str(payload)[:200]}")
    return {"text": text, "model": model, "url": url}


def process_video(note_id: str, video: dict, out_dir: pathlib.Path, asr: bool) -> dict:
    """Download → extract audio → (optionally) transcribe. Saves the transcript next
    to the media as ``<note_id>.txt``. Never raises MediaError: a failed step is
    reported as ``error`` + ``code`` with every earlier step's result kept, so a
    failed transcription still hands back the downloaded files."""
    d = out_dir / note_id
    result: dict = {"dir": str(d)}
    try:
        result["video"] = download_video(video, d / f"{note_id}.mp4")
        result["audio"] = extract_audio(pathlib.Path(result["video"]["path"]))
        if asr:
            t = transcribe(pathlib.Path(result["audio"]["path"]))
            txt = d / f"{note_id}.txt"
            txt.write_text(t["text"] + "\n", encoding="utf-8")
            result["transcript"] = dict(t, path=str(txt))
    except MediaError as exc:
        result["error"] = str(exc)
        result["code"] = exc.code
    return result
