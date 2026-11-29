"""Rust Clipper — local web UI. Run: python server.py  ->  opens http://127.0.0.1:7860"""
import json, os, string, subprocess, sys, threading, time, uuid, webbrowser
from flask import Flask, jsonify, request, send_file, abort

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pipeline as P
import logging
logging.getLogger("werkzeug").setLevel(logging.ERROR)  # no request spam in the terminal

HERE = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(os.path.expanduser("~"), ".rustclipper")
os.makedirs(DATA, exist_ok=True)
SETTINGS_F, QUEUE_F = os.path.join(DATA, "settings.json"), os.path.join(DATA, "queue.json")
PORT = int(os.environ.get("CLIPPER_PORT", 7860))

DEFAULTS = {
    "count": 20, "max_len": 60, "min_gap": 6, "sensitivity": 50,
    "game_track": 0, "mic_track": 1,
    "formats": {"16x9": False, "9x16": True}, "fps60": False,
    "vertical_mode": "cam",
    "cam": {"x": 0.74, "y": 0.03, "w": 0.24, "h": 0.26, "split": 0.32},
    "death_template": "", "death_threshold": 0.8,
    "speech": False,
    "watch_folder": "", "watch": False, "out_dir": "", "v": 3,
    "badge": {"on": False, "text": "", "color": "#9146ff", "icon": "twitch", "size": 0.62, "y": -1},
    "badge_png": "",
}


def load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


_saved = load(SETTINGS_F, {})
settings = {**DEFAULTS, **_saved}
for _k in ("badge", "cam", "formats"):   # fill missing sub-keys from defaults
    settings[_k] = {**DEFAULTS[_k], **(settings.get(_k) or {})}
if _saved.get("v", 1) < 2:          # v2: adaptive length, webcam-on-top Shorts by default
    settings.update(vertical_mode="cam", min_gap=6, v=2)
    settings.pop("length", None)
if _saved.get("v", 1) < 3:          # v3: Shorts only by default
    settings.update(formats={"16x9": False, "9x16": True}, v=3)
queue = load(QUEUE_F, [])          # list of jobs
for j in queue:                     # interrupted jobs from last run
    if j["status"] in ("running",):
        j["status"] = "waiting"
lock = threading.RLock()
wake = threading.Event()
cancel_ev = threading.Event()
state = {"running": None}

try:
    import faster_whisper  # noqa
    SPEECH = True
except Exception:
    SPEECH = False


def persist():
    with lock:
        save(QUEUE_F, queue)


def find(jid):
    return next((j for j in queue if j["id"] == jid), None)


def add_job(path, auto=False):
    path = os.path.abspath(path)
    with lock:
        if any(j["path"] == path and j["status"] in ("waiting", "running") for j in queue):
            return None
        info = P.probe(path)
        j = {"id": uuid.uuid4().hex[:8], "path": path, "name": os.path.basename(path),
             "info": info, "status": "waiting", "progress": 0, "stage": "", "message": "",
             "result": None, "added": time.time(), "auto": auto, "error": ""}
        queue.insert(0, j)
        persist()
    return j


# ---------------------------------------------------------------- worker
def worker():
    while True:
        wake.wait(2); wake.clear()
        with lock:
            j = next((x for x in reversed(queue) if x["status"] == "waiting" and x.get("start")), None)
            if not j:
                continue
            j["status"] = "running"; j["error"] = ""; state["running"] = j["id"]
            opts = json.loads(json.dumps(settings))
        cancel_ev.clear()

        def report(stage, p, msg, extra=None):
            with lock:
                j["stage"], j["progress"], j["message"] = stage, round(p, 4), msg
                if extra:
                    j["result"] = {**(j["result"] or {}), **extra}

        t0 = time.time()
        try:
            res = P.process(j["path"], opts, report, cancel_ev)
            with lock:
                j["result"] = res; j["status"] = "done"; j["progress"] = 1
                j["message"] = f"Готово за {int((time.time() - t0) // 60)} хв {int(time.time() - t0) % 60} с"
        except P.Cancelled:
            with lock:
                j["status"] = "cancelled"; j["message"] = "Зупинено"
        except Exception as e:
            with lock:
                j["status"] = "error"; j["error"] = str(e)[-500:]; j["message"] = "Помилка"
        finally:
            with lock:
                state["running"] = None
            persist(); wake.set()


