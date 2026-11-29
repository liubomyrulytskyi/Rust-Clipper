"""Stream Clipper pipeline: find highlight moments in a long stream recording
and export them as 16:9 and 9:16 clips. Pure ffmpeg + numpy, no cloud."""
import json, os, re, shutil, subprocess, sys, threading, time
import numpy as np

VIDEO_EXT = {".mp4", ".mkv", ".mov", ".flv", ".ts", ".webm", ".avi"}
SR = 8000          # audio analysis sample rate
WIN = 0.5          # seconds per loudness window
NO_WINDOW = 0x08000000 if os.name == "nt" else 0  # hide console windows on Windows


# ---------------------------------------------------------------- binaries
def _bin(name):
    exe = name + (".exe" if os.name == "nt" else "")
    cands = []
    if getattr(sys, "frozen", False):
        cands.append(os.path.join(getattr(sys, "_MEIPASS", ""), "bin", exe))
        cands.append(os.path.join(os.path.dirname(sys.executable), "bin", exe))
    cands.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "bin", exe))
    for c in cands:
        if os.path.isfile(c):
            return c
    found = shutil.which(name)
    for extra in ("/opt/homebrew/bin", "/usr/local/bin"):
        if not found and os.path.isfile(os.path.join(extra, name)):
            found = os.path.join(extra, name)
    return found


FFMPEG, FFPROBE = _bin("ffmpeg"), _bin("ffprobe")


def run(args, **kw):
    return subprocess.run(args, capture_output=True, creationflags=NO_WINDOW, **kw)


def popen(args, **kw):
    return subprocess.Popen(args, creationflags=NO_WINDOW, **kw)


# ---------------------------------------------------------------- probing
def probe(path):
    r = run([FFPROBE, "-v", "error", "-show_entries",
             "format=duration:stream=index,codec_type,width,height,r_frame_rate:stream_tags=title,handler_name",
             "-of", "json", path])
    info = json.loads(r.stdout or b"{}")
    streams = info.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video"), {})
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    names = []
    for i, s in enumerate(audio):
        t = s.get("tags", {})
        names.append(t.get("title") or t.get("handler_name") or f"Трек {i + 1}")
    return {"duration": float(info.get("format", {}).get("duration", 0) or 0),
            "width": v.get("width", 0), "height": v.get("height", 0),
            "audio_tracks": len(audio), "audio_names": names}


_ENC = None


def pick_encoder():
    """First hardware encoder that actually works on this machine, else x264."""
    global _ENC
    if _ENC:
        return _ENC
    for enc in ("h264_nvenc", "h264_videotoolbox", "h264_qsv", "h264_amf", "libx264"):
        r = run([FFMPEG, "-v", "error", "-f", "lavfi", "-i", "color=s=640x360:d=0.2",
                 "-c:v", enc, "-f", "null", "-"])
        if r.returncode == 0:
            _ENC = enc
            return enc
    _ENC = "libx264"
    return _ENC


