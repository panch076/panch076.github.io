#!/usr/bin/env python3
"""Small file upload server for krishaypanchal.me/upload.

Anyone can upload a video, image or audio file; it is stored in DATA_DIR
and served at /v/<name> with range support. For each upload the server also
publishes a small page at SITE_URL/v/<id> (committed to the GitHub Pages
repository) whose Open Graph tags make Discord show a playable embed.
Each upload returns a delete code that only the uploading browser keeps.

Configuration (environment variables):
  PUBLIC_URL     base URL of this server, e.g. https://mint.example.ts.net
  DATA_DIR       where files are stored (default /srv/uploads)
  PORT           port to listen on, localhost only (default 8090)
  MAX_MB         largest upload allowed, in MB (default 500)
  MIN_FREE_GB    refuse uploads that would leave less free disk than this (default 5)
  GITHUB_TOKEN   token with Contents read/write on GITHUB_REPO; without it,
                 links point straight at this server instead
  GITHUB_REPO    owner/name of the Pages repository (default panch076/panch076.github.io)
  GITHUB_BRANCH  branch Pages builds from (default main)
  SITE_URL       address of the Pages site (default https://krishaypanchal.me)
"""
import base64
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")
DATA_DIR = Path(os.environ.get("DATA_DIR", "/srv/uploads"))
THUMB_DIR = DATA_DIR / "thumbs"
PORT = int(os.environ.get("PORT", "8090"))
BIND = os.environ.get("BIND", "127.0.0.1")
MAX_BYTES = int(float(os.environ.get("MAX_MB", "500")) * 1024 * 1024)
MIN_FREE = int(float(os.environ.get("MIN_FREE_GB", "5")) * 1024 ** 3)
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()
GITHUB_REPO = os.environ.get("GITHUB_REPO", "panch076/panch076.github.io")
GITHUB_BRANCH = os.environ.get("GITHUB_BRANCH", "main")
GITHUB_API = os.environ.get("GITHUB_API", "https://api.github.com")
SITE_URL = os.environ.get("SITE_URL", "https://krishaypanchal.me").rstrip("/")
PAGE_DIR = "v"

CHUNK = 1024 * 1024
NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,59}\.[a-z0-9]{1,5}")
BASE_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,59}")
# Only media is accepted, so the server can't be used as a general file host.
TYPES = {
    "mp4": "video/mp4", "m4v": "video/mp4", "webm": "video/webm", "mov": "video/quicktime",
    "mkv": "video/x-matroska", "avi": "video/x-msvideo",
    "gif": "image/gif", "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
    "webp": "image/webp", "mp3": "audio/mpeg", "m4a": "audio/mp4", "ogg": "audio/ogg",
    "wav": "audio/wav", "flac": "audio/flac",
}


def random_id():
    alphabet = "abcdefghijkmnpqrstuvwxyz23456789"
    return "".join(secrets.choice(alphabet) for _ in range(6))


def slug(text):
    text = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return text[:40].strip("-")


def delete_code_path(name):
    # Leading dot: never matches NAME_RE, so it is never served.
    return DATA_DIR / f".del-{name}"


def digest(code):
    return hashlib.sha256(code.encode()).hexdigest()


def base_taken(base):
    return any(DATA_DIR.glob(f"{base}.*"))


# ---------- video details for the embed ----------
def probe(path):
    """Width, height and a thumbnail for videos (needs ffmpeg; skipped without it)."""
    info = {"width": 0, "height": 0, "thumb": ""}
    kind = TYPES[path.suffix[1:].lower()].split("/")[0]
    if kind != "video" or not shutil.which("ffprobe"):
        return info
    base = path.stem
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=width,height:stream_side_data=rotation:stream_tags=rotate",
             "-of", "json", str(path)],
            capture_output=True, text=True, timeout=30, check=True).stdout
        stream = (json.loads(out).get("streams") or [{}])[0]
        w, h = int(stream.get("width") or 0), int(stream.get("height") or 0)
        rotation = str(stream.get("tags", {}).get("rotate", "")) + "".join(
            str(d.get("rotation", "")) for d in stream.get("side_data_list", []))
        if "90" in rotation or "270" in rotation:
            w, h = h, w  # phone videos filmed upright
        info["width"], info["height"] = w, h
    except Exception:
        pass
    if shutil.which("ffmpeg"):
        THUMB_DIR.mkdir(exist_ok=True)
        thumb = THUMB_DIR / f"{base}.jpg"
        for seek in ("1", "0"):
            try:
                subprocess.run(
                    ["ffmpeg", "-v", "error", "-y", "-ss", seek, "-i", str(path), "-frames:v", "1",
                     "-vf", "scale='min(1280,iw)':-2", "-q:v", "4", str(thumb)],
                    capture_output=True, timeout=60, check=True)
                if thumb.exists() and thumb.stat().st_size > 0:
                    info["thumb"] = thumb.name
                    break
            except Exception:
                pass
    return info