def watcher():
    """Pick up new recordings from the OBS folder once they stop growing."""
    seen_sizes = {}
    known = set(load(os.path.join(DATA, "seen.json"), []))
    while True:
        time.sleep(20)
        folder = settings.get("watch_folder")
        if not (settings.get("watch") and folder and os.path.isdir(folder)):
            continue
        for name in os.listdir(folder):
            p = os.path.join(folder, name)
            if os.path.splitext(name)[1].lower() not in P.VIDEO_EXT or p in known:
                continue
            try:
                st = os.stat(p)
            except OSError:
                continue
            prev = seen_sizes.get(p)
            seen_sizes[p] = st.st_size
            if prev == st.st_size and time.time() - st.st_mtime > 60:
                known.add(p); save(os.path.join(DATA, "seen.json"), sorted(known))
                j = add_job(p, auto=True)
                if j:
                    j["start"] = True; persist(); wake.set()


def mark_existing_seen(folder):
    known = set(load(os.path.join(DATA, "seen.json"), []))
    if os.path.isdir(folder):
        for n in os.listdir(folder):
            if os.path.splitext(n)[1].lower() in P.VIDEO_EXT:
                known.add(os.path.join(folder, n))
    save(os.path.join(DATA, "seen.json"), sorted(known))


# ---------------------------------------------------------------- http
app = Flask(__name__, static_folder=None)


@app.get("/")
def index():
    r = send_file(os.path.join(HERE, "static", "index.html"), max_age=0)
    r.headers["Cache-Control"] = "no-store"
    return r


@app.get("/favicon.ico")
def favicon():
    return "", 204


@app.get("/api/state")
def api_state():
    with lock:
        return jsonify({"settings": settings, "queue": queue, "running": state["running"],
                        "ffmpeg": bool(P.FFMPEG and P.FFPROBE), "speech_available": SPEECH,
                        "encoder": P._ENC, "os": os.name})


@app.post("/api/settings")
def api_settings():
    data = request.get_json(force=True) or {}
    with lock:
        if data.get("watch") and not settings.get("watch"):
            mark_existing_seen(data.get("watch_folder") or settings.get("watch_folder", ""))
        for k, v in data.items():
            if k in DEFAULTS:
                settings[k] = {**DEFAULTS[k], **v} if isinstance(DEFAULTS[k], dict) and isinstance(v, dict) else v
        save(SETTINGS_F, settings)
    return jsonify(settings)


@app.get("/api/ls")
def api_ls():
    path = request.args.get("path") or os.path.expanduser("~")
    roots = [os.path.expanduser("~")]
    if os.name == "nt":
        roots += [f"{d}:\\" for d in string.ascii_uppercase if os.path.exists(f"{d}:\\")]
    else:
        roots += [p for p in ("/Volumes",) if os.path.isdir(p)]
    try:
        items = []
        for n in sorted(os.listdir(path), key=str.lower):
            if n.startswith("."):
                continue
            p = os.path.join(path, n)
            if os.path.isdir(p):
                items.append({"name": n, "path": p, "dir": True})
            elif os.path.splitext(n)[1].lower() in P.VIDEO_EXT:
                try: size = os.path.getsize(p)
                except OSError: size = 0
                items.append({"name": n, "path": p, "dir": False, "size": size})
        return jsonify({"path": os.path.abspath(path), "parent": os.path.dirname(os.path.abspath(path)),
                        "items": items, "roots": roots})
    except Exception as e:
        return jsonify({"path": path, "parent": os.path.dirname(path), "items": [], "roots": roots,
                        "error": str(e)})


@app.post("/api/add")
def api_add():
    path = (request.get_json(force=True) or {}).get("path", "")
    if not os.path.isfile(path):
        return jsonify({"error": "Файл не знайдено"}), 400
    j = add_job(path)
    return jsonify(j or {"error": "Цей файл уже в черзі"})


@app.post("/api/start")
def api_start():
    jid = (request.get_json(force=True) or {}).get("id")
    with lock:
        for j in queue:
            if (jid is None or j["id"] == jid) and j["status"] in ("waiting", "cancelled", "error", "done"):
                if jid is None and j["status"] != "waiting":
                    continue
                j["status"] = "waiting"; j["start"] = True; j["progress"] = 0
                j["result"] = None; j["message"] = "У черзі"
        persist()
    wake.set()
    return jsonify(ok=True)


