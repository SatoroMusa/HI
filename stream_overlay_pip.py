#!/usr/bin/env python3
"""Stream video/audio to the Ultrahand PiP overlay and accept its controls.

Requires FFmpeg on PATH. Video is MJPEG over UDP 9998; 48 kHz stereo PCM audio
is UDP 9997. UDP 9996 carries overlay pause/seek commands back from the Switch.
"""

import argparse
import atexit
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlparse

VIDEO_PORT = 9998
AUDIO_PORT = 9997
CONTROL_PORT = 9996
WIDTH, HEIGHT, FPS = 420, 236, 30
AUDIO_CHUNK, AUDIO_PAYLOAD = 3840, 960


def is_termux():
    prefix = os.environ.get("PREFIX", "")
    return "TERMUX_VERSION" in os.environ or "com.termux" in prefix


def remove_picked_file(path):
    try:
        os.remove(path)
    except OSError:
        pass


def choose_video():
    if is_termux():
        picker = shutil.which("termux-storage-get")
        if not picker:
            raise RuntimeError(
                "Android picker needs the Termux:API app and package. In Termux run "
                "'pkg install termux-api', and install the Termux:API companion app from the same source as Termux.")
        downloads = os.path.expanduser("~/storage/downloads")
        if not os.path.isdir(downloads):
            raise RuntimeError("Run 'termux-setup-storage' once and allow storage access, then try the picker again.")
        fd, destination = tempfile.mkstemp(prefix=".pip-overlay-", suffix=".video", dir=downloads)
        os.close(fd)
        try:
            subprocess.run([picker, destination], check=True)
            if not os.path.isfile(destination) or os.path.getsize(destination) == 0:
                remove_picked_file(destination)
                return ""
            atexit.register(remove_picked_file, destination)
            return destination
        except Exception as exc:
            remove_picked_file(destination)
            if isinstance(exc, FileNotFoundError):
                raise RuntimeError("Termux could not open the Android file picker. Check Termux:API installation and permissions.") from exc
            raise RuntimeError("Android video picker failed: {}".format(exc)) from exc

    try:
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk()
        root.withdraw()
        path = filedialog.askopenfilename(
            title="Choose a video to stream to the Switch overlay",
            filetypes=[("Video files", "*.mp4 *.mkv *.mov *.avi *.webm *.m4v"),
                       ("All files", "*.*")],
        )
        root.destroy()
        return path
    except Exception as exc:
        raise RuntimeError("Could not open Explorer video picker: {}".format(exc)) from exc


def probe_duration(path):
    cmd = ["ffprobe", "-v", "error", "-show_entries", "format=duration",
           "-of", "default=noprint_wrappers=1:nokey=1", path]
    result = subprocess.run(cmd, capture_output=True, text=True, check=True)
    try:
        value = float(result.stdout.strip())
        return value if value > 0 else None
    except ValueError:
        return None


class MediaSource:
    def __init__(self, input_url, title, duration, local_path=None, http_headers=None,
                 audio_url=None, audio_http_headers=None):
        self.input_url = input_url
        self.title = title
        self.duration = duration
        self.local_path = local_path
        self.http_headers = http_headers or {}
        self.audio_url = audio_url or input_url
        self.audio_http_headers = audio_http_headers or self.http_headers