# ---------- embed pages on the GitHub Pages site ----------
def embed_page(base, name, media_url, thumb_url, width, height):
    ext = name.rsplit(".", 1)[1]
    mime = TYPES[ext]
    kind = mime.split("/")[0]
    e = lambda s: html.escape(str(s), quote=True)
    page_url = f"{SITE_URL}/{PAGE_DIR}/{base}"
    tags = [
        f'<meta property="og:site_name" content="{e(SITE_URL.split("//", 1)[1])}">',
        f'<meta property="og:title" content="{e(name)}">',
        f'<meta property="og:url" content="{e(page_url)}">',
        '<meta name="theme-color" content="#00e1ff">',
    ]
    if kind == "video":
        w, h = width or 1280, height or 720
        tags += [
            '<meta property="og:type" content="video.other">',
            f'<meta property="og:video" content="{e(media_url)}">',
            f'<meta property="og:video:url" content="{e(media_url)}">',
            f'<meta property="og:video:secure_url" content="{e(media_url)}">',
            f'<meta property="og:video:type" content="{e(mime)}">',
            f'<meta property="og:video:width" content="{w}">',
            f'<meta property="og:video:height" content="{h}">',
            '<meta name="twitter:card" content="player">',
            f'<meta name="twitter:player:stream" content="{e(media_url)}">',
            f'<meta name="twitter:player:width" content="{w}">',
            f'<meta name="twitter:player:height" content="{h}">',
        ]
        if thumb_url:
            tags += [f'<meta property="og:image" content="{e(thumb_url)}">',
                     f'<meta property="og:image:width" content="{w}">',
                     f'<meta property="og:image:height" content="{h}">',
                     f'<meta name="twitter:image" content="{e(thumb_url)}">']
        player = (f'<video src="{e(media_url)}" controls autoplay playsinline'
                  + (f' poster="{e(thumb_url)}"' if thumb_url else "") + "></video>")
    elif kind == "image":
        tags += ['<meta property="og:type" content="website">',
                 f'<meta property="og:image" content="{e(media_url)}">',
                 f'<meta property="og:image:type" content="{e(mime)}">',
                 '<meta name="twitter:card" content="summary_large_image">',
                 f'<meta name="twitter:image" content="{e(media_url)}">']
        player = f'<img src="{e(media_url)}" alt="{e(name)}">'
    else:
        tags += ['<meta property="og:type" content="music.song">',
                 f'<meta property="og:audio" content="{e(media_url)}">',
                 f'<meta property="og:audio:secure_url" content="{e(media_url)}">',
                 f'<meta property="og:audio:type" content="{e(mime)}">']
        player = f'<audio src="{e(media_url)}" controls autoplay></audio>'
    head = "\n  ".join(tags)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="robots" content="noindex">
  <title>{e(name)}</title>
  {head}
  <style>
    html, body {{ margin: 0; height: 100%; background: #000; }}
    body {{ display: flex; align-items: center; justify-content: center; }}
    video, img {{ max-width: 100vw; max-height: 100vh; }}
    audio {{ width: min(600px, 90vw); }}
  </style>
</head>
<body>
  {player}
</body>
</html>
"""


def github(method, path, body=None):
    req = urllib.request.Request(
        f"{GITHUB_API}/repos/{GITHUB_REPO}/contents/{path}" + (f"?ref={GITHUB_BRANCH}" if method == "GET" else ""),
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": "Bearer " + GITHUB_TOKEN, "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "krishaypanchal-uploader",
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as err:
        try:
            return err.code, json.loads(err.read() or b"{}")
        except ValueError:
            return err.code, {}


def publish_page(base, content):
    status, body = github("PUT", f"{PAGE_DIR}/{base}.html", {
        "message": f"Add embed page for {base}",
        "branch": GITHUB_BRANCH,
        "content": base64.b64encode(content.encode()).decode(),
    })
    if status not in (200, 201):
        raise RuntimeError(f"GitHub answered {status}: {body.get('message', '')}")


def unpublish_page(base):
    status, body = github("GET", f"{PAGE_DIR}/{base}.html")
    if status != 200:
        return
    github("DELETE", f"{PAGE_DIR}/{base}.html", {
        "message": f"Remove embed page for {base}", "branch": GITHUB_BRANCH, "sha": body["sha"]})


class Handler(BaseHTTPRequestHandler):
    server_version = "uploader/3.0"
    protocol_version = "HTTP/1.1"

    def handle(self):
        try:
            super().handle()
        except (ConnectionError, TimeoutError):
            pass  # the other side hung up, e.g. a viewer closed the video

    # ---------- helpers ----------
    def send_json(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def fail(self, status, message):
        # The request body may be unread; don't reuse this connection.
        self.close_connection = True
        self.send_json(status, {"error": message})

    def discard_body(self, length):
        while length > 0:
            chunk = self.rfile.read(min(CHUNK, length))
            if not chunk:
                break
            length -= len(chunk)

    def file_path(self, raw_name):
        name = unquote(raw_name)
        if not NAME_RE.fullmatch(name):
            return None
        return DATA_DIR / name

    def base_url(self):
        return PUBLIC_URL or "http://" + (self.headers.get("Host") or f"localhost:{PORT}")

    # ---------- routes ----------
    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Delete-Code")
        self.send_header("Access-Control-Max-Age", "86400")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self):
        self.do_GET(head=True)

    def do_GET(self, head=False):
        url = urlsplit(self.path)
        if url.path.startswith("/v/"):
            return self.serve_file(url.path[3:], head)
        if url.path.startswith("/t/"):
            name = unquote(url.path[3:])
            if not NAME_RE.fullmatch(name) or not name.endswith(".jpg"):
                return self.fail(404, "Not found.")
            return self.serve_file(name, head, folder=THUMB_DIR)
        if url.path in ("/", "/api/check"):
            return self.send_json(200, {"ok": True, "max_bytes": MAX_BYTES, "types": sorted(TYPES),
                                        "embed_pages": bool(GITHUB_TOKEN)})
        self.fail(404, "Not found.")

    def do_POST(self):
        url = urlsplit(self.path)
        if url.path != "/api/upload":
            return self.fail(404, "Not found.")
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self.fail(411, "Missing file size.")
        if length <= 0:
            return self.fail(400, "The file is empty.")
        if length > MAX_BYTES:
            return self.fail(413, f"The file is larger than the {MAX_BYTES // (1024 * 1024)} MB limit.")

        q = parse_qs(url.query)
        ext = (q.get("ext", [""])[0]).lower()
        if ext not in TYPES:
            self.discard_body(length)
            return self.fail(415, "Only video, image and audio files can be uploaded.")
        if shutil.disk_usage(DATA_DIR).free - length < MIN_FREE:
            self.discard_body(length)
            return self.fail(507, "The server is almost out of space. Delete some uploads first.")
        custom = slug(q.get("name", [""])[0])
        base = custom or random_id()
        while not custom and base_taken(base):
            base = random_id()
        if base_taken(base):
            self.discard_body(length)  # let the browser finish sending so it sees this message
            return self.fail(409, "That link name is already taken. Pick another one.")
        name = f"{base}.{ext}"
        final = DATA_DIR / name

        tmp = DATA_DIR / f".part-{secrets.token_hex(8)}"
        try:
            remaining = length
            with open(tmp, "wb") as out:
                while remaining:
                    chunk = self.rfile.read(min(CHUNK, remaining))
                    if not chunk:
                        raise ConnectionError("upload cut off")
                    out.write(chunk)
                    remaining -= len(chunk)
            try:
                os.link(tmp, final)  # fails instead of overwriting if the name was taken meanwhile
            except FileExistsError:
                return self.fail(409, "That link name is already taken. Pick another one.")
        except (ConnectionError, OSError) as err:
            self.log_error("upload failed: %s", err)
            return self.fail(400, "The upload was cut off. Try again.")
        finally:
            tmp.unlink(missing_ok=True)

        code = secrets.token_urlsafe(16)
        delete_code_path(name).write_text(digest(code))

        media_url = f"{self.base_url()}/v/{name}"
        link, page_error = media_url, ""
        if GITHUB_TOKEN:
            info = probe(final)
            thumb_url = f"{self.base_url()}/t/{info['thumb']}" if info["thumb"] else ""
            try:
                publish_page(base, embed_page(base, name, media_url, thumb_url, info["width"], info["height"]))
                link = f"{SITE_URL}/{PAGE_DIR}/{base}"
            except Exception as err:
                self.log_error("embed page failed: %s", err)
                page_error = "Couldn't publish the krishaypanchal.me page, so this is a direct link."

        self.send_json(201, {"name": name, "url": link, "direct_url": media_url, "size": length,
                             "at": int(time.time() * 1000), "delete_code": code,
                             "page": link != media_url, "page_error": page_error})

    def do_DELETE(self):
        url = urlsplit(self.path)
        if not url.path.startswith("/api/files/"):
            return self.fail(404, "Not found.")
        path = self.file_path(url.path[len("/api/files/"):])
        if path is None:
            return self.fail(400, "Bad file name.")
        if not path.exists():
            return self.send_json(200, {"ok": True})
        stored = delete_code_path(path.name)
        given = self.headers.get("X-Delete-Code", "")
        if not stored.exists() or not given or not hmac.compare_digest(stored.read_text().strip(), digest(given)):
            return self.fail(403, "Only the browser that uploaded this file can delete it.")
        path.unlink(missing_ok=True)
        stored.unlink(missing_ok=True)
        (THUMB_DIR / f"{path.stem}.jpg").unlink(missing_ok=True)
        if GITHUB_TOKEN:
            try:
                unpublish_page(path.stem)
            except Exception as err:
                self.log_error("removing embed page failed: %s", err)
        self.send_json(200, {"ok": True})

    # ---------- file serving with range support ----------
    def serve_file(self, raw_name, head, folder=None):
        if folder is None:
            path = self.file_path(raw_name)
        else:
            path = folder / raw_name
        if path is None or not path.is_file():
            return self.fail(404, "Not found.")
        st = path.stat()
        size = st.st_size
        start, end, status = 0, size - 1, 200

        rng = self.headers.get("Range", "").strip()
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng) if rng else None
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = min(int(m.group(2)) if m.group(2) else size - 1, size - 1)
            else:
                start, end = max(0, size - int(m.group(2))), size - 1
            if start >= size or start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status = 206

        ext = path.suffix[1:].lower()
        self.send_response(status)
        self.send_header("Content-Type", TYPES.get(ext, "application/octet-stream"))
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Last-Modified", self.date_time_string(st.st_mtime))
        self.send_header("Cache-Control", "public, max-age=86400")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if head:
            return
        with open(path, "rb") as f:
            f.seek(start)
            remaining = end - start + 1
            while remaining:
                chunk = f.read(min(CHUNK, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)


def main():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    THUMB_DIR.mkdir(exist_ok=True)
    for leftover in DATA_DIR.glob(".part-*"):
        leftover.unlink(missing_ok=True)
    server = ThreadingHTTPServer((BIND, PORT), Handler)
    server.daemon_threads = True
    print(f"uploader listening on {BIND}:{PORT}, files in {DATA_DIR}, links at {PUBLIC_URL or '(not set)'}, "
          f"embed pages {'on' if GITHUB_TOKEN else 'off (no GITHUB_TOKEN)'}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