@app.post("/api/cancel")
def api_cancel():
    with lock:
        for j in queue:
            if j["status"] == "waiting" and j.get("start"):
                j["start"] = False; j["message"] = ""
    cancel_ev.set()
    return jsonify(ok=True)


@app.post("/api/remove")
def api_remove():
    jid = (request.get_json(force=True) or {}).get("id")
    with lock:
        j = find(jid)
        if j and j["status"] != "running":
            queue.remove(j); persist()
    return jsonify(ok=True)


@app.post("/api/template")
def api_template():
    f = request.files.get("file")
    if not f:
        return jsonify({"error": "no file"}), 400
    dst = os.path.join(DATA, "death_template.png")
    tmp = os.path.join(DATA, "upload_" + uuid.uuid4().hex)
    f.save(tmp)
    P.run([P.FFMPEG, "-v", "error", "-y", "-i", tmp, "-frames:v", "1", dst])
    os.remove(tmp)
    with lock:
        settings["death_template"] = dst; save(SETTINGS_F, settings)
    return jsonify(settings)


@app.post("/api/template_from_video")
def api_template_from_video():
    d = request.get_json(force=True) or {}
    j = find(d.get("id"))
    if not j:
        abort(404)
    dst = os.path.join(DATA, "death_template.png")
    P.run([P.FFMPEG, "-v", "error", "-y", "-ss", str(float(d.get("t", 0))), "-i", j["path"], "-frames:v", "1", dst])
    with lock:
        settings["death_template"] = dst; save(SETTINGS_F, settings)
    return jsonify(settings)


@app.post("/api/badge")
def api_badge():
    import base64
    data = (request.get_json(force=True) or {}).get("png", "")
    dst = os.path.join(DATA, "badge.png")
    if data.startswith("data:image/png;base64,"):
        with open(dst, "wb") as f:
            f.write(base64.b64decode(data.split(",", 1)[1]))
        with lock:
            settings["badge_png"] = dst; save(SETTINGS_F, settings)
    return jsonify(settings)


@app.get("/api/frame")
def api_frame():
    j = find(request.args.get("id"))
    if not j:
        abort(404)
    t = float(request.args.get("t", 0))
    out = os.path.join(DATA, f"frame_{j['id']}_{int(t)}.jpg")
    if not os.path.isfile(out):
        P.run([P.FFMPEG, "-v", "error", "-y", "-ss", f"{t:.2f}", "-i", j["path"], "-frames:v", "1",
               "-vf", "scale=1280:-2", "-q:v", "4", out])
    if not os.path.isfile(out):
        abort(404)
    return send_file(out, max_age=3600)


def allowed_media(path):
    path = os.path.abspath(path)
    if path in (os.path.abspath(settings.get("death_template") or "_"), os.path.abspath(settings.get("badge_png") or "_")):
        return True
    with lock:
        for j in queue:
            r = j.get("result") or {}
            if r.get("out_dir") and path.startswith(os.path.abspath(r["out_dir"])):
                return True
    return False


@app.get("/media")
def media():
    p = request.args.get("path", "")
    if not (allowed_media(p) and os.path.isfile(p)):
        abort(404)
    return send_file(p, conditional=True, max_age=0)


@app.post("/api/open")
def api_open():
    p = (request.get_json(force=True) or {}).get("path", "")
    if not os.path.exists(p):
        return jsonify({"error": "not found"}), 404
    if os.name == "nt":
        if os.path.isfile(p):
            subprocess.Popen(["explorer", "/select,", p])
        else:
            os.startfile(p)
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", p] if os.path.isfile(p) else ["open", p])
    else:
        subprocess.Popen(["xdg-open", p if os.path.isdir(p) else os.path.dirname(p)])
    return jsonify(ok=True)


def main():
    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=watcher, daemon=True).start()
    threading.Thread(target=P.pick_encoder, daemon=True).start()
    if not os.environ.get("CLIPPER_NO_BROWSER"):
        threading.Timer(1.0, lambda: webbrowser.open(f"http://127.0.0.1:{PORT}")).start()
    try:
        print(f"Rust Clipper: http://127.0.0.1:{PORT}  (закрий це вікно, щоб вимкнути)")
    except Exception:
        print(f"Rust Clipper: http://127.0.0.1:{PORT}")
    app.run(host="127.0.0.1", port=PORT, threaded=True, use_reloader=False)


if __name__ == "__main__":
    main()