def resolve_youtube(url):
    try:
        import yt_dlp
    except ImportError as exc:
        raise RuntimeError("YouTube support needs yt-dlp. Install it with: python -m pip install -U yt-dlp yt-dlp-ejs") from exc

    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or not (
            host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com")):
        raise RuntimeError("Enter a YouTube link such as youtube.com/watch?v=… or youtu.be/…")

    options = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        # Googlevideo URLs can be IP-bound. FFmpeg may choose a different
        # address family from yt-dlp, which makes the signed URL return 403.
        "source_address": "0.0.0.0",
    }
    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(url, download=False)
    if not info:
        raise RuntimeError("yt-dlp returned no video information")

    formats = [fmt for fmt in (info.get("formats") or []) if fmt.get("url")]
    combined = [fmt for fmt in formats
                if fmt.get("vcodec") not in (None, "none")
                and fmt.get("acodec") not in (None, "none")]
    video_only = [fmt for fmt in formats
                  if fmt.get("vcodec") not in (None, "none")
                  and fmt.get("acodec") == "none"]
    audio_only = [fmt for fmt in formats
                  if fmt.get("acodec") not in (None, "none")
                  and fmt.get("vcodec") == "none"]

    video_candidates = combined or video_only
    within_panel = [fmt for fmt in video_candidates if (fmt.get("height") or 0) <= 480]
    def video_rank(fmt):
        return (fmt.get("height") or 0,
                fmt.get("protocol") == "https",
                (fmt.get("vcodec") or "").startswith("avc1"),
                fmt.get("tbr") or 0)
    if within_panel:
        selected_video = max(within_panel, key=video_rank)
    else:
        selected_video = min(video_candidates, key=lambda f: (f.get("height") or 10**6, -(f.get("tbr") or 0)), default=None)
    if selected_video is None:
        raise RuntimeError("YouTube did not expose a usable video format for this link")
    if selected_video in combined:
        selected_audio = selected_video
    else:
        selected_audio = max(
            audio_only,
            key=lambda f: ((f.get("acodec") or "unknown") != "unknown",
                           f.get("protocol") == "https",
                           f.get("abr") or f.get("tbr") or 0),
            default=None)
    if selected_audio is None:
        raise RuntimeError("YouTube did not expose a separate audio format for this link")

    base_headers = info.get("http_headers") or {}
    title = info.get("title") or "YouTube video"
    return MediaSource(selected_video["url"], title, info.get("duration"),
                       http_headers=selected_video.get("http_headers") or base_headers,
                       audio_url=selected_audio["url"],
                       audio_http_headers=selected_audio.get("http_headers") or base_headers)


class Playback:
    def __init__(self, duration):
        self.condition = threading.Condition()
        self.duration = duration
        self.offset = 0.0
        self.started_at = time.monotonic()
        self.paused = False
        self.suspended = False
        self.resume_after_suspend = False
        self.stopped = False
        self.revision = 0

    def _position(self):
        if self.paused:
            return self.offset
        return self.offset + max(0.0, time.monotonic() - self.started_at)

    def command(self, key):
        with self.condition:
            if self.stopped:
                return
            if key == "P":
                if self.paused:
                    self.paused = False
                    self.started_at = time.monotonic()
                    print("Playback resumed", flush=True)
                else:
                    self.offset = self._position()
                    self.paused = True
                    print("Playback paused", flush=True)
            elif key == "S":
                if not self.suspended:
                    self.resume_after_suspend = not self.paused
                    if self.resume_after_suspend:
                        self.offset = self._position()
                    self.paused = True
                    self.suspended = True
                    print("Overlay closed; playback position saved at {:.1f}s".format(
                        self.offset), flush=True)
            elif key == "C":
                if self.suspended:
                    self.suspended = False
                    if self.resume_after_suspend:
                        self.paused = False
                        self.started_at = time.monotonic()
                        print("Overlay reopened; playback resumed at {:.1f}s".format(
                            self.offset), flush=True)
                    self.resume_after_suspend = False
            elif key in ("L", "R"):
                delta = -10.0 if key == "L" else 10.0
                position = max(0.0, self._position() + delta)
                if self.duration:
                    position %= self.duration
                self.offset = position
                if not self.paused:
                    self.started_at = time.monotonic()
                print("Seek {}10s -> {:.1f}s".format("back " if key == "L" else "forward ", position), flush=True)
            else:
                return
            self.revision += 1
            self.condition.notify_all()

    def wait_until_playing(self):
        with self.condition:
            while self.paused and not self.stopped:
                self.condition.wait()
            return self.revision, self.offset, self.stopped

    def is_current(self, revision):
        with self.condition:
            return not self.stopped and not self.paused and revision == self.revision

    def stop(self):
        with self.condition:
            self.stopped = True
            self.condition.notify_all()