def enc_args(enc):
    return {
        "h264_nvenc": ["-c:v", "h264_nvenc", "-preset", "p4", "-rc", "vbr", "-cq", "21", "-b:v", "0"],
        "h264_videotoolbox": ["-c:v", "h264_videotoolbox", "-b:v", "14M", "-allow_sw", "1"],
        "h264_qsv": ["-c:v", "h264_qsv", "-global_quality", "22"],
        "h264_amf": ["-c:v", "h264_amf", "-quality", "balanced", "-rc", "cqp", "-qp_i", "21", "-qp_p", "23"],
    }.get(enc, ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20"])


class Cancelled(Exception):
    pass


# ---------------------------------------------------------------- analysis
def loudness(path, track, duration, progress, cancel):
    """dB loudness per WIN-second window for one audio track."""
    p = popen([FFMPEG, "-v", "error", "-i", path, "-map", f"0:a:{track}", "-vn",
               "-ac", "1", "-ar", str(SR), "-f", "s16le", "-"],
              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    n = int(SR * WIN)
    out, total, buf = [], max(1.0, duration * SR * 2), b""
    read = 0
    while True:
        if cancel.is_set():
            p.kill(); raise Cancelled()
        chunk = p.stdout.read(n * 2 * 240)
        if not chunk:
            break
        read += len(chunk)
        buf += chunk
        k = len(buf) // (n * 2)
        if k:
            a = np.frombuffer(buf[:k * n * 2], dtype=np.int16).astype(np.float32).reshape(k, n)
            buf = buf[k * n * 2:]
            rms = np.sqrt((a * a).mean(axis=1)) + 1.0
            out.append(20 * np.log10(rms / 32768.0))
            progress(min(1.0, read / total))
    p.wait()
    return np.concatenate(out) if out else np.zeros(1)


def death_hits(path, template_png, duration, threshold, progress, cancel):
    """Times (s) where a keyframe matches the death-screen screenshot.
    Decodes keyframes only, tiny resolution -> fast even on 6h files."""
    W, H = 64, 36
    r = run([FFMPEG, "-v", "error", "-i", template_png, "-vf", f"scale={W}:{H},format=gray",
             "-frames:v", "1", "-f", "rawvideo", "-"])
    if r.returncode or len(r.stdout) < W * H:
        return []
    tpl = np.frombuffer(r.stdout[:W * H], np.uint8).astype(np.float32)
    tpl = (tpl - tpl.mean()) / (tpl.std() + 1e-6)
    p = popen([FFMPEG, "-v", "info", "-skip_frame", "nokey", "-i", path, "-an",
               "-vf", f"scale={W}:{H},format=gray,showinfo", "-fps_mode", "passthrough",
               "-f", "rawvideo", "-"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    times, pts_re = [], re.compile(rb"pts_time:\s*([0-9.]+)")

    def read_err():
        for line in p.stderr:
            m = pts_re.search(line)
            if m:
                times.append(float(m.group(1)))
    th = threading.Thread(target=read_err, daemon=True); th.start()
    hits, i, last = [], 0, -999.0
    while True:
        if cancel.is_set():
            p.kill(); raise Cancelled()
        fr = p.stdout.read(W * H)
        if len(fr) < W * H:
            break
        f = np.frombuffer(fr, np.uint8).astype(np.float32)
        f = (f - f.mean()) / (f.std() + 1e-6)
        corr = float((f * tpl).mean())
        while len(times) <= i and th.is_alive():
            time.sleep(0.001)
        t = times[i] if i < len(times) else i * 2.0
        if corr >= threshold and t - last > 20:   # one hit per death
            hits.append(t); last = t
        i += 1
        if duration:
            progress(min(1.0, t / duration))
    p.wait()
    return hits


KEYWORDS = ["рейд", "raid", "вбив", "убил", "kill", "хедшот", "headshot", "аааа", "блять", "бля",
            "сука", "нііі", "ні ні", "fuck", "oh my god", "божечки", "що це", "лол", "ахаха", "хаха",
            "залутав", "дуплет", "двох", "трьох", "ez", "ізі", "клатч", "clutch"]


def speech_hits(path, track, progress, cancel, model="small"):
    """Optional: keyword/laughter moments from Whisper transcript (faster-whisper)."""
    try:
        from faster_whisper import WhisperModel
    except Exception:
        return [], False
    tmp = path + ".clipper_voice.wav"
    run([FFMPEG, "-v", "error", "-y", "-i", path, "-map", f"0:a:{track}", "-ac", "1", "-ar", "16000", tmp])
    try:
        m = WhisperModel(model, device="auto", compute_type="auto")
        segs, info = m.transcribe(tmp, vad_filter=True, beam_size=1)
        out = []
        for s in segs:
            if cancel.is_set():
                raise Cancelled()
            txt = s.text.lower()
            w = sum(1 for k in KEYWORDS if k in txt)
            if "!" in s.text:
                w += 0.5
            if w:
                out.append((s.start, s.end, w, s.text.strip()))
            progress(min(1.0, s.end / max(1, info.duration)))
        return out, True
    finally:
        try: os.remove(tmp)
        except OSError: pass


def norm_excess(db, local_s=90):
    """How much louder than the local background, 0..1."""
    k = max(1, int(local_s / WIN))
    # rolling median via strided percentile on a coarse grid (fast)
    step = max(1, k // 8)
    idx = np.arange(0, len(db), step)
    base = np.array([np.median(db[max(0, j - k // 2): j + k // 2 + 1]) for j in idx])
    base = np.interp(np.arange(len(db)), idx, base)
    ex = np.clip(db - base, 0, None)
    hi = np.percentile(ex, 99.5) or 1.0
    return np.clip(ex / hi, 0, 1)


def smooth(x, n):
    if n <= 1:
        return x
    return np.convolve(x, np.ones(n) / n, mode="same")


def score_timeline(duration, game_db, mic_db, deaths, speech, sens):
    """Per-second highlight score."""
    T = int(duration) + 1
    sec = lambda a: np.interp(np.arange(T), np.arange(len(a)) * WIN, a) if len(a) > 1 else np.zeros(T)
    s = np.zeros(T)
    if game_db is not None:
        g = norm_excess(game_db)
        dens = smooth((g > 0.35).astype(float), int(6 / WIN))          # sustained fighting
        s += 0.9 * sec(smooth(g, int(3 / WIN))) + 1.2 * sec(dens)
    if mic_db is not None:
        m = norm_excess(mic_db, 60)
        s += 1.4 * sec(smooth(m, int(2 / WIN)))                          # reactions
    for t in deaths:
        a, b = max(0, int(t) - 12), min(T, int(t) + 2)
        s[a:b] += np.linspace(0.6, 2.5, b - a)                           # build-up to death
    for (a, b, w, _) in speech:
        s[int(a):int(b) + 1] += 0.6 * w
    gain = 0.5 + sens / 100.0
    return s * gain


def moment_bounds(sm, t, taken, max_len, min_len, pre=3, tail=2.5, gap=4):
    """Grow a window around peak t while the action stays 'hot'.
    Short pauses (< gap s) are bridged; the clip ends `tail` s after the action calms."""
    T = len(sm)
    base = float(np.median(sm))
    th = base + 0.3 * (sm[t] - base)
    l = t
    quiet = 0
    while l > 0 and not taken[l - 1] and t - l < max_len:
        quiet = quiet + 1 if sm[l - 1] < th else 0
        if quiet > gap:
            break
        l -= 1
    l += quiet
    r = t
    quiet = 0
    while r < T - 1 and not taken[r + 1] and r - l < max_len:
        quiet = quiet + 1 if sm[r + 1] < th else 0
        if quiet > gap:
            break
        r += 1
    r -= quiet
    start, end = max(0, l - pre), min(T, r + tail)
    if end - start > max_len:                       # too long: keep the part around the peak
        start = max(start, min(t - max_len * 0.6, end - max_len)); end = start + max_len
    if end - start < min_len:
        pad = (min_len - (end - start)) / 2
        start, end = max(0, start - pad), min(T, end + pad)
    return float(start), float(end)


def choose_clips(score, deaths, n, max_len, min_gap, min_len=5, min_score=0.15):
    T = len(score)
    sm = smooth(score, 3)
    pick = smooth(score, 6)
    taken = np.zeros(T, bool)
    clips = []
    death_set = sorted(deaths)
    while len(clips) < n:
        cand = np.where(taken, -1, pick)
        t = int(np.argmax(cand))
        if cand[t] < min_score:
            break
        start, end = moment_bounds(sm, t, taken, max_len, min_len)
        # death inside or right after the action -> end just after the death screen shows
        d = next((x for x in death_set if start <= x <= end + 8), None)
        if d is not None:
            end = min(T, d + 3)
            start = max(0, min(start, end - min_len), end - max_len)
        a, b = max(0, int(start) - min_gap), min(T, int(end) + min_gap)
        taken[a:b] = True
        clips.append({"start": round(start, 1), "end": round(end, 1), "peak": float(t),
                      "score": float(round(pick[t], 3)), "death": d is not None})
    clips.sort(key=lambda c: -c["score"])
    for i, c in enumerate(clips):
        c["rank"] = i + 1
    return clips


# ---------------------------------------------------------------- export
def _audio_map(tracks):
    if tracks <= 0:
        return [], []
    if tracks == 1:
        return [], ["-map", "0:a:0"]
    ins = "".join(f"[0:a:{i}]" for i in range(tracks))
    return [f"{ins}amix=inputs={tracks}:normalize=0:dropout_transition=0[aout]"], ["-map", "[aout]"]


def vertical_filter(mode, cam):
    W, H = 1080, 1920
    if mode == "crop":
        return f"[0:v]crop=ih*9/16:ih,scale={W}:{H},setsar=1[v]"
    if mode == "cam":
        ch = int(H * cam.get("split", 0.36)) // 2 * 2
        gh = H - ch
        x, y, w, h = cam["x"], cam["y"], cam["w"], cam["h"]
        return (f"[0:v]split[a][b];"
                f"[a]crop=iw*{w}:ih*{h}:iw*{x}:ih*{y},scale={W}:{ch}:force_original_aspect_ratio=increase,crop={W}:{ch}[c];"
                f"[b]scale={W}:{gh}:force_original_aspect_ratio=increase,crop={W}:{gh}[g];"
                f"[c][g]vstack,setsar=1[v]")
    # blur: full frame in the middle over a blurred, zoomed copy
    return (f"[0:v]split[a][b];"
            f"[a]scale=-2:{H // 4},crop={W // 4}:{H // 4},boxblur=12:2,scale={W}:{H}[bg];"
            f"[b]scale={W}:-2[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1[v]")


def export_clip(src, clip, out_path, fmt, tracks, opts, cancel):
    enc = pick_encoder()
    if fmt == "16x9":
        vf = "[0:v]scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:(ow-iw)/2:(oh-ih)/2,setsar=1[v]"
    else:
        vf = vertical_filter(opts.get("vertical_mode", "blur"), opts.get("cam", {}))
    extra_in = []
    b = opts.get("badge") or {}
    if fmt == "9x16" and b.get("on") and not (opts.get("badge_png") and os.path.isfile(opts["badge_png"])):
        raise RuntimeError("Плашка увімкнена, але її картинка не збереглась. Онови сторінку і натисни «Старт» ще раз.")
    if fmt == "9x16" and b.get("on") and opts.get("badge_png") and os.path.isfile(opts["badge_png"]):
        y = b.get("y", -1)
        if y is None or y < 0:   # default: on the seam between webcam and game, else upper third
            y = opts.get("cam", {}).get("split", 0.32) if opts.get("vertical_mode") == "cam" else 0.2
        bw = int(1080 * float(b.get("size", 0.62))) // 2 * 2
        vf = vf[:-3] + "[v0];[1:v]scale=%d:-1[bd];[v0][bd]overlay=(W-w)/2:%d-h/2:shortest=1[v]" % (bw, int(1920 * y))
        extra_in = ["-loop", "1", "-i", opts["badge_png"]]
    afc, amap = _audio_map(tracks)
    fc = ";".join([vf] + afc)
    dur = clip["end"] - clip["start"]
    args = [FFMPEG, "-v", "error", "-y", "-ss", f"{clip['start']:.2f}", "-t", f"{dur:.2f}", "-i", src, *extra_in, "-t", f"{dur:.2f}",
            "-filter_complex", fc, "-map", "[v]", *amap, *enc_args(enc), "-pix_fmt", "yuv420p",
            "-r", "60" if opts.get("fps60") else "30",
            "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", out_path]
    p = popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    while p.poll() is None:
        if cancel.is_set():
            p.kill(); raise Cancelled()
        time.sleep(0.2)
    if p.returncode != 0 and enc != "libx264":     # hardware encoder hiccup -> retry in software
        global _ENC
        _ENC = "libx264"
        return export_clip(src, clip, out_path, fmt, tracks, opts, cancel)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.read().decode(errors="ignore")[-400:])


def thumb(src, t, out):
    run([FFMPEG, "-v", "error", "-y", "-ss", f"{t:.2f}", "-i", src, "-frames:v", "1",
         "-vf", "scale=480:-2", "-q:v", "4", out])


def fmt_t(s):
    s = int(s); h, m, sec = s // 3600, s % 3600 // 60, s % 60
    return f"{h}h{m:02d}m{sec:02d}s" if h else f"{m:02d}m{sec:02d}s"


# ---------------------------------------------------------------- main job
def process(src, opts, report, cancel):
    """report(stage, progress0to1, message, extra=None)."""
    info = probe(src)
    if not info["duration"]:
        raise RuntimeError("Не вдалося прочитати відео")
    D, tracks = info["duration"], info["audio_tracks"]
    game_t = min(opts.get("game_track", 0), max(0, tracks - 1))
    mic_t = opts.get("mic_track", -1)
    if mic_t is not None and (mic_t < 0 or mic_t >= tracks or mic_t == game_t):
        mic_t = None

    W = {"audio": 0.25, "mic": 0.1, "death": 0.15, "speech": 0.15, "export": 0.35}
    if mic_t is None: W["mic"] = 0
    if not opts.get("death_template"): W["death"] = 0
    if not opts.get("speech"): W["speech"] = 0
    tot = sum(W.values()); W = {k: v / tot for k, v in W.items()}
    done = [0.0]

    def stage(key, label):
        base = done[0]
        def cb(p):
            report(key, base + W[key] * p, label)
        return cb

    def finish(key):
        done[0] += W[key]

    game_db = mic_db = None
    if tracks:
        game_db = loudness(src, game_t, D, stage("audio", "Слухаю звук гри"), cancel); finish("audio")
        if mic_t is not None:
            mic_db = loudness(src, mic_t, D, stage("mic", "Слухаю мікрофон"), cancel); finish("mic")
    deaths = []
    if W["death"]:
        deaths = death_hits(src, opts["death_template"], D, opts.get("death_threshold", 0.8),
                            stage("death", "Шукаю екрани смерті"), cancel); finish("death")
    speech, speech_ok = [], True
    if W["speech"]:
        speech, speech_ok = speech_hits(src, mic_t if mic_t is not None else game_t,
                                        stage("speech", "Розпізнаю мову"), cancel); finish("speech")

    score = score_timeline(D, game_db, mic_db, deaths, speech, opts.get("sensitivity", 50))
    clips = choose_clips(score, deaths, int(opts.get("count", 20)), int(opts.get("max_len", 60)),
                         int(opts.get("min_gap", 10)))
    if not clips:
        raise RuntimeError("Не знайшов жодного яскравого моменту. Спробуй підняти чутливість.")

    base = os.path.splitext(os.path.basename(src))[0]
    out_dir = opts.get("out_dir") or os.path.join(os.path.dirname(src), f"{base} — кліпи")
    fmts = [f for f in ("16x9", "9x16") if opts.get("formats", {}).get(f, True)]
    for f in fmts + ["_thumbs"]:
        os.makedirs(os.path.join(out_dir, f), exist_ok=True)

    graph = score[np.linspace(0, len(score) - 1, min(len(score), 800)).astype(int)]
    graph = (graph / (graph.max() or 1)).round(3).tolist()
    report("export", done[0], f"Знайшов {len(clips)} моментів, ріжу кліпи",
           {"clips": clips, "graph": graph, "duration": D, "deaths": deaths, "out_dir": out_dir,
            "encoder": pick_encoder(), "speech_available": speech_ok})

    jobs = len(clips) * len(fmts)
    k = 0
    for c in clips:
        name = f"{c['rank']:02d}_{fmt_t(c['start'])}" + ("_death" if c["death"] else "")
        c["name"] = name
        c["files"] = {}
        th = os.path.join(out_dir, "_thumbs", name + ".jpg")
        thumb(src, c["peak"], th); c["thumb"] = th
        for f in fmts:
            out = os.path.join(out_dir, f, name + ".mp4")
            export_clip(src, c, out, f, tracks, opts, cancel)
            c["files"][f] = out
            k += 1
            report("export", done[0] + W["export"] * k / jobs, f"Кліп {k} з {jobs}",
                   {"clips": clips})
    with open(os.path.join(out_dir, "clips.json"), "w", encoding="utf-8") as fh:
        json.dump({"source": src, "clips": clips, "deaths": deaths}, fh, ensure_ascii=False, indent=1)
    return {"clips": clips, "graph": graph, "duration": D, "deaths": deaths, "out_dir": out_dir,
            "encoder": pick_encoder(), "speech_available": speech_ok}
