"""`xhs read --video/--asr`: real stream URLs, download, audio extraction, ASR (no browser).

2026-10-17: a video note's <video> only carried a `blob:` src, so `read` returned no
fetchable URL. The CDN streams are in the page state; these tests cover what is done
with them. Network calls go to local HTTP servers; ffmpeg is real (skipped if absent).
"""
from __future__ import annotations

import json
import shutil
import subprocess
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from click.testing import CliRunner

import xhs_cli.cli as cli_module
from xhs_cli.cli import cli
from xhs_cli.client import pack_video
from xhs_cli.media import (
    MediaError,
    candidate_urls,
    download_video,
    extract_audio,
    process_video,
    transcribe,
)

NID = "6ad13eea000000001303caa0"
needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")


# ---------- pack_video ----------

def test_pack_video_ranks_by_pixels_and_upgrades_to_https():
    streams = [
        {"url": "http://cdn/a_258.mp4", "backupUrls": ["http://cdn2/a_258.mp4"],
         "width": 960, "height": 720, "size": 10, "durationMs": 353567},
        {"url": "http://cdn/a_259.mp4", "backupUrls": [], "width": 1920, "height": 1080,
         "size": 30, "durationMs": 353567},
    ]
    v = pack_video("blob:https://www.rednote.com/x", streams, [])
    assert v["url"] == "https://cdn/a_259.mp4"                 # biggest frame first
    assert v["streams"][1]["backupUrls"] == ["https://cdn2/a_258.mp4"]
    assert v["elementSrc"].startswith("blob:")
    assert v["duration"] == 353.6


def test_pack_video_falls_back_to_fetched_then_blob():
    v = pack_video("blob:x", [], ["blob:y", "https://cdn/fetched.mp4"])
    assert v["url"] == "https://cdn/fetched.mp4"
    assert v["fetchedUrls"] == ["https://cdn/fetched.mp4"]
    v = pack_video("blob:x", [], [])
    assert v == {"url": "blob:x", "streams": []}
    assert candidate_urls(v) == []                             # blob is never a candidate


# ---------- local servers ----------

class _Files(BaseHTTPRequestHandler):
    routes: dict = {}

    def do_GET(self):  # noqa: N802
        body = self.routes.get(self.path)
        if body is None:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class _Asr(BaseHTTPRequestHandler):
    reply: dict = {"text": "你好 世界"}
    status = 200
    seen: list = []

    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(n)
        self.seen.append({"auth": self.headers.get("Authorization"),
                          "ctype": self.headers.get("Content-Type"), "body": body})
        out = json.dumps(self.reply).encode()
        self.send_response(self.status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


@contextmanager
def _serve(handler):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()


@pytest.fixture(scope="module")
def tiny_mp4(tmp_path_factory):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")
    p = tmp_path_factory.mktemp("mp4") / "t.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "color=c=black:s=64x64:d=1",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                    "-shortest", "-c:v", "libx264", "-c:a", "aac", str(p)], check=True)
    return p.read_bytes()


# ---------- download ----------

def test_download_skips_a_size_mismatch_and_uses_the_backup(tmp_path):
    _Files.routes = {"/bad.mp4": b"x" * 5, "/good.mp4": b"y" * 10}
    with _serve(_Files) as base:
        video = {"url": f"{base}/bad.mp4", "streams": [
            {"url": f"{base}/bad.mp4", "backupUrls": [f"{base}/good.mp4"], "size": 10}]}
        r = download_video(video, tmp_path / "v.mp4")
    assert r["url"].endswith("/good.mp4") and r["bytes"] == 10
    assert (tmp_path / "v.mp4").read_bytes() == b"y" * 10
    assert not list(tmp_path.glob("*.part"))


def test_download_all_fail_is_code_1_and_no_url_is_code_2(tmp_path):
    _Files.routes = {}
    with _serve(_Files) as base:
        with pytest.raises(MediaError) as e:
            download_video({"url": f"{base}/gone.mp4", "streams": []}, tmp_path / "v.mp4")
    assert e.value.code == 1 and "404" in str(e.value)
    with pytest.raises(MediaError) as e:
        download_video({"url": "blob:x", "streams": []}, tmp_path / "v.mp4")
    assert e.value.code == 2


# ---------- audio + ASR ----------

@needs_ffmpeg
def test_extract_audio_makes_a_playable_m4a(tmp_path, tiny_mp4):
    v = tmp_path / "v.mp4"
    v.write_bytes(tiny_mp4)
    r = extract_audio(v)
    probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type",
                            "-of", "csv=p=0", r["path"]], capture_output=True, text=True)
    assert probe.stdout.split() == ["audio"]                   # audio only, no video track