def input_args(source, offset, audio_only=False):
    args = []
    if source.local_path:
        args.extend(["-stream_loop", "-1"])
    args.extend(["-ss", "{:.3f}".format(offset)])
    headers = source.audio_http_headers if audio_only else source.http_headers
    if headers:
        headers = "".join("{}: {}\r\n".format(name, value)
                          for name, value in headers.items())
        args.extend(["-headers", headers])
    input_url = source.audio_url if audio_only else source.input_url
    args.extend(["-re", "-i", input_url])
    return args


def stop_process(proc):
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def run_video(source, host, playback, video_socket):
    frame_no = 0
    while True:
        revision, offset, stopped = playback.wait_until_playing()
        if stopped:
            return
        cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
               *input_args(source, offset), "-map", "0:v:0", "-vf",
               "fps={},scale={}x{}:flags=lanczos".format(FPS, WIDTH, HEIGHT),
               "-an", "-c:v", "mjpeg", "-q:v", "4", "-f", "image2pipe", "pipe:1"]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=None,
                                stdin=subprocess.DEVNULL, bufsize=0)
        buffer = bytearray()
        try:
            while playback.is_current(revision):
                chunk = os.read(proc.stdout.fileno(), 8192)
                if not chunk:
                    if playback.is_current(revision):
                        raise RuntimeError("FFmpeg video output ended")
                    break
                if not playback.is_current(revision):
                    break
                buffer.extend(chunk)
                while True:
                    start = buffer.find(b"\xff\xd8")
                    if start < 0:
                        if len(buffer) > 1:
                            del buffer[:-1]
                        break
                    end = buffer.find(b"\xff\xd9", start + 2)
                    if end < 0:
                        if start:
                            del buffer[:start]
                        if len(buffer) > 60000:
                            raise RuntimeError("MJPEG frame exceeded UDP limit")
                        break
                    end += 2
                    jpg = bytes(buffer[start:end])
                    del buffer[:end]
                    if len(jpg) > 60000:
                        raise RuntimeError("MJPEG frame exceeded UDP limit; reduce panel size")
                    video_socket.sendto(jpg, (host, VIDEO_PORT))
                    frame_no += 1
                    if frame_no == 1:
                        print("First video frame sent: {} bytes ({}x{} @ {} fps)".format(
                            len(jpg), WIDTH, HEIGHT, FPS), flush=True)
        finally:
            stop_process(proc)


def read_exact(proc, size, playback, revision):
    data = bytearray()
    while len(data) < size and playback.is_current(revision):
        part = os.read(proc.stdout.fileno(), size - len(data))
        if not part:
            break
        data.extend(part)
    return bytes(data)


def run_audio(source, host, playback):
    sequence = 0
    while True:
        revision, offset, stopped = playback.wait_until_playing()
        if stopped:
            return
        cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
               *input_args(source, offset, audio_only=True), "-map", "0:a:0?", "-vn", "-acodec",
               "pcm_s16le", "-ar", "48000", "-ac", "2", "-f", "s16le", "pipe:1"]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=None,
                                stdin=subprocess.DEVNULL, bufsize=0)
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            while playback.is_current(revision):
                pcm = read_exact(proc, AUDIO_CHUNK, playback, revision)
                if len(pcm) != AUDIO_CHUNK:
                    if playback.is_current(revision):
                        raise RuntimeError("FFmpeg audio output ended (file may have no audio)")
                    break
                for idx in range(4):
                    payload = pcm[idx * AUDIO_PAYLOAD:(idx + 1) * AUDIO_PAYLOAD]
                    header = struct.pack("<IBBH", sequence, idx, 4, len(payload))
                    sock.sendto(header + payload, (host, AUDIO_PORT))
                sequence = (sequence + 1) & 0xFFFFFFFF
        finally:
            sock.close()
            stop_process(proc)


