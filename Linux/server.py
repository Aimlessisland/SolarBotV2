import base64
import glob
import gzip
import html
import http.server
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import urllib.parse
from collections import OrderedDict
from http import HTTPStatus

try:
    import cv2
except ImportError:
    cv2 = None

PORT = 1711
POLL_MS = 1000
MAX_STRIP_ITEMS = 50
CACHE_MAX = 400
IMG_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif")
_SPLIT_RE = re.compile(r"(\d+)")

_thumb_cache = OrderedDict()
_preview_cache = OrderedDict()

_train_status = {
    "running": False,
    "log": "Idle. Label your white border polygons, then click 'Train & Export ONNX'.",
}


def natural_key(text):
    return [int(c) if c.isdigit() else c.lower() for c in _SPLIT_RE.split(text)]


def file_version_tag(st):
    return f"{st.st_mtime_ns}_{st.st_size}"


def find_solarbot_root(serve_root):
    """Locate SolarBotV2/Linux/solarBot strictly within serve_root without creating anything."""
    serve_root = os.path.realpath(serve_root)
    if os.path.basename(serve_root) == "solarBot":
        return serve_root
    for rel in ("Linux/solarBot", "SolarBotV2/Linux/solarBot", "solarBot"):
        candidate = os.path.realpath(os.path.join(serve_root, rel))
        if os.path.isdir(candidate):
            return candidate
    return None


def is_inside_solarbot_fs(serve_root, fs_dir):
    """True if the real filesystem directory being viewed IS solarBot or inside it."""
    sb_root = find_solarbot_root(serve_root)
    if not sb_root:
        return False
    real_dir = os.path.realpath(fs_dir)
    return real_dir == sb_root or real_dir.startswith(sb_root + os.sep)


def get_resized_image(fs_path, max_w, quality, cache_dict):
    if cv2 is None:
        return None, None
    try:
        st = os.stat(fs_path)
    except OSError:
        return None, None

    key = (fs_path, st.st_mtime_ns, st.st_size, max_w, quality)
    cached = cache_dict.get(key)
    if cached is not None:
        cache_dict.move_to_end(key)
        return cached

    img = cv2.imread(fs_path)
    if img is None:
        return None, None

    h, w = img.shape[:2]
    if w > max_w:
        new_h = max(1, int(h * (max_w / w)))
        img = cv2.resize(img, (max_w, new_h), interpolation=cv2.INTER_AREA)

    ok, buf = cv2.imencode(".webp", img, [int(cv2.IMWRITE_WEBP_QUALITY), quality])
    mime = "image/webp"
    if not ok:
        ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
        mime = "image/jpeg"
    if not ok:
        return None, None

    result = (buf.tobytes(), mime)
    cache_dict[key] = result
    if len(cache_dict) > CACHE_MAX:
        cache_dict.popitem(last=False)
    return result