def test_transcribe_sends_multipart_with_bearer(tmp_path, monkeypatch):
    a = tmp_path / "a.m4a"
    a.write_bytes(b"AUDIO")
    _Asr.reply, _Asr.status, _Asr.seen = {"text": " 你好 世界 "}, 200, []
    with _serve(_Asr) as base:
        monkeypatch.setenv("XHS_ASR_URL", f"{base}/v1/audio/transcriptions")
        monkeypatch.setenv("XHS_ASR_KEY", "k123")
        r = transcribe(a)
    assert r["text"] == "你好 世界"
    req = _Asr.seen[0]
    assert req["auth"] == "Bearer k123"
    assert req["ctype"].startswith("multipart/form-data; boundary=")
    assert b'name="file"; filename="a.m4a"' in req["body"] and b"AUDIO" in req["body"]
    assert b'name="model"\r\n\r\nqwen3-asr-1.7b' in req["body"]


def test_transcribe_unreachable_and_missing_key_are_code_2(tmp_path, monkeypatch):
    a = tmp_path / "a.m4a"
    a.write_bytes(b"AUDIO")
    monkeypatch.setenv("XHS_ASR_URL", "http://127.0.0.1:9/v1/audio/transcriptions")
    monkeypatch.setenv("XHS_ASR_KEY", "k")
    with pytest.raises(MediaError) as e:
        transcribe(a)
    assert e.value.code == 2 and "unreachable" in str(e.value)
    monkeypatch.setenv("XHS_ASR_KEY", "")
    monkeypatch.setattr("xhs_cli.media.ASR_KEY_FILE", tmp_path / "nope")
    with pytest.raises(MediaError) as e:
        transcribe(a)
    assert e.value.code == 2 and "no ASR key" in str(e.value)


@needs_ffmpeg
def test_process_video_keeps_files_when_asr_fails(tmp_path, monkeypatch, tiny_mp4):
    _Files.routes = {"/v.mp4": tiny_mp4}
    _Asr.reply, _Asr.status, _Asr.seen = {"detail": "boom"}, 500, []
    with _serve(_Files) as fbase, _serve(_Asr) as abase:
        monkeypatch.setenv("XHS_ASR_URL", f"{abase}/t")
        monkeypatch.setenv("XHS_ASR_KEY", "k")
        r = process_video(NID, {"url": f"{fbase}/v.mp4", "streams": []}, tmp_path, asr=True)
    assert r["code"] == 1 and "HTTP 500" in r["error"]
    assert (tmp_path / NID / f"{NID}.mp4").exists()            # earlier steps survive
    assert (tmp_path / NID / f"{NID}.m4a").exists()
    assert "transcript" not in r


# ---------- CLI ----------

class _Client:
    def __init__(self, note):
        self.note = note

    def get_note_detail(self, note_id, xsec_token, xsec_source="pc_feed", resolved_url=""):
        return {"note": dict(self.note, noteId=note_id)}


def _use(monkeypatch, client):
    @contextmanager
    def ctx():
        yield client
    monkeypatch.setattr(cli_module, "_get_client", ctx)
    monkeypatch.setattr(cli_module, "load_xsec_token", lambda _nid: "TOK")


@needs_ffmpeg
def test_cli_read_asr_json_end_to_end(tmp_path, monkeypatch, tiny_mp4):
    _Files.routes = {"/v.mp4": tiny_mp4}
    _Asr.reply, _Asr.status, _Asr.seen = {"text": "半导体能抄底吗"}, 200, []
    with _serve(_Files) as fbase, _serve(_Asr) as abase:
        monkeypatch.setenv("XHS_ASR_URL", f"{abase}/t")
        monkeypatch.setenv("XHS_ASR_KEY", "k")
        _use(monkeypatch, _Client({"title": "t", "type": "video",
                                   "video": {"url": f"{fbase}/v.mp4", "streams": []}}))
        r = CliRunner().invoke(cli, ["read", NID, "--asr", "--json",
                                     "--media-dir", str(tmp_path)])
    assert r.exit_code == 0, r.output
    out = json.loads(r.stdout)
    assert out["media"]["transcript"]["text"] == "半导体能抄底吗"
    assert (tmp_path / NID / f"{NID}.txt").read_text(encoding="utf-8") == "半导体能抄底吗\n"


def test_cli_video_on_an_image_note_exits_2_and_still_prints_json(tmp_path, monkeypatch):
    _use(monkeypatch, _Client({"title": "t", "type": "normal", "video": {}}))
    r = CliRunner().invoke(cli, ["read", NID, "--video", "--json",
                                 "--media-dir", str(tmp_path)])
    assert r.exit_code == 2
    out = json.loads(r.stdout)                                  # stdout stays pure JSON
    assert out["note"]["title"] == "t" and out["media"]["code"] == 2