def receive_controls(sock, playback):
    while True:
        with playback.condition:
            if playback.stopped:
                return
        try:
            data, source = sock.recvfrom(16)
        except socket.timeout:
            continue
        if data and data[:1] in (b"P", b"L", b"R", b"S", b"C"):
            playback.command(data[:1].decode("ascii"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--switch", default="192.168.0.5", help="Switch IPv4 address")
    parser.add_argument("--source", help="Local video path; omit to select in Explorer or paste a YouTube link")
    parser.add_argument("--url", help="YouTube video URL to stream")
    args = parser.parse_args()
    if args.source and args.url:
        parser.error("use either --source or --url, not both")
    source = None
    youtube_url = args.url
    if not args.source and not youtube_url:
        try:
            youtube_url = input("Paste a YouTube URL (leave blank to choose a local video): ").strip()
        except EOFError:
            youtube_url = ""
    if youtube_url:
        try:
            print("Resolving YouTube stream with yt-dlp…", flush=True)
            source = resolve_youtube(youtube_url)
        except Exception as exc:
            parser.error("could not resolve YouTube video: {}".format(exc))
    else:
        path = args.source or choose_video()
        if not path:
            print("No video selected.")
            return 0
        if not os.path.isfile(path):
            parser.error("video file does not exist: {}".format(path))
        try:
            duration = probe_duration(path)
        except (OSError, subprocess.SubprocessError) as exc:
            parser.error("ffprobe could not read the video: {}".format(exc))
        source = MediaSource(path, os.path.basename(path), duration, local_path=path)

    playback = Playback(source.duration)
    video_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    video_socket.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 0x20000)
    try:
        video_socket.bind(("0.0.0.0", CONTROL_PORT))
    except OSError as exc:
        video_socket.close()
        parser.error("could not bind control/video socket on UDP {}: {}. "
                     "Another stream_overlay_pip.py instance may still be running; "
                     "stop it with Ctrl+C before starting a new stream.".format(
            CONTROL_PORT, exc))
    video_socket.settimeout(0.2)
    print("Video: {}:{} ({}x{} @ {} fps, MJPEG q4)".format(
        args.switch, VIDEO_PORT, WIDTH, HEIGHT, FPS), flush=True)
    print("Audio: {}:{} (48 kHz stereo PCM)".format(args.switch, AUDIO_PORT), flush=True)
    print("Source: {}".format(source.title), flush=True)
    print("Overlay: A pause; Left/Right seek 10s; L3+R3 toggles game input.", flush=True)

    errors = []
    last_heartbeat = 0.0

    def worker(fn, *worker_args):
        try:
            fn(*worker_args)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            errors.append(exc)
            playback.stop()

    threads = [
        threading.Thread(target=worker, args=(run_video, source, args.switch, playback, video_socket), daemon=True),
        threading.Thread(target=worker, args=(run_audio, source, args.switch, playback), daemon=True),
        threading.Thread(target=worker, args=(receive_controls, video_socket, playback), daemon=True),
    ]
    try:
        for thread in threads:
            thread.start()
        print("Streaming; Ctrl+C stops it. Keep PiP Video + Audio open on the Switch.", flush=True)
        while not playback.stopped:
            time.sleep(0.2)
            now = time.monotonic()
            if now - last_heartbeat >= 0.5:
                # Lets a freshly reopened OVL identify this PC even while the
                # media stream is suspended, then answer with C to resume it.
                video_socket.sendto(b"H", (args.switch, VIDEO_PORT))
                last_heartbeat = now
            if errors:
                break
    except KeyboardInterrupt:
        print("Stopping stream...", flush=True)
    finally:
        playback.stop()
        video_socket.close()
        for thread in threads:
            thread.join(timeout=3)
    if errors:
        print("Stream failed: {}".format(errors[0]), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