def _run_training_job(sb_root):
    _train_status["running"] = True
    _train_status["log"] = f"Working strictly inside: {sb_root}\n"
    try:
        bank_dir = os.path.join(sb_root, "training_bank")
        ds_dir = os.path.join(sb_root, "moon_ds")
        ai_dir = os.path.join(sb_root, "ai_data")

        if not os.path.isdir(bank_dir):
            _train_status["log"] += "[ERROR] training_bank/ does not exist inside solarBot yet.\n"
            return

        shutil.rmtree(ds_dir, ignore_errors=True)
        os.makedirs(os.path.join(ds_dir, "images", "train"), exist_ok=True)
        os.makedirs(os.path.join(ds_dir, "labels", "train"), exist_ok=True)
        os.makedirs(ai_dir, exist_ok=True)

        imgs = sorted(glob.glob(os.path.join(bank_dir, "**", "*.jpg"), recursive=True))
        paired = 0
        for idx, img_path in enumerate(imgs):
            txt_path = os.path.splitext(img_path)[0] + ".txt"
            if os.path.exists(txt_path) and os.path.getsize(txt_path) > 0:
                out_name = f"frame_{idx:04d}"
                shutil.copy(img_path, os.path.join(ds_dir, "images", "train", f"{out_name}.jpg"))
                shutil.copy(txt_path, os.path.join(ds_dir, "labels", "train", f"{out_name}.txt"))
                paired += 1

        _train_status["log"] += f"Found {paired} labeled image pairs inside training_bank/.\n"
        if paired == 0:
            _train_status["log"] += "[ERROR] No labeled .txt files found! Label your images first.\n"
            return

        yaml_path = os.path.join(ds_dir, "dataset.yaml")
        with open(yaml_path, "w") as f:
            f.write(f"path: {ds_dir}\ntrain: images/train\nval: images/train\nnames:\n  0: panel_border\n")

        train_script = (
            "import os; from ultralytics import YOLO; "
            f"m = YOLO({repr(os.path.join(sb_root, 'yolov8n-seg.pt'))}); "
            f"m.train(data={repr(yaml_path)}, epochs=80, imgsz=320, batch=4, device='cpu', hsv_v=0.5, degrees=12.0, fliplr=0.0); "
            "p = m.export(format='onnx', imgsz=320); "
            f"os.replace(p, {repr(os.path.join(ai_dir, 'line_cleaner.onnx'))}); "
            "print('[SUCCESS] Saved ai_data/line_cleaner.onnx')"
        )
        proc = subprocess.Popen(
            ["python3", "-c", train_script],
            cwd=sb_root,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        for line in proc.stdout:
            _train_status["log"] += line
        proc.wait()
    except Exception as e:
        _train_status["log"] += f"\n[ERROR] {e}\n"
    finally:
        _train_status["running"] = False


STUDIO_HTML = """<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>SolarBot AI Label & Train Studio</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { background: #121212; color: #eee; font-family: monospace; min-height: 100vh; display: flex; flex-direction: column; align-items: center; padding: 12px; }
  .bar { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; background: #1e1e1e; padding: 10px 14px; border-radius: 6px; border: 1px solid #333; margin-bottom: 10px; width: 100%; max-width: 1150px; }
  select, button { background: #2a2a2a; color: #fff; border: 1px solid #555; padding: 6px 11px; border-radius: 4px; cursor: pointer; font-family: monospace; font-size: 13px; }
  button:hover { background: #3d3d3d; }
  button:disabled { opacity: 0.45; cursor: not-allowed; }
  .b-blue { background: #1d4ed8; border-color: #3b82f6; }
  .b-green { background: #15803d; border-color: #22c55e; }
  .b-yellow { background: #a16207; border-color: #eab308; }
  .b-red { background: #991b1b; border-color: #ef4444; }
  .b-purple { background: #6b21a8; border-color: #a855f7; }
  a.back { text-decoration: none; background: #263238; color: #80cbc4; border: 1px solid #37474f; padding: 6px 10px; border-radius: 4px; font-size: 13px; }
  canvas { border: 2px solid #444; border-radius: 4px; cursor: crosshair; max-width: 96vw; background: #000; }
  .hint { color: #aaa; font-size: 12px; margin: 8px 0; text-align: center; }
  pre { background: #090d16; color: #38bdf8; padding: 10px; border-radius: 6px; width: 100%; max-width: 1150px; max-height: 170px; overflow-y: auto; font-size: 12px; border: 1px solid #333; white-space: pre-wrap; }
</style>
</head>
<body>
  <div class="bar">
    <a class="back" href="../">⬅ Back</a>
    <select id="folderSel" onchange="loadFolder()"></select>
    <button class="b-blue" onclick="importForward()">+ Import imgForward/</button>
    <button onclick="prevImg()">◀ Prev</button>
    <span id="counter" style="min-width:190px; text-align:center; font-weight:bold;">0 / 0</span>
    <button onclick="nextImg()">Next ▶</button>
    <button class="b-yellow" onclick="undoPoint()">Undo (Z)</button>
    <button class="b-red" onclick="clearAll()">Clear (C)</button>
    <button class="b-green" onclick="saveAndNext()">Save & Next (Enter)</button>
    <button class="b-purple" id="trainBtn" onclick="startTrain()">⚡ Train & Export ONNX</button>
  </div>

  <canvas id="canvas"></canvas>

  <div class="hint">
    <b>Left-click</b> corners around the white border tape • <b>Right-click</b> (or <b>N</b>) to finish one strip & start a 2nd strip (front edge) • <b>Enter</b> to save & advance.
  </div>

  <pre id="logBox">Loading status...</pre>

<script>
let files = [];
let idx = 0;
let polygons = [[]];
let img = new Image();
const canvas = document.getElementById("canvas");
const ctx = canvas.getContext("2d");

async function refreshFolders(selectVal) {
  const res = await fetch("/__ai_folders__");
  const folders = await res.json();
  const sel = document.getElementById("folderSel");
  sel.innerHTML = folders.map(f => `<option value="${f}">${f}</option>`).join("");
  if (selectVal && folders.includes(selectVal)) sel.value = selectVal;
  await loadFolder();
}

async function loadFolder() {
  const folder = document.getElementById("folderSel").value;
  if (!folder) {
    document.getElementById("counter").innerText = "No folder yet (click + Import)";
    return;
  }
  const res = await fetch("/__ai_list__?folder=" + encodeURIComponent(folder));
  files = await res.json();
  if (files.length > 0) loadIdx(0);
  else {
    document.getElementById("counter").innerText = "0 / 0 (Empty)";
    ctx.clearRect(0, 0, canvas.width, canvas.height);
  }
}

async function loadIdx(i) {
  idx = Math.max(0, Math.min(files.length - 1, i));
  const item = files[idx];
  const folder = document.getElementById("folderSel").value;
  const tag = item.labeled ? " [LABELED]" : " [UNLABELED]";
  const counterEl = document.getElementById("counter");
  counterEl.innerText = `${idx + 1}/${files.length}: ${item.name}${tag}`;
  counterEl.style.color = item.labeled ? "#4ade80" : "#ffd54f";

  const lblRes = await fetch(`/__ai_label__?folder=${encodeURIComponent(folder)}&file=${encodeURIComponent(item.name)}`);
  polygons = await lblRes.json();
  if (!polygons || polygons.length === 0) polygons = [[]];
  else polygons.push([]);

  img.onload = () => {
    canvas.width = img.naturalWidth;
    canvas.height = img.naturalHeight;
    draw();
  };
  img.src = `/__ai_img__?folder=${encodeURIComponent(folder)}&file=${encodeURIComponent(item.name)}&t=${Date.now()}`;
}

function draw() {
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  ctx.drawImage(img, 0, 0);
  polygons.forEach(poly => {
    if (poly.length === 0) return;
    ctx.beginPath();
    ctx.moveTo(poly[0].x, poly[0].y);
    for (let i = 1; i < poly.length; i++) ctx.lineTo(poly[i].x, poly[i].y);
    if (poly.length >= 3) ctx.closePath();
    ctx.fillStyle = "rgba(34, 197, 94, 0.35)";
    ctx.fill();
    ctx.lineWidth = 2;
    ctx.strokeStyle = "#22c55e";
    ctx.stroke();
    poly.forEach(pt => {
      ctx.fillStyle = "#ef4444";
      ctx.beginPath();
      ctx.arc(pt.x, pt.y, 4, 0, Math.PI * 2);
      ctx.fill();
    });
  });
}

canvas.addEventListener("mousedown", (e) => {
  if (e.button === 2) {
    if (polygons[polygons.length - 1].length >= 3) polygons.push([]);
    draw();
    return;
  }
  const rect = canvas.getBoundingClientRect();
  const x = (e.clientX - rect.left) * (canvas.width / rect.width);
  const y = (e.clientY - rect.top) * (canvas.height / rect.height);
  polygons[polygons.length - 1].push({ x, y });
  draw();
});
canvas.addEventListener("contextmenu", e => e.preventDefault());

function undoPoint() {
  let cur = polygons[polygons.length - 1];
  if (cur.length === 0 && polygons.length > 1) {
    polygons.pop();
    cur = polygons[polygons.length - 1];
  }
  cur.pop();
  draw();
}

function clearAll() {
  polygons = [[]];
  draw();
}

async function saveAndNext() {
  if (files.length === 0) return;
  const folder = document.getElementById("folderSel").value;
  const valid = polygons.filter(p => p.length >= 3);
  await fetch("/__ai_save__", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      folder,
      file: files[idx].name,
      width: canvas.width,
      height: canvas.height,
      polygons: valid
    })
  });
  files[idx].labeled = valid.length > 0;
  if (idx < files.length - 1) loadIdx(idx + 1);
  else loadIdx(idx);
}

async function importForward() {
  const spot = prompt("Folder name inside solarBot/training_bank/ (e.g. run1, blue_mat):", "run1");
  if (!spot) return;
  const res = await fetch("/__ai_import__?spot=" + encodeURIComponent(spot));
  const data = await res.json();
  if (data.error) { alert(data.error); return; }
  alert(`Copied ${data.copied} images from solarBot/imgForward/ into solarBot/training_bank/${spot}/`);
  await refreshFolders("training_bank/" + spot);
}

async function startTrain() {
  if (!confirm("Train YOLOv8n-seg on labeled images inside solarBot/training_bank/ and export solarBot/ai_data/line_cleaner.onnx?")) return;
  await fetch("/__ai_train__", { method: "POST" });
}

setInterval(async () => {
  try {
    const res = await fetch("/__ai_train_status__");
    const data = await res.json();
    const box = document.getElementById("logBox");
    box.innerText = data.log;
    box.scrollTop = box.scrollHeight;
    document.getElementById("trainBtn").disabled = data.running;
  } catch (_) {}
}, 1500);

function prevImg() { loadIdx(idx - 1); }
function nextImg() { loadIdx(idx + 1); }

document.addEventListener("keydown", (e) => {
  if (e.key === "Enter") saveAndNext();
  else if (e.key.toLowerCase() === "z") undoPoint();
  else if (e.key.toLowerCase() === "c") clearAll();
  else if (e.key.toLowerCase() === "n") {
    if (polygons[polygons.length - 1].length >= 3) polygons.push([]);
    draw();
  }
});

refreshFolders();
</script>
</body>
</html>
"""


class FastGalleryHandler(http.server.SimpleHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    timeout = 5

    def log_message(self, format, *args):
        pass

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError, socket.timeout, TimeoutError):
            self.close_connection = True

    def copyfile(self, source, outputfile):
        try:
            super().copyfile(source, outputfile)
        except (BrokenPipeError, ConnectionResetError, socket.timeout, TimeoutError):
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

    def _safe_solarbot_subdir(self, rel_folder):
        """Strictly resolve paths ONLY inside SolarBotV2/Linux/solarBot."""
        sb_root = find_solarbot_root(self.directory)
        if not sb_root:
            return None
        target = os.path.abspath(os.path.join(sb_root, rel_folder.lstrip("/")))
        if target != sb_root and not target.startswith(sb_root + os.sep):
            return None
        return target

    def _scan_dir(self, fs_path):
        dirs, images, other_files = [], [], []
        with os.scandir(fs_path) as it:
            for entry in it:
                name = entry.name
                try:
                    if entry.is_dir():
                        dirs.append(name)
                    elif name.lower().endswith(IMG_EXTS):
                        st = entry.stat()
                        if st.st_size > 0:
                            images.append((name, file_version_tag(st)))
                    else:
                        other_files.append(name)
                except OSError:
                    continue
        dirs.sort(key=natural_key)
        images.sort(key=lambda item: natural_key(item[0]))
        other_files.sort(key=natural_key)
        return dirs, images, other_files

    def _send_bytes(self, data, content_type, cache_control="no-store", allow_gzip=False):
        try:
            use_gzip = allow_gzip and "gzip" in self.headers.get("Accept-Encoding", "")
            if use_gzip:
                data = gzip.compress(data, compresslevel=5)

            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", cache_control)
            if use_gzip:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, socket.timeout, TimeoutError):
            self.close_connection = True

    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)
        qs = urllib.parse.parse_qs(parsed.query)

        # Studio UI route (only works if SolarBotV2/Linux/solarBot exists; creates NO folders on load)
        if parsed.path.endswith("/ai_studio"):
            if not find_solarbot_root(self.directory):
                self.send_error(HTTPStatus.NOT_FOUND, "SolarBotV2/Linux/solarBot not found")
                return
            self._send_bytes(
                STUDIO_HTML.encode("utf-8"), "text/html; charset=utf-8", "no-store", allow_gzip=True
            )
            return

        if parsed.path == "/__ai_folders__":
            sb_root = find_solarbot_root(self.directory)
            folders = []
            if sb_root:
                bank_dir = os.path.join(sb_root, "training_bank")
                if os.path.isdir(bank_dir):
                    for sub in sorted(os.listdir(bank_dir), key=natural_key):
                        if os.path.isdir(os.path.join(bank_dir, sub)):
                            folders.append(f"training_bank/{sub}")
                if os.path.isdir(os.path.join(sb_root, "imgForward")):
                    folders.append("imgForward")
            self._send_bytes(json.dumps(folders).encode("utf-8"), "application/json")
            return

        if parsed.path == "/__ai_list__":
            folder = qs.get("folder", [""])[0]
            target = self._safe_solarbot_subdir(folder)
            items = []
            if target and os.path.isdir(target):
                names = [
                    n for n in os.listdir(target)
                    if n.lower().endswith(IMG_EXTS) and os.path.isfile(os.path.join(target, n))
                ]
                names.sort(key=natural_key)
                for n in names:
                    txt = os.path.join(target, os.path.splitext(n)[0] + ".txt")
                    labeled = os.path.exists(txt) and os.path.getsize(txt) > 0
                    items.append({"name": n, "labeled": labeled})
            self._send_bytes(json.dumps(items).encode("utf-8"), "application/json")
            return

        if parsed.path == "/__ai_label__":
            folder = qs.get("folder", [""])[0]
            fname = os.path.basename(qs.get("file", [""])[0])
            target = self._safe_solarbot_subdir(folder)
            polys = []
            if target and fname and cv2 is not None:
                img_path = os.path.join(target, fname)
                txt_path = os.path.join(target, os.path.splitext(fname)[0] + ".txt")
                if os.path.exists(txt_path) and os.path.exists(img_path):
                    im = cv2.imread(img_path)
                    if im is not None:
                        h, w = im.shape[:2]
                        with open(txt_path) as f:
                            for line in f:
                                parts = line.strip().split()
                                if len(parts) >= 7:
                                    c = list(map(float, parts[1:]))
                                    polys.append(
                                        [{"x": c[i] * w, "y": c[i + 1] * h} for i in range(0, len(c), 2)]
                                    )
            self._send_bytes(json.dumps(polys).encode("utf-8"), "application/json")
            return

        if parsed.path == "/__ai_img__":
            folder = qs.get("folder", [""])[0]
            fname = os.path.basename(qs.get("file", [""])[0])
            target = self._safe_solarbot_subdir(folder)
            fpath = os.path.join(target, fname) if target and fname else ""
            if fpath and os.path.isfile(fpath):
                with open(fpath, "rb") as f:
                    self._send_bytes(f.read(), "image/jpeg", "no-store")
            else:
                self.send_error(HTTPStatus.NOT_FOUND, "Image not found")
            return

        if parsed.path == "/__ai_import__":
            sb_root = find_solarbot_root(self.directory)
            if not sb_root:
                self._send_bytes(json.dumps({"error": "solarBot folder not found"}).encode("utf-8"), "application/json")
                return
            spot = "".join(c for c in qs.get("spot", ["run1"])[0] if c.isalnum() or c in ("_", "-")) or "run1"
            dest = os.path.join(sb_root, "training_bank", spot)
            os.makedirs(dest, exist_ok=True)
            fwd = os.path.join(sb_root, "imgForward")
            copied = 0
            if os.path.isdir(fwd):
                for p in sorted(glob.glob(os.path.join(fwd, "front_*.jpg"))):
                    shutil.copy(p, os.path.join(dest, os.path.basename(p)))
                    copied += 1
            self._send_bytes(json.dumps({"copied": copied}).encode("utf-8"), "application/json")
            return

        if parsed.path == "/__ai_train_status__":
            self._send_bytes(json.dumps(_train_status).encode("utf-8"), "application/json")
            return

        if parsed.path == "/__list__":
            target_url = qs.get("path", ["/"])[0]
            fs_path = self.translate_path(target_url)
            try:
                _, images, _ = self._scan_dir(fs_path)
            except OSError:
                self.send_error(HTTPStatus.NOT_FOUND, "Cannot list directory")
                return

            payload = json.dumps(
                [{"name": n, "url": urllib.parse.quote(n), "v": v} for n, v in images]
            ).encode("utf-8")
            self._send_bytes(payload, "application/json", "no-store", allow_gzip=True)
            return

        if parsed.path == "/__batch_thumbs__":
            folder_url = qs.get("path", ["/"])[0]
            names = qs.get("files", [""])[0].split(",")
            root_dir = os.path.abspath(self.directory)
            base_dir = os.path.abspath(self.translate_path(folder_url))

            packed = {}
            if base_dir.startswith(root_dir):
                for name in names[:MAX_STRIP_ITEMS]:
                    if not name:
                        continue
                    fs_path = os.path.abspath(os.path.join(base_dir, name))
                    if fs_path.startswith(base_dir + os.sep) and os.path.isfile(fs_path):
                        raw, mime = get_resized_image(
                            fs_path, max_w=140, quality=55, cache_dict=_thumb_cache
                        )
                        if raw:
                            packed[name] = (
                                f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"
                            )

            payload = json.dumps(packed).encode("utf-8")
            self._send_bytes(payload, "application/json", "no-store", allow_gzip=True)
            return

        if parsed.path == "/__view__":
            target_url = qs.get("file", [""])[0]
            raw_mode = qs.get("raw", ["0"])[0] == "1"
            root_dir = os.path.abspath(self.directory)
            fs_path = os.path.abspath(self.translate_path(target_url))

            if not fs_path.startswith(root_dir + os.sep) or not os.path.isfile(fs_path):
                self.send_error(HTTPStatus.NOT_FOUND, "File not found")
                return

            if not raw_mode:
                comp_bytes, mime = get_resized_image(
                    fs_path, max_w=800, quality=68, cache_dict=_preview_cache
                )
                if comp_bytes is not None:
                    self._send_bytes(comp_bytes, mime, "no-store", allow_gzip=False)
                    return

            self.path = target_url
            super().do_GET()
            return

        super().do_GET()

    def end_headers(self):
        if self.path.lower().endswith(IMG_EXTS):
            self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def do_POST(self):
        parsed = urllib.parse.urlsplit(self.path)

        if parsed.path == "/__ai_save__":
            content_len = int(self.headers.get("Content-Length", 0))
            raw_body = self.rfile.read(content_len) if content_len > 0 else b"{}"
            try:
                data = json.loads(raw_body.decode("utf-8"))
            except Exception:
                self.send_error(HTTPStatus.BAD_REQUEST, "Invalid JSON")
                return

            target = self._safe_solarbot_subdir(data.get("folder", ""))
            fname = os.path.basename(data.get("file", ""))
            if not target or not os.path.isdir(target) or not fname:
                self.send_error(HTTPStatus.BAD_REQUEST, "Invalid target inside solarBot")
                return

            w, h = float(data["width"]), float(data["height"])
            txt_path = os.path.join(target, os.path.splitext(fname)[0] + ".txt")
            lines = []
            for poly in data.get("polygons", []):
                if len(poly) >= 3:
                    coords = " ".join(f"{pt['x'] / w:.6f} {pt['y'] / h:.6f}" for pt in poly)
                    lines.append(f"0 {coords}")
            with open(txt_path, "w") as f:
                f.write("\n".join(lines))

            self._send_bytes(b'{"ok":true}', "application/json", "no-store")
            return

        if parsed.path == "/__ai_train__":
            sb_root = find_solarbot_root(self.directory)
            if sb_root and not _train_status["running"]:
                threading.Thread(
                    target=_run_training_job, args=(sb_root,), daemon=True
                ).start()
            self._send_bytes(b'{"started":true}', "application/json", "no-store")
            return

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
            _preview_cache.clear()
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

        # Only show AI Studio button when inside SolarBotV2/Linux/solarBot (or its subfolders)
        in_sb = is_inside_solarbot_fs(self.directory, path)
        base_url = rel_path if rel_path.endswith("/") else rel_path + "/"
        studio_btn_html = (
            f'<a class="studio-btn" href="{base_url}ai_studio">🏷️ AI Label & Train Studio</a>'
            if in_sb
            else ""
        )

        clear_btn_html = (
            '<button class="danger" onclick="clearFolder()">🗑️ Clear Content</button>'
            if rel_path != "/"
            else ""
        )

        img_data = json.dumps(
            [{"name": name, "url": urllib.parse.quote(name), "v": v} for name, v in images]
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
  .studio-btn {{ text-decoration: none; background: #4c1d95; color: #e9d5ff; border: 1px solid #a855f7; padding: 4px 10px; border-radius: 4px; font-size: 12px; }}
  .studio-btn:hover {{ background: #5b21b6; }}

  #viewer {{ flex: 1; min-height: 0; display: none; flex-direction: column; align-items: center; justify-content: space-between; padding: 8px 10px 6px; }}
  .main-stage {{ flex: 1; min-height: 0; width: 100%; display: flex; align-items: center; justify-content: center; }}
  #preview {{ max-width: 96vw; max-height: 100%; object-fit: contain; border: 1px solid #333; background: #000; }}

  .controls {{ margin: 6px 0; display: flex; align-items: center; gap: 10px; font-size: 13px; flex-shrink: 0; flex-wrap: wrap; justify-content: center; }}
  button {{ background: #2a2a2a; color: #fff; border: 1px solid #555; padding: 5px 10px; border-radius: 4px; cursor: pointer; font-family: monospace; }}
  button:hover {{ background: #3d3d3d; }}
  button.danger {{ background: #7f1d1d; border-color: #ef4444; color: #fecaca; padding: 4px 10px; font-size: 12px; }}
  button.danger:hover {{ background: #991b1b; }}
  #info {{ color: #ffd54f; }}

  #thumb-strip {{
    width: 100%;
    height: 76px;
    background: #181818;
    border-top: 1px solid #333;
    padding: 6px 8px;
    display: flex;
    align-items: center;
    gap: 6px;
    overflow-x: auto;
    overflow-y: hidden;
    flex-shrink: 0;
  }}
  .thumb-item {{
    position: relative;
    height: 58px;
    min-width: 84px;
    max-width: 84px;
    border: 2px solid #333;
    border-radius: 4px;
    overflow: hidden;
    cursor: pointer;
    background: #000;
    flex-shrink: 0;
    opacity: 0.65;
  }}
  .thumb-item:hover {{ opacity: 0.95; border-color: #888; }}
  .thumb-item.active {{ opacity: 1; border-color: #ffd54f; box-shadow: 0 0 6px rgba(255, 213, 79, 0.5); }}
  .thumb-item img {{ width: 100%; height: 100%; object-fit: cover; display: block; }}
  .thumb-num {{
    position: absolute;
    bottom: 1px;
    right: 3px;
    background: rgba(0, 0, 0, 0.75);
    color: #fff;
    font-size: 10px;
    padding: 0 3px;
    border-radius: 2px;
    pointer-events: none;
  }}
</style>
</head>
<body>
  <header>
    <div class="topbar">
      <div class="path">{title}</div>
      <div style="display:flex; gap:8px; align-items:center;">
        {studio_btn_html}
        {clear_btn_html}
      </div>
    </div>
    <div class="links">{''.join(nav_links)}</div>
  </header>
  <div id="viewer">
    <div class="main-stage">
      <img id="preview" src="" alt="">
    </div>
    <div class="controls">
      <button onclick="step(-1)">◀ Prev</button>
      <span id="info"></span>
      <button onclick="step(1)">Next ▶</button>
      <label style="color:#aaa;"><input type="checkbox" id="followLatest" checked> Auto-Latest</label>
      <label style="color:#aaa;"><input type="checkbox" id="rawHQ" onchange="show(idx, false)"> Full-Res</label>
    </div>
    <div id="thumb-strip"></div>
  </div>
<script>
  let images = {img_data};
  let stripStart = 0;
  let idx = 0;
  let isHoveringStrip = false;
  let pollingBusy = false;
  const thumbDataCache = new Map();

  const stripEl = document.getElementById("thumb-strip");
  const viewerEl = document.getElementById("viewer");
  const previewEl = document.getElementById("preview");
  const infoEl = document.getElementById("info");
  const followEl = document.getElementById("followLatest");
  const rawHQEl = document.getElementById("rawHQ");

  function baseDirUrl() {{
    return window.location.pathname.endsWith("/")
      ? window.location.pathname
      : window.location.pathname + "/";
  }}

  function cacheKey(item) {{
    return `${{item.name}}::${{item.v}}`;
  }}

  async function fetchBatchThumbs(sliceItems) {{
    const missing = sliceItems.filter(it => !thumbDataCache.has(cacheKey(it))).map(it => it.name);
    if (!missing.length) return;
    try {{
      const url = `/__batch_thumbs__?path=${{encodeURIComponent(baseDirUrl())}}&files=${{encodeURIComponent(missing.join(","))}}&t=${{Date.now()}}`;
      const res = await fetch(url, {{ cache: "no-store" }});
      if (!res.ok) return;
      const packed = await res.json();
      for (const it of sliceItems) {{
        if (packed[it.name]) {{
          thumbDataCache.set(cacheKey(it), packed[it.name]);
        }}
      }}
    }} catch (_) {{}}
  }}

  async function buildThumbnails() {{
    stripStart = Math.max(0, images.length - {MAX_STRIP_ITEMS});
    const slice = images.slice(stripStart);
    await fetchBatchThumbs(slice);

    stripEl.innerHTML = "";
    const frag = document.createDocumentFragment();
    slice.forEach((item, offset) => {{
      const realIdx = stripStart + offset;
      const box = document.createElement("div");
      box.className = "thumb-item";
      box.title = item.name;
      box.onclick = () => {{ followEl.checked = false; show(realIdx, true); }};

      const img = document.createElement("img");
      img.src = thumbDataCache.get(cacheKey(item)) || `${{item.url}}?v=${{item.v}}`;
      img.alt = item.name;

      const badge = document.createElement("span");
      badge.className = "thumb-num";
      badge.textContent = realIdx + 1;

      box.appendChild(img);
      box.appendChild(badge);
      frag.appendChild(box);
    }});
    stripEl.appendChild(frag);
  }}

  function show(i, centerThumb = true) {{
    if (!images.length) return;
    idx = (i + images.length) % images.length;
    const item = images[idx];

    const rawFlag = rawHQEl.checked ? "1" : "0";
    previewEl.src = `/__view__?file=${{encodeURIComponent(baseDirUrl() + item.name)}}&raw=${{rawFlag}}&v=${{item.v}}`;
    infoEl.textContent = `[ ${{idx + 1}} / ${{images.length}} ]  ${{item.name}}`;

    const prevActive = stripEl.querySelector(".thumb-item.active");
    if (prevActive) prevActive.classList.remove("active");

    const currThumb = stripEl.children[idx - stripStart];
    if (currThumb) {{
      currThumb.classList.add("active");
      if (centerThumb && !isHoveringStrip) {{
        currThumb.scrollIntoView({{ behavior: "smooth", inline: "center", block: "nearest" }});
      }}
    }}
  }}

  function step(delta) {{
    followEl.checked = false;
    show(idx + delta, true);
  }}

  async function pollImages() {{
    if (pollingBusy) return;
    pollingBusy = true;
    try {{
      const ctrl = new AbortController();
      const timer = setTimeout(() => ctrl.abort(), 3000);
      const res = await fetch(`/__list__?path=${{encodeURIComponent(window.location.pathname)}}&t=${{Date.now()}}`, {{
        signal: ctrl.signal,
        cache: "no-store"
      }});
      clearTimeout(timer);
      if (!res.ok) return;

      const latest = await res.json();
      const changed = latest.length !== images.length ||
        (latest.length > 0 && (
          latest[latest.length - 1].name !== images[images.length - 1].name ||
          latest[latest.length - 1].v !== images[images.length - 1].v
        ));
      if (!changed) return;

      const wasAtEnd = followEl.checked || idx >= images.length - 1;
      images = latest;
      await buildThumbnails();

      if (images.length > 0) {{
        viewerEl.style.display = "flex";
        show(wasAtEnd ? images.length - 1 : Math.min(idx, images.length - 1), wasAtEnd);
      }} else {{
        viewerEl.style.display = "none";
      }}
    }} catch (_) {{}} finally {{
      pollingBusy = false;
    }}
  }}

  async function clearFolder() {{
    const folderName = decodeURIComponent(window.location.pathname);
    if (!confirm(`Delete all files inside "${{folderName}}"? (The folder itself will stay)`)) return;

    try {{
      const res = await fetch("/__clear_folder__", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify({{ path: window.location.pathname }})
      }});
      if (res.ok) {{
        images = [];
        thumbDataCache.clear();
        stripEl.innerHTML = "";
        viewerEl.style.display = "none";
      }} else {{
        alert("Failed to clear content: " + (await res.text()));
      }}
    }} catch (err) {{
      alert("Error clearing content: " + err);
    }}
  }}

  stripEl.addEventListener("wheel", (e) => {{
    if (e.deltaY !== 0) {{
      e.preventDefault();
      stripEl.scrollLeft += e.deltaY * 1.5;
    }}
  }}, {{ passive: false }});

  stripEl.addEventListener("mouseenter", () => {{ isHoveringStrip = true; }});
  stripEl.addEventListener("mouseleave", () => {{ isHoveringStrip = false; }});

  (async () => {{
    if (images.length > 0) {{
      viewerEl.style.display = "flex";
      await buildThumbnails();
      show(images.length - 1, true);
    }}
  }})();

  setInterval(pollImages, {POLL_MS});

  document.addEventListener("keydown", (e) => {{
    if (e.key === "ArrowRight" || e.key === "d" || e.key === "D") step(1);
    else if (e.key === "ArrowLeft" || e.key === "a" || e.key === "A") step(-1);
    else if (e.key === "Home") {{ followEl.checked = false; show(0, true); }}
    else if (e.key === "End") {{ followEl.checked = true; show(images.length - 1, true); }}
    else if (e.key === "Backspace" && "{rel_path}" !== "/") window.location.href = "../";
  }});
</script>
</body>
</html>"""

        encoded = page.encode("utf-8", "surrogateescape")
        self._send_bytes(encoded, "text/html; charset=utf-8", "no-store", allow_gzip=True)
        return None


class FastHTTPServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


if __name__ == "__main__":
    with FastHTTPServer(("0.0.0.0", PORT), FastGalleryHandler) as httpd:
        print(f"Serving compressed UI on http://0.0.0.0:{PORT}/ (cv2={'ON' if cv2 else 'OFF'})")
        httpd.serve_forever()