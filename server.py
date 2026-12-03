"""
خادم تحميل الفيديوهات - محمد سالم
يعمل مع صفحة index.html

التثبيت:
    pip install flask yt-dlp
    (اختياري لكن مفضّل) تثبيت ffmpeg لدمج الصوت والفيديو وتحويل mp3

التشغيل:
    python app.py
ثم افتح:  http://localhost:8000
وفي إعدادات الصفحة ضع رابط الخادم، مثال:  http://localhost:8000/
(على الاستضافة ضع رابط موقعك مع / في النهاية)
"""
import os, re, shutil, tempfile, threading, time, uuid
from flask import Flask, request, jsonify, send_file, abort, Response
from werkzeug.middleware.proxy_fix import ProxyFix
import yt_dlp

HERE = os.path.dirname(os.path.abspath(__file__))
TMP = os.path.join(tempfile.gettempdir(), "ms_downloads")
os.makedirs(TMP, exist_ok=True)
HAS_FFMPEG = shutil.which("ffmpeg") is not None
KEEP_SECONDS = 30 * 60          # حذف الملفات بعد 30 دقيقة
MAX_MINUTES = 60                # أقصى مدة فيديو مسموحة (0 = بلا حد)

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

# إعدادات من متغيرات البيئة على الاستضافة
ACCESS_CODE = os.environ.get("ACCESS_CODE", "")          # رمز دخول (اتركه فارغًا لموقع عام)
RATE_MAX = int(os.environ.get("RATE_MAX", "10"))         # أقصى طلبات لكل زائر
RATE_WINDOW = 600                                        # خلال 10 دقائق
COOKIES_FILE = os.environ.get("COOKIES_FILE", "")        # اختياري: ملف cookies.txt ليوتيوب
HITS = {}


def too_many(ip):
    now = time.time()
    arr = [t for t in HITS.get(ip, []) if now - t < RATE_WINDOW]
    arr.append(now)
    HITS[ip] = arr
    return len(arr) > RATE_MAX
FILES = {}                      # id -> (path, download_name)


@app.after_request
def cors(r):
    r.headers["Access-Control-Allow-Origin"] = "*"
    r.headers["Access-Control-Allow-Headers"] = "Content-Type, Accept, X-Access-Code"
    r.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return r


def cleanup_loop():
    while True:
        time.sleep(300)
        now = time.time()
        for fid, (path, _) in list(FILES.items()):
            try:
                if now - os.path.getmtime(path) > KEEP_SECONDS:
                    os.remove(path)
                    FILES.pop(fid, None)
            except OSError:
                FILES.pop(fid, None)


threading.Thread(target=cleanup_loop, daemon=True).start()


def safe_name(s):
    s = re.sub(r'[\\/:*?"<>|\r\n]+', " ", s).strip()
    return s[:120] or "video"


def build_opts(mode, quality, outtmpl):
    opts = {
        "outtmpl": outtmpl,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "restrictfilenames": False,
    }
    if COOKIES_FILE and os.path.exists(COOKIES_FILE):
        opts["cookiefile"] = COOKIES_FILE
    if mode == "audio":
        if HAS_FFMPEG:
            opts["format"] = "bestaudio/best"
            opts["postprocessors"] = [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }]
        else:
            opts["format"] = "bestaudio[ext=m4a]/bestaudio"
    else:
        h = "" if quality == "max" else f"[height<={int(quality)}]"
        if HAS_FFMPEG:
            opts["format"] = f"bv*{h}+ba/b{h}/b"
            opts["merge_output_format"] = "mp4"
        else:
            opts["format"] = f"b{h}[ext=mp4]/b{h}/b"
    return opts


@app.route("/", methods=["GET"])
def home():
    page = os.path.join(HERE, "index.html")
    if os.path.exists(page):
        return send_file(page)
    return Response("الخادم يعمل ✓ — أرسل POST بالرابط.", mimetype="text/plain; charset=utf-8")


@app.route("/", methods=["POST", "OPTIONS"])
def resolve():
    if request.method == "OPTIONS":
        return ("", 204)
    if ACCESS_CODE and request.headers.get("X-Access-Code", "") != ACCESS_CODE:
        return jsonify(status="error", error={"code": "رمز الدخول غير صحيح"}), 401
    if too_many(request.remote_addr):
        return jsonify(status="error", error={"code": "طلبات كثيرة، حاول بعد قليل"}), 429
    data = request.get_json(silent=True) or {}
    url = str(data.get("url", "")).strip()
    mode = "audio" if data.get("downloadMode") == "audio" else "auto"
    quality = str(data.get("videoQuality", "720"))
    if quality != "max" and not quality.isdigit():
        quality = "720"

    if not re.match(r"^https?://\S+\.\S+", url):
        return jsonify(status="error", error={"code": "رابط غير صالح"}), 400

    fid = uuid.uuid4().hex
    outtmpl = os.path.join(TMP, fid + ".%(ext)s")
    try:
        opts = build_opts(mode, quality, outtmpl)
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if info.get("_type") == "playlist" and info.get("entries"):
                info = next(e for e in info["entries"] if e)
            dur = info.get("duration") or 0
            if MAX_MINUTES and dur > MAX_MINUTES * 60:
                return jsonify(status="error", error={"code": f"الفيديو أطول من {MAX_MINUTES} دقيقة"}), 400
            ydl.process_ie_result(info, download=True)
        title = safe_name(info.get("title") or "video")
    except Exception as e:
        msg = str(e).replace("ERROR: ", "")[:200]
        return jsonify(status="error", error={"code": msg or "تعذر استخراج الفيديو"}), 400

    found = [f for f in os.listdir(TMP) if f.startswith(fid + ".")]
    if not found:
        return jsonify(status="error", error={"code": "فشل التحميل"}), 500
    path = os.path.join(TMP, found[0])
    ext = os.path.splitext(path)[1]
    name = title + ext
    FILES[fid] = (path, name)
    return jsonify(status="tunnel", url=request.host_url + "file/" + fid, filename=name)


@app.route("/file/<fid>")
def get_file(fid):
    item = FILES.get(fid)
    if not item or not os.path.exists(item[0]):
        abort(404)
    return send_file(item[0], as_attachment=True, download_name=item[1])


if __name__ == "__main__":
    print("ffmpeg:", "موجود ✓" if HAS_FFMPEG else "غير موجود (سيتم استخدام صيغ جاهزة بدون دمج)")
    port = int(os.environ.get("PORT", 8000))
    app.run(host="0.0.0.0", port=port, threaded=True)
    
