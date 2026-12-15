#!/usr/bin/env python3
"""Small file upload server for krishaypanchal.me/upload.

Anyone can upload a video, image or audio file; it is stored in DATA_DIR
and served at /v/<name> with range support, so Discord can embed and play
videos from the links. No key is needed to upload. Each upload returns a
delete code that only the uploading browser keeps.

Configuration (environment variables):
  PUBLIC_URL    base URL that links are built from, e.g. https://mint.example.ts.net
  DATA_DIR      where files are stored (default /srv/uploads)
  PORT          port to listen on, localhost only (default 8090)
  MAX_MB        largest upload allowed, in MB (default 500)
  MIN_FREE_GB   refuse uploads that would leave less free disk than this (default 5)
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")
DATA_DIR = Path(os.environ.get("DATA_DIR", "/srv/uploads"))
PORT = int(os.environ.get("PORT", "8090"))
BIND = os.environ.get("BIND", "127.0.0.1")
MAX_BYTES = int(float(os.environ.get("MAX_MB", "500")) * 1024 * 1024)
MIN_FREE = int(float(os.environ.get("MIN_FREE_GB", "5")) * 1024 ** 3)

CHUNK = 1024 * 1024
NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,59}\.[a-z0-9]{1,5}")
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


class Handler(BaseHTTPRequestHandler):
    server_version = "uploader/2.0"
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

    def link(self, name):
        base = PUBLIC_URL or "http://" + (self.headers.get("Host") or f"localhost:{PORT}")
        return f"{base}/v/{name}"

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
        if url.path in ("/", "/api/check"):
            return self.send_json(200, {"ok": True, "max_bytes": MAX_BYTES,
                                        "types": sorted(TYPES)})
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
        base = slug(q.get("name", [""])[0]) or random_id()
        name = f"{base}.{ext}"
        final = DATA_DIR / name
        if final.exists():
            self.discard_body(length)  # let the browser finish sending so it sees this message
            return self.fail(409, "A file with that name already exists. Pick another link name.")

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
                return self.fail(409, "A file with that name already exists. Pick another link name.")
        except (ConnectionError, OSError) as err:
            self.log_error("upload failed: %s", err)
            return self.fail(400, "The upload was cut off. Try again.")
        finally:
            tmp.unlink(missing_ok=True)

        code = secrets.token_urlsafe(16)
        delete_code_path(name).write_text(digest(code))
        self.send_json(201, {"name": name, "url": self.link(name), "size": length,
                             "at": int(time.time() * 1000), "delete_code": code})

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
        self.send_json(200, {"ok": True})

    # ---------- file serving with range support ----------
    def serve_file(self, raw_name, head):
        path = self.file_path(raw_name)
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
    for leftover in DATA_DIR.glob(".part-*"):
        leftover.unlink(missing_ok=True)
    server = ThreadingHTTPServer((BIND, PORT), Handler)
    server.daemon_threads = True
    print(f"uploader listening on {BIND}:{PORT}, files in {DATA_DIR}, links at {PUBLIC_URL or '(not set)'}",
          flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
