"""
خادم تحميل الفيديوهات والبحث - SNABTOB
يعمل مع صفحة index.html

التثبيت:
    pip install flask yt-dlp
    (اختياري لكن مفضّل) تثبيت ffmpeg لدمج الصوت والفيديو وتحويل mp3

التشغيل:
    python app.py
ثم افتح:  http://localhost:8000
"""
import base64
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from flask import Flask, request, jsonify, send_file, abort, Response
from werkzeug.middleware.proxy_fix import ProxyFix
import yt_dlp

HERE = os.path.dirname(os.path.abspath(__file__))
TMP = os.path.join(tempfile.gettempdir(), "snabtob_downloads")
os.makedirs(TMP, exist_ok=True)
HAS_FFMPEG = shutil.which("ffmpeg") is not None
KEEP_SECONDS = 30 * 60          # حذف الملفات بعد 30 دقيقة
MAX_MINUTES = 60                # أقصى مدة فيديو مسموحة (0 = بلا حد)

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

# إعدادات من متغيرات البيئة على الاستضافة
ACCESS_CODE = os.environ.get("ACCESS_CODE", "")          # رمز دخول (اتركه فارغًا لموقع عام)
RATE_MAX = int(os.environ.get("RATE_MAX", "15"))         # أقصى طلبات لكل زائر
RATE_WINDOW = 600                                        # خلال 10 دقائق
COOKIES_FILE = os.environ.get("COOKIES_FILE", "")        # مسار ملف cookies.txt
COOKIES_B64 = os.environ.get("COOKIES_B64", "")          # محتوى cookies.txt مشفر Base64 (اختياري)
HITS = {}
FILES = {}                      # id -> (path, download_name)


def resolve_cookies_path():
    if COOKIES_FILE and os.path.exists(COOKIES_FILE):
        return COOKIES_FILE
    local_cookies = os.path.join(HERE, "cookies.txt")
    if os.path.exists(local_cookies):
        return local_cookies
    if COOKIES_B64:
        b64_path = os.path.join(TMP, "env_cookies.txt")
        try:
            if not os.path.exists(b64_path):
                with open(b64_path, "wb") as f:
                    f.write(base64.b64decode(COOKIES_B64))
            return b64_path
        except Exception:
            pass
    return None


def too_many(ip):
    now = time.time()
    arr = [t for t in HITS.get(ip, []) if now - t < RATE_WINDOW]
    arr.append(now)
    HITS[ip] = arr
    return len(arr) > RATE_MAX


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
    s = re.sub(r'[\\/:*?"<>|\r\n]+', " ", s or "").strip()
    return s[:120] or "video"


def format_duration(sec):
    if not sec or sec <= 0:
        return ""
    sec = int(sec)
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def base_ydl_opts(cookie_path=None):
    opts = {
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "restrictfilenames": False,
        "extractor_args": {
            "youtube": {
                "player_client": ["android", "web", "tv_embedded"],
            }
        },
    }
    if cookie_path and os.path.exists(cookie_path):
        opts["cookiefile"] = cookie_path
    return opts


def build_opts(mode, quality, outtmpl, cookie_path=None):
    opts = base_ydl_opts(cookie_path)
    opts["outtmpl"] = outtmpl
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


def search_youtube(query, limit=8, cookie_path=None):
    opts = base_ydl_opts(cookie_path)
    opts.update({
        "extract_flat": "in_playlist",
        "skip_download": True,
    })
    results = []
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"ytsearch{limit}:{query}", download=False)
        for e in (info.get("entries") or []):
            if not e:
                continue
            vid_id = e.get("id")
            url = e.get("webpage_url") or e.get("url")
            if url and not url.startswith("http") and vid_id:
                url = f"https://www.youtube.com/watch?v={vid_id}"
            elif not url and vid_id:
                url = f"https://www.youtube.com/watch?v={vid_id}"
            if not url:
                continue
            thumbs = e.get("thumbnails") or []
            thumb = e.get("thumbnail") or (thumbs[-1].get("url") if thumbs else "")
            results.append({
                "title": e.get("title") or "فيديو يوتيوب",
                "url": url,
                "channel": e.get("uploader") or e.get("channel") or "",
                "duration": format_duration(e.get("duration")),
                "thumbnail": thumb,
            })
    return results


@app.route("/", methods=["GET"])
def home():
    page = os.path.join(HERE, "index.html")
    if os.path.exists(page):
        return send_file(page)
    return Response("خادم SNABTOB يعمل ✓", mimetype="text/plain; charset=utf-8")


@app.route("/", methods=["POST", "OPTIONS"])
def resolve():
    if request.method == "OPTIONS":
        return ("", 204)
    if ACCESS_CODE and request.headers.get("X-Access-Code", "") != ACCESS_CODE:
        return jsonify(status="error", error={"code": "رمز الدخول غير صحيح"}), 401
    if too_many(request.remote_addr):
        return jsonify(status="error", error={"code": "طلبات كثيرة، حاول بعد قليل"}), 429

    data = request.get_json(silent=True) or {}
    query_or_url = str(data.get("url") or data.get("query") or "").strip()
    mode = "audio" if data.get("downloadMode") == "audio" else "auto"
    quality = str(data.get("videoQuality", "720"))
    if quality != "max" and not quality.isdigit():
        quality = "720"

    if not query_or_url:
        return jsonify(status="error", error={"code": "اكتب كلمة بحث أو الصق رابطًا"}), 400

    cookie_path = resolve_cookies_path()
    is_url = bool(re.match(r"^https?://\S+\.\S+", query_or_url, re.IGNORECASE))

    # إذا لم يكن رابطًا: ابحث في يوتيوب وأعد قائمة النتائج
    if not is_url:
        try:
            items = search_youtube(query_or_url, limit=8, cookie_path=cookie_path)
            if not items:
                return jsonify(status="error", error={"code": "لم يتم العثور على نتائج مطابقة"}), 404
            return jsonify(status="search", results=items)
        except Exception as e:
            msg = str(e).replace("ERROR: ", "")[:200]
            return jsonify(status="error", error={"code": msg or "تعذر تنفيذ البحث"}), 400

    fid = uuid.uuid4().hex
    outtmpl = os.path.join(TMP, fid + ".%(ext)s")
    try:
        opts = build_opts(mode, quality, outtmpl, cookie_path=cookie_path)
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(query_or_url, download=False)
            if info.get("_type") == "playlist" and info.get("entries"):
                info = next(e for e in info["entries"] if e)
            dur = info.get("duration") or 0
            if MAX_MINUTES and dur > MAX_MINUTES * 60:
                return jsonify(status="error", error={"code": f"الفيديو أطول من {MAX_MINUTES} دقيقة"}), 400
            ydl.process_ie_result(info, download=True)
        title = safe_name(info.get("title") or "video")
    except Exception as e:
        msg = str(e).replace("ERROR: ", "")
        if "confirm you’re not a bot" in msg or "confirm you're not a bot" in msg or "Sign in to confirm" in msg:
            msg = "يوتيوب يطلب تأكيد الحساب على الخادم. أضف ملف cookies.txt ثم أعد المحاولة."
        return jsonify(status="error", error={"code": msg[:220] or "تعذر استخراج الفيديو"}), 400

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
    print("cookies:", "مفعّل ✓" if resolve_cookies_path() else "غير موجود")
    port = int(os.environ.get("PORT", 8000))
    app.run(host="0.0.0.0", port=port, threaded=True)
                      
