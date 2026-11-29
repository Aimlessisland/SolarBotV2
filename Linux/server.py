import html
import http.server
import io
import json
import os
import re
import shutil
import urllib.parse
from collections import OrderedDict
from http import HTTPStatus

try:
    import cv2
except ImportError:
    cv2 = None

PORT = 1711
POLL_MS = 1000
MAX_STRIP_ITEMS = 60  # Prevent browser from flooding 500+ requests at once
THUMB_CACHE_MAX = 400
IMG_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif")
_SPLIT_RE = re.compile(r"(\d+)")
_thumb_cache = OrderedDict()


def natural_key(text):
    return [int(c) if c.isdigit() else c.lower() for c in _SPLIT_RE.split(text)]


def get_thumbnail_bytes(fs_path):
    if cv2 is None:
        return None
    try:
        mtime = os.path.getmtime(fs_path)
    except OSError:
        return None

    key = (fs_path, mtime)
    cached = _thumb_cache.get(key)
    if cached is not None:
        _thumb_cache.move_to_end(key)
        return cached

    img = cv2.imread(fs_path)
    if img is None:
        return None

    h, w = img.shape[:2]
    target_w = 168
    target_h = max(1, int(h * (target_w / max(1, w))))
    small = cv2.resize(img, (target_w, target_h), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", small, [int(cv2.IMWRITE_JPEG_QUALITY), 65])
    if not ok:
        return None

    data = buf.tobytes()
    _thumb_cache[key] = data
    if len(_thumb_cache) > THUMB_CACHE_MAX:
        _thumb_cache.popitem(last=False)
    return data


class FastGalleryHandler(http.server.SimpleHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        pass

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def copyfile(self, source, outputfile):
        try:
            super().copyfile(source, outputfile)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def translate_path(self, path):
        parsed = urllib.parse.urlsplit(path)
        req_path = parsed.path
        if (req_path == "/solarBot" or req_path.startswith("/solarBot/")) and not os.path.exists(
            os.path.join(self.directory, "solarBot")
        ):
            req_path = req_path[len("/solarBot") :] or "/"
            path = urllib.parse.urlunsplit(
                (parsed.scheme, parsed.netloc, req_path, parsed.query, parsed.fragment)
            )
        return super().translate_path(path)

    def _scan_dir(self, fs_path):
        dirs, images, other_files = [], [], []
        with os.scandir(fs_path) as it:
            for entry in it:
                name = entry.name
                if entry.is_dir():
                    dirs.append(name)
                elif name.lower().endswith(IMG_EXTS):
                    images.append(name)
                else:
                    other_files.append(name)
        dirs.sort(key=natural_key)
        images.sort(key=natural_key)
        other_files.sort(key=natural_key)
        return dirs, images, other_files

    def _send_bytes(self, data, content_type, cache_control="no-store"):
        try:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", cache_control)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)

        if parsed.path == "/__list__":
            qs = urllib.parse.parse_qs(parsed.query)
            target_url = qs.get("path", ["/"])[0]
            fs_path = self.translate_path(target_url)
            try:
                _, images, _ = self._scan_dir(fs_path)
            except OSError:
                self.send_error(HTTPStatus.NOT_FOUND, "Cannot list directory")
                return

            payload = json.dumps(
                [{"name": n, "url": urllib.parse.quote(n)} for n in images]
            ).encode("utf-8")
            self._send_bytes(payload, "application/json", "no-store")
            return

        if parsed.path == "/__thumb__":
            qs = urllib.parse.parse_qs(parsed.query)
            target_url = qs.get("file", [""])[0]
            root_dir = os.path.abspath(self.directory)
            fs_path = os.path.abspath(self.translate_path(target_url))

            if not fs_path.startswith(root_dir + os.sep) or not os.path.isfile(fs_path):
                self.send_error(HTTPStatus.NOT_FOUND, "File not found")
                return

            thumb_bytes = get_thumbnail_bytes(fs_path)
            if thumb_bytes is not None:
                self._send_bytes(thumb_bytes, "image/jpeg", "public, max-age=3600")
                return

            # Fallback if cv2 is unavailable: serve original file
            self.path = target_url
            super().do_GET()
            return

        super().do_GET()

    def end_headers(self):
        if self.path.lower().endswith(IMG_EXTS):
            self.send_header("Cache-Control", "public, max-age=3600")
        super().end_headers()

    def do_POST(self):
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path != "/__clear_folder__":
            self.send_error(HTTPStatus.NOT_FOUND, "Unknown endpoint")
            return

        content_len = int(self.headers.get("Content-Length", 0))
        raw_body = self.rfile.read(content_len) if content_len > 0 else b"{}"
        try:
            data = json.loads(raw_body.decode("utf-8"))
        except Exception:
            self.send_error(HTTPStatus.BAD_REQUEST, "Invalid JSON")
            return

        target_url_path = data.get("path", "")
        root_dir = os.path.abspath(self.directory)
        target_dir = os.path.abspath(self.translate_path(target_url_path))

        if target_dir == root_dir or not target_dir.startswith(root_dir + os.sep):
            self.send_error(HTTPStatus.FORBIDDEN, "Cannot clear root folder")
            return

        if not os.path.isdir(target_dir):
            self.send_error(HTTPStatus.NOT_FOUND, "Folder not found")
            return

        try:
            with os.scandir(target_dir) as it:
                for entry in it:
                    if entry.is_dir(follow_symlinks=False):
                        shutil.rmtree(entry.path)
                    else:
                        os.unlink(entry.path)
            _thumb_cache.clear()
        except OSError as e:
            self.send_error(HTTPStatus.INTERNAL_SERVER_ERROR, f"Clear failed: {e}")
            return

        self._send_bytes(b'{"ok":true}', "application/json", "no-store")

    def list_directory(self, path):
        try:
            dirs, images, other_files = self._scan_dir(path)
        except OSError:
            self.send_error(HTTPStatus.NOT_FOUND, "Cannot list directory")
            return None

        parsed_req = urllib.parse.urlsplit(self.path)
        rel_path = urllib.parse.unquote(parsed_req.path)
        title = html.escape(f"Index of {rel_path}")

        nav_links = []
        if rel_path != "/":
            nav_links.append('<a class="chip dir" href="../">⬆ .. (Back)</a>')
        for d in dirs:
            href = urllib.parse.quote(d) + "/"
            nav_links.append(f'<a class="chip dir" href="{href}">📁 {html.escape(d)}/</a>')
        for f in other_files:
            href = urllib.parse.quote(f)
            nav_links.append(f'<a class="chip file" href="{href}">📄 {html.escape(f)}</a>')

        clear_btn_html = (
            '<button class="danger" onclick="clearFolder()">🗑️ Clear Content</button>'
            if rel_path != "/"
            else ""
        )

        img_data = json.dumps(
            [{"name": name, "url": urllib.parse.quote(name)} for name in images]
        ).replace("</", "<\\/")

        page = f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{ background: #121212; color: #eee; font-family: monospace; height: 100vh; display: flex; flex-direction: column; overflow: hidden; }}
  header {{ background: #1e1e1e; padding: 8px 14px; border-bottom: 1px solid #333; flex-shrink: 0; }}
  .topbar {{ display: flex; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 6px; }}
  .path {{ font-size: 14px; color: #8ab4f8; }}
  .links {{ display: flex; flex-wrap: wrap; gap: 6px; max-height: 20vh; overflow-y: auto; }}
  .chip {{ text-decoration: none; padding: 4px 9px; border-radius: 4px; font-size: 13px; }}
  .dir {{ background: #263238; color: #80cbc4; border: 1px solid #37474f; }}
  .dir:hover {{ background: #37474f; }}
  .file {{ background: #222; color: #bbb; border: 1px solid #333; }}
  .file:hover {{ background: #333; }}

  #viewer {{ flex: 1; min-height: 0; display: none; flex-direction: column; align-items: center; justify-content: space-between; padding: 8px 10px 6px; }}
  .main-stage {{ flex: 1; min-height: 0; width: 100%; display: flex; align-items: center; justify-content: center; }}
  #preview {{ max-width: 96vw; max-height: 100%; object-fit: contain; border: 1px solid #333; background: #000; }}

  .controls {{ margin: 6px 0; display: flex; align-items: center; gap: 12px; font-size: 13px; flex-shrink: 0; flex-wrap: wrap; justify-content: center; }}
  button {{ background: #2a2a2a; color: #fff; border: 1px solid #555; padding: 5px 10px; border-radius: 4px; cursor: pointer; font-family: monospace