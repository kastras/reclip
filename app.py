from __future__ import annotations

import os
import time
import uuid
import glob
import json
import shutil
import zipfile
import asyncio
import logging
import re
import secrets
import subprocess
import threading
from functools import wraps
from urllib.parse import urlparse
from runtime_health import TelegramHealth
from flask import Flask, request, jsonify, render_template, redirect, session

try:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
    from telegram.error import NetworkError
    from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, ExtBot, MessageHandler, filters
    TELEGRAM_LIB_AVAILABLE = True
except ImportError:
    TELEGRAM_LIB_AVAILABLE = False

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
DOWNLOAD_DIR = os.path.join(os.path.dirname(__file__), "downloads")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

BASE_DIR = os.path.dirname(__file__)
COOKIES_FILE = os.environ.get("COOKIES_FILE", os.path.join(BASE_DIR, "cookies.txt"))
COOKIES_FROM_BROWSER = os.environ.get("COOKIES_FROM_BROWSER", "").strip()

DATA_DIR = os.path.join(os.path.dirname(__file__), "data")
ADMIN_COOKIES_PATH = os.path.join(DATA_DIR, "cookies_admin.txt")
os.makedirs(DATA_DIR, exist_ok=True)

ACL_PATH = os.environ.get("ACL_PATH", os.path.join(DATA_DIR, "acl.json"))
WEB_CODES_PATH = os.environ.get("WEB_CODES_PATH", os.path.join(DATA_DIR, "web_codes.json"))
DOWNLOAD_LOG_PATH = os.environ.get("DOWNLOAD_LOG_PATH", os.path.join(DATA_DIR, "download_log.json"))

acl_lock = threading.Lock()
web_codes_lock = threading.Lock()
download_log_lock = threading.Lock()
pending_codes: dict[str, dict] = {}
pending_cookies_setup: dict[int, float] = {}

login_attempts: dict[str, dict] = {}
login_attempts_lock = threading.Lock()
MAX_LOGIN_ATTEMPTS = 5
LOGIN_WINDOW_SECONDS = 900

jobs = {}
chat_sessions = {}
download_tokens = {}
telegram_thread = None
telegram_started = False
telegram_lock = threading.Lock()
telegram_health = TelegramHealth()


def parse_ytdlp_json(stdout):
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        return json.loads(line)
    raise ValueError("yt-dlp returned no data")


def admin_session_active() -> bool:
    return bool(session.get("admin"))



def web_session_active() -> bool:
    return bool(session.get("web_access"))


def web_session_user() -> dict:
    return session.get("web_access") or {}


def json_load_dict(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def json_load_list(path: str) -> list:
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except (json.JSONDecodeError, OSError):
        return []


def json_save(path: str, data) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# ACL helpers
# ---------------------------------------------------------------------------

def acl_load() -> dict:
    return json_load_dict(ACL_PATH)


def acl_save(data: dict) -> None:
    json_save(ACL_PATH, data)


def web_codes_load() -> dict:
    return json_load_dict(WEB_CODES_PATH)


def web_codes_save(data: dict) -> None:
    json_save(WEB_CODES_PATH, data)


def download_log_load() -> list:
    return json_load_list(DOWNLOAD_LOG_PATH)


def download_log_save(entries: list) -> None:
    json_save(DOWNLOAD_LOG_PATH, entries)


def create_web_access_code(label: str) -> str:
    with web_codes_lock:
        codes = web_codes_load()
        code = secrets.token_hex(4).upper()
        while code in codes:
            code = secrets.token_hex(4).upper()
        codes[code] = {
            "label": label,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "revoked": False,
            "use_count": 0,
            "last_used_at": None,
        }
        web_codes_save(codes)
        return code


def use_web_access_code(code: str) -> dict | None:
    with web_codes_lock:
        codes = web_codes_load()
        entry = codes.get(code)
        if not entry or entry.get("revoked"):
            return None
        entry["use_count"] = entry.get("use_count", 0) + 1
        entry["last_used_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        codes[code] = entry
        web_codes_save(codes)
        return entry


def log_download_event(source: str, url: str, title: str, format_choice: str, actor: str, filename: str = "") -> None:
    entry = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source": source,
        "actor": actor,
        "format": format_choice,
        "title": title,
        "url": url,
        "filename": filename,
    }
    with download_log_lock:
        entries = download_log_load()
        entries.insert(0, entry)
        del entries[200:]
        download_log_save(entries)


def sorted_web_codes() -> list[tuple[str, dict]]:
    return sorted(web_codes_load().items(), key=lambda item: item[1].get("created_at", ""), reverse=True)


@app.before_request
def require_web_access():
    path = request.path or "/"
    if (
        path == "/health"
        or path.startswith("/static/")
        or path.startswith("/access")
        or path.startswith("/admin")
        or path.startswith("/dl/")
        or path.startswith("/api/acl/")
    ):
        return None

    if admin_session_active() or web_session_active():
        return None

    if path.startswith("/api/"):
        return jsonify({"error": "Unauthorized"}), 401

    return redirect("/access")


def acl_is_approved(chat_id: int) -> bool:
    data = acl_load()
    entry = data.get(str(chat_id))
    return bool(entry and entry.get("approved") and not entry.get("blocked"))


def acl_increment_downloads(chat_id: int) -> None:
    with acl_lock:
        data = acl_load()
        key = str(chat_id)
        if key in data:
            data[key]["downloads"] = data[key].get("downloads", 0) + 1
            acl_save(data)


def acl_approve(chat_id: int, username: str, first_name: str) -> None:
    with acl_lock:
        data = acl_load()
        key = str(chat_id)
        existing = data.get(key, {})
        data[key] = {
            "chat_id": chat_id,
            "username": username,
            "first_name": first_name,
            "approved": True,
            "blocked": existing.get("blocked", False),
            "downloads": existing.get("downloads", 0),
            "approved_at": existing.get("approved_at") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        acl_save(data)


def format_duration(total_seconds):
    if total_seconds is None:
        return "unknown"
    total_seconds = int(total_seconds)
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02}:{seconds:02}"
    return f"{minutes}:{seconds:02}"


def build_quality_options(info):

    best_by_height = {}
    for f in info.get("formats", []):
        height = f.get("height")
        if height and f.get("vcodec", "none") != "none":
            tbr = f.get("tbr") or 0
            if height not in best_by_height or tbr > (best_by_height[height].get("tbr") or 0):
                best_by_height[height] = f

    formats = []
    for height, f in best_by_height.items():
        formats.append({
            "id": f["format_id"],
            "label": f"{height}p",
            "height": height,
        })
    formats.sort(key=lambda x: x["height"], reverse=True)
    return formats


NETSCAPE_REQUIRED_FIELDS = 7  # domain, domain_specified, path, secure, expires, name, value


def normalize_cookies(content: str) -> tuple[str | None, str | None]:
    """
    Normaliza contenido de cookies a formato Netscape con tabuladores.
    Acepta campos separados por tabuladores o por espacios.
    Retorna (contenido_normalizado | None, mensaje_error | None).
    """
    lines = content.splitlines()
    out_lines: list[str] = []
    for i, raw_line in enumerate(lines, 1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            out_lines.append(raw_line)
            continue

        if "\t" in raw_line:
            fields = raw_line.split("\t")
            fields = [f.strip() for f in fields]
        else:
            fields = stripped.split()
            if len(fields) == 1:
                return (None,
                        f"Línea {i}: no se detectaron campos separados. "
                        f"Asegúrate de usar tabuladores entre los {NETSCAPE_REQUIRED_FIELDS} campos.")

        if len(fields) != NETSCAPE_REQUIRED_FIELDS:
            return (None,
                    f"Línea {i}: se esperaban {NETSCAPE_REQUIRED_FIELDS} campos "
                    f"separados por tabuladores, pero se encontraron {len(fields)}.")

        out_lines.append("\t".join(fields))

    return ("\n".join(out_lines) + "\n", None)


def yt_dlp_cookies_args() -> list[str]:
    args = []
    if COOKIES_FROM_BROWSER:
        args += ["--cookies-from-browser", COOKIES_FROM_BROWSER]
    elif os.path.isfile(ADMIN_COOKIES_PATH):
        args += ["--cookies", ADMIN_COOKIES_PATH]
    elif os.path.isfile(COOKIES_FILE):
        args += ["--cookies", COOKIES_FILE]
    return args


def cookies_admin_status() -> dict:
    path = ADMIN_COOKIES_PATH
    if os.path.isfile(path):
        try:
            with open(path, "r") as f:
                content = f.read()
            normalized, err = normalize_cookies(content)
            valid = 0
            if normalized:
                valid = sum(1 for l in normalized.splitlines()
                            if l.strip() and not l.startswith("#"))
            return {"configured": valid > 0, "lines": valid, "path": path,
                    "content": content, "error": err}
        except OSError:
            pass
    return {"configured": False, "lines": 0, "path": path, "content": "", "error": None}


# ---------------------------------------------------------------------------
# Rate limiting for admin login
# ---------------------------------------------------------------------------

def get_client_ip() -> str:
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.remote_addr or "unknown"


def is_login_blocked(ip: str) -> bool:
    with login_attempts_lock:
        entry = login_attempts.get(ip)
        if not entry:
            return False
        if time.time() - entry["first_attempt"] > LOGIN_WINDOW_SECONDS:
            del login_attempts[ip]
            return False
        return entry["count"] >= MAX_LOGIN_ATTEMPTS


def record_login_attempt(ip: str, success: bool) -> None:
    with login_attempts_lock:
        if success:
            login_attempts.pop(ip, None)
            return
        now = time.time()
        entry = login_attempts.get(ip)
        if not entry or (now - entry["first_attempt"] > LOGIN_WINDOW_SECONDS):
            login_attempts[ip] = {"count": 1, "first_attempt": now}
        else:
            entry["count"] += 1


# ---------------------------------------------------------------------------
# Periodic cleanup of pending codes
# ---------------------------------------------------------------------------

def cleanup_pass() -> None:
    now = time.time()
    expired_codes = [
        code for code, entry in list(pending_codes.items())
        if now - entry.get("created_at", 0) > 1800
    ]
    for code in expired_codes:
        pending_codes.pop(code, None)
    if expired_codes:
        app.logger.info("Cleaned %d expired pending codes", len(expired_codes))

    expired_setup = [
        cid for cid, ts in list(pending_cookies_setup.items())
        if now - ts > 1800
    ]
    for cid in expired_setup:
        del pending_cookies_setup[cid]

    for cid, s in list(chat_sessions.items()):
        p = s.get("images_pending")
        if p and now - p.get("created_at", now) > PENDING_TTL_SECONDS:
            discard_images_pending(s)

    for jid, j in list(jobs.items()):
        if (
            j.get("status") == "done"
            and j.get("files")
            and now - j.get("created_at", now) > PENDING_TTL_SECONDS
        ):
            shutil.rmtree(j.get("workdir", ""), ignore_errors=True)
            jobs.pop(jid, None)


def start_cleanup_thread() -> None:
    def cleanup():
        while True:
            time.sleep(300)
            try:
                cleanup_pass()
            except Exception:
                app.logger.exception("Cleanup pass failed")

    thread = threading.Thread(target=cleanup, name="cleanup", daemon=True)
    thread.start()


def fetch_video_info(url, timeout=60):
    cmd = ["yt-dlp", "--no-playlist", "--socket-timeout", "30", "-j"]
    cmd += yt_dlp_cookies_args()
    cmd.append(url)
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if result.returncode != 0:
        error_line = result.stderr.strip().split("\n")[-1] if result.stderr else "Unknown error"
        raise ValueError(error_line)
    return parse_ytdlp_json(result.stdout)


def sanitize_filename(title, fallback_name):
    if title:
        safe_title = "".join(c for c in title if c not in r'\\/:*?"<>|').strip()[:80].strip()
        if safe_title:
            ext = os.path.splitext(fallback_name)[1]
            return f"{safe_title}{ext}"
    return fallback_name


MEDIA_FORMAT_EXTS = {
    "mp4", "webm", "mkv", "mov", "avi", "m4v", "flv", "ts", "3gp",
    "mp3", "m4a", "aac", "wav", "opus", "flac", "ogg",
}


def _entry_has_media(entry):
    if not isinstance(entry, dict):
        return False
    for f in entry.get("formats") or []:
        ext = str(f.get("ext") or "").lower()
        if f.get("vcodec") not in (None, "none"):
            return True
        if f.get("acodec") not in (None, "none"):
            return True
        if ext in MEDIA_FORMAT_EXTS:
            return True
    return False


def info_is_image(info):
    if not isinstance(info, dict):
        return False
    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        return bool(entries) and all(not _entry_has_media(e) for e in entries)
    return not _entry_has_media(info)


def instagram_image_audio_format(url, info):
    host = (urlparse(url).hostname or "").lower()
    if host != "instagram.com" and not host.endswith(".instagram.com"):
        return None
    if not isinstance(info, dict):
        return None
    entries = [entry for entry in (info.get("entries") or []) if isinstance(entry, dict)]
    items = [info] + entries
    formats = items + [fmt for item in items for fmt in (item.get("formats") or []) if isinstance(fmt, dict)]
    has_image = any(str(fmt.get("ext") or "").lower() in {"jpg", "jpeg", "png", "webp"} for fmt in formats)
    has_video = any(fmt.get("vcodec") not in (None, "none") for fmt in formats)
    audio = next((fmt for fmt in formats if fmt.get("format_id") and fmt.get("acodec") not in (None, "none") and fmt.get("vcodec") in (None, "none")), None)
    if has_image and not has_video and len(entries) <= 1 and audio:
        return str(audio["format_id"])
    return None


def error_is_no_media(message):
    m = (message or "").lower()
    return (
        "no video formats" in m
        or "there is no video in this post" in m
        or "no media formats" in m
    )


def gallery_dl_cookies_args() -> list[str]:
    args = []
    if COOKIES_FROM_BROWSER:
        args += ["--cookies-from-browser", COOKIES_FROM_BROWSER]
    elif os.path.isfile(ADMIN_COOKIES_PATH):
        args += ["--cookies", ADMIN_COOKIES_PATH]
    elif os.path.isfile(COOKIES_FILE):
        args += ["--cookies", COOKIES_FILE]
    return args


def instagram_gallery_has_audio(url, timeout=60):
    host = (urlparse(url).hostname or "").lower()
    if host != "instagram.com" and not host.endswith(".instagram.com"):
        return False
    cmd = ["gallery-dl", "--dump-json", "-o", "extractor.instagram.audio=merged"]
    cmd += gallery_dl_cookies_args()
    cmd.append(url)
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if result.returncode:
            return False
        records = json.loads(result.stdout)
        media = [record[2] for record in records if isinstance(record, list) and len(record) >= 3 and record[0] == 3 and isinstance(record[2], dict)]
        images = [item for item in media if item.get("display_url") and not item.get("audio_url") and not item.get("video_url")]
        audio = [item for item in media if item.get("audio_url")]
        videos = [item for item in media if item.get("video_url") and not item.get("audio_url")]
        return len(images) == 1 and len(audio) == 1 and not videos
    except (ValueError, TypeError, subprocess.SubprocessError, OSError):
        return False


IMAGE_ZIP_MIN_FILES = 10
PENDING_TTL_SECONDS = 1800


def image_workdir(prefix):
    return os.path.join(DOWNLOAD_DIR, prefix)


def gallery_dl_fetch(prefix, url, timeout=300, include_audio=False):
    workdir = image_workdir(prefix)
    os.makedirs(workdir, exist_ok=True)
    try:
        cmd = ["gallery-dl", "--destination", workdir, "--no-part"]
        if include_audio:
            cmd += ["-o", "extractor.instagram.audio=merged"]
        cmd += gallery_dl_cookies_args()
        cmd.append(url)
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)

        produced = []
        for root, _dirs, names in os.walk(workdir):
            for name in names:
                path = os.path.join(root, name)
                if name.endswith(".part") or name.startswith("."):
                    continue
                try:
                    if os.path.getsize(path) > 0:
                        produced.append(path)
                except OSError:
                    pass

        if not produced:
            error_line = result.stderr.strip().split("\n")[-1] if result.stderr else "Unknown error"
            raise RuntimeError(error_line)

        files = []
        seen = set()
        for path in produced:
            base = os.path.basename(path)
            stem, ext = os.path.splitext(base)
            display = base
            n = 2
            while display.lower() in seen:
                display = f"{stem}_{n}{ext}"
                n += 1
            seen.add(display.lower())
            files.append((path, display))
        return files
    except BaseException:
        shutil.rmtree(workdir, ignore_errors=True)
        raise


def zip_image_files(files, zip_path):
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for path, name in files:
            zf.write(path, arcname=name)
    return zip_path


def download_sync(prefix, url, format_choice, format_id=None, title="", timeout=300):
    out_template = os.path.join(DOWNLOAD_DIR, f"{prefix}.%(ext)s")
    cmd = ["yt-dlp", "--no-playlist", "--socket-timeout", "30", "-o", out_template]
    cmd += yt_dlp_cookies_args()

    if format_choice == "audio":
        cmd += ["-x", "--audio-format", "mp3"]
    elif format_id:
        cmd += ["-f", f"{format_id}+bestaudio/best", "--merge-output-format", "mp4"]
    else:
        cmd += ["-f", "bestvideo+bestaudio/best", "--merge-output-format", "mp4"]

    cmd.append(url)
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if result.returncode != 0:
        error_line = result.stderr.strip().split("\n")[-1] if result.stderr else "Unknown error"
        raise RuntimeError(error_line)

    files = glob.glob(os.path.join(DOWNLOAD_DIR, f"{prefix}.*"))
    if not files:
        raise RuntimeError("Download completed but no file was found")

    if format_choice == "audio":
        target = [f for f in files if f.endswith(".mp3")]
        chosen = target[0] if target else files[0]
    else:
        target = [f for f in files if f.endswith(".mp4")]
        chosen = target[0] if target else files[0]

    for f in files:
        if f != chosen:
            try:
                os.remove(f)
            except OSError:
                pass

    default_name = os.path.basename(chosen)
    filename = sanitize_filename(title, default_name)
    return chosen, filename


def run_download(job_id, url, format_choice, format_id):
    job = jobs[job_id]
    try:
        if format_choice == "image":
            _run_image_job(job_id, url, job)
            return
        chosen, filename = download_sync(
            prefix=job_id,
            url=url,
            format_choice=format_choice,
            format_id=format_id,
            title=job.get("title", ""),
            timeout=300,
        )
        job["status"] = "done"
        job["file"] = chosen
        job["filename"] = filename
        log_download_event(
            source="web",
            url=url,
            title=job.get("title", ""),
            format_choice=job.get("format", format_choice),
            actor=job.get("actor", "web"),
            filename=filename,
        )
    except subprocess.TimeoutExpired:
        job["status"] = "error"
        job["error"] = "Download timed out (5 min limit)"
    except Exception as e:
        job["status"] = "error"
        job["error"] = str(e)


def _run_image_job(job_id, url, job):
    title = job.get("title", "")
    files = gallery_dl_fetch(job_id, url, 300)
    log_filename = files[0][1]
    if len(files) >= IMAGE_ZIP_MIN_FILES:
        zip_path = zip_image_files(files, os.path.join(DOWNLOAD_DIR, f"{job_id}.zip"))
        shutil.rmtree(image_workdir(job_id), ignore_errors=True)
        job["status"] = "done"
        job["file"] = zip_path
        job["filename"] = sanitize_filename(title, os.path.basename(zip_path))
        log_filename = job["filename"]
    elif len(files) == 1:
        src, fname = files[0]
        target = os.path.join(DOWNLOAD_DIR, f"{job_id}{os.path.splitext(src)[1]}")
        shutil.move(src, target)
        shutil.rmtree(image_workdir(job_id), ignore_errors=True)
        job["status"] = "done"
        job["file"] = target
        job["filename"] = sanitize_filename(title, os.path.basename(target))
        log_filename = job["filename"]
    else:
        job["status"] = "done"
        job["files"] = files
        job["files_count"] = len(files)
        job["workdir"] = image_workdir(job_id)
        job["created_at"] = time.time()
    log_download_event(
        source="web",
        url=url,
        title=title,
        format_choice="image",
        actor=job.get("actor", "web"),
        filename=log_filename,
    )


@app.route("/")
def index():
    return render_template("index.html", web_user=web_session_user())


@app.route("/access", methods=["GET", "POST"])
def access():
    if web_session_active() or admin_session_active():
        return redirect("/")

    error = None
    if request.method == "POST":
        code = (request.form.get("code") or "").strip().upper()
        if not code:
            error = "Introduce un código de acceso."
        else:
            entry = use_web_access_code(code)
            if not entry:
                error = "Código inválido o revocado."
            else:
                session["web_access"] = {
                    "code": code,
                    "label": entry.get("label") or "",
                }
                return redirect("/")

    return render_template("access.html", error=error)


@app.route("/access/logout", methods=["POST"])
def access_logout():
    session.pop("web_access", None)
    return redirect("/access")


@app.route("/admin", methods=["GET", "POST"])
def admin():
    admin_password = os.environ.get("ADMIN_PASSWORD", "").strip()
    if not admin_password:
        return "Panel de administracion deshabilitado: ADMIN_PASSWORD no configurado.", 503

    error = None
    message = None
    generated_web_code = None
    authed = False

    if request.method == "POST":
        action = request.form.get("action", "")

        if action == "login":
            client_ip = get_client_ip()
            if is_login_blocked(client_ip):
                error = "Demasiados intentos. Intenta de nuevo mas tarde."
            elif request.form.get("password", "") == admin_password:
                session["admin"] = True
                record_login_attempt(client_ip, success=True)
            else:
                record_login_attempt(client_ip, success=False)
                error = "Contraseña incorrecta."

        elif action == "generate_web_code":
            if session.get("admin"):
                label = (request.form.get("label") or "").strip()
                generated_web_code = create_web_access_code(label)
                message = "Código web generado correctamente."

        elif action == "approve":
            if session.get("admin"):
                code = (request.form.get("code") or "").strip().upper()
                entry = pending_codes.pop(code, None)
                if entry and time.time() - entry["created_at"] <= 1800:
                    acl_approve(entry["chat_id"], entry["username"], entry["first_name"])
                    message = "Usuario de Telegram aprobado."
                else:
                    error = "Código inválido o expirado."

        elif action == "revoke_web_code":
            if session.get("admin"):
                code = (request.form.get("code") or "").strip().upper()
                with web_codes_lock:
                    codes = web_codes_load()
                    if code in codes:
                        codes[code]["revoked"] = True
                        web_codes_save(codes)
                        message = "Código web revocado."
                    else:
                        error = "Código web no encontrado."

        elif action == "block":
            if session.get("admin"):
                chat_id = str(request.form.get("chat_id", "")).strip()
                with acl_lock:
                    data = acl_load()
                    if chat_id in data:
                        data[chat_id]["blocked"] = True
                        acl_save(data)
                        message = "Usuario bloqueado."

        elif action == "unblock":
            if session.get("admin"):
                chat_id = str(request.form.get("chat_id", "")).strip()
                with acl_lock:
                    data = acl_load()
                    if chat_id in data:
                        data[chat_id]["blocked"] = False
                        acl_save(data)
                        message = "Usuario desbloqueado."

        elif action == "save_cookies":
            if session.get("admin"):
                content = request.form.get("cookies_content", "").strip()
                if content:
                    normalized, err = normalize_cookies(content)
                    if err:
                        error = f"Formato inválido: {err}"
                    else:
                        try:
                            with open(ADMIN_COOKIES_PATH, "w", encoding="utf-8") as f:
                                f.write(normalized)
                            message = "Cookies guardadas correctamente."
                        except OSError as e:
                            error = f"Error al guardar el archivo de cookies: {e}"
                else:
                    error = "No hay contenido de cookies para guardar."

        elif action == "clear_cookies":
            if session.get("admin"):
                try:
                    if os.path.isfile(ADMIN_COOKIES_PATH):
                        os.remove(ADMIN_COOKIES_PATH)
                    message = "Cookies eliminadas."
                except OSError:
                    error = "Error al eliminar las cookies."

        elif action == "logout":
            session.pop("admin", None)
            return redirect("/admin")

    authed = session.get("admin", False)
    users = acl_load() if authed else {}
    web_codes = sorted_web_codes() if authed else []
    download_logs = download_log_load()[:100] if authed else []
    cookies_status = cookies_admin_status() if authed else {"configured": False}
    return render_template(
        "admin.html",
        authed=authed,
        users=users,
        web_codes=web_codes,
        download_logs=download_logs,
        cookies_status=cookies_status,
        error=error,
        message=message,
        generated_web_code=generated_web_code,
    )


@app.route("/api/info", methods=["POST"])
def get_info():
    data = request.json
    url = data.get("url", "").strip()
    if not url:
        return jsonify({"error": "No URL provided"}), 400

    try:
        info = fetch_video_info(url, timeout=60)
    except subprocess.TimeoutExpired:
        return jsonify({"error": "Timed out fetching video info"}), 400
    except ValueError as e:
        if error_is_no_media(str(e)):
            return jsonify({
                "title": "",
                "thumbnail": "",
                "duration": None,
                "uploader": "",
                "formats": [],
                "is_image": True,
            })
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 400

    formats = build_quality_options(info)
    return jsonify({
        "title": info.get("title", ""),
        "thumbnail": info.get("thumbnail", ""),
        "duration": info.get("duration"),
        "uploader": info.get("uploader", ""),
        "formats": formats,
        "is_image": info_is_image(info),
    })


@app.route("/api/playlist", methods=["POST"])
def get_playlist_info():
    data = request.json
    url = data.get("url", "").strip()
    if not url:
        return jsonify({"error": "No URL provided"}), 400

    cmd = ["yt-dlp", "--flat-playlist", "--socket-timeout", "30", "-J", url]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            return jsonify({"error": result.stderr.strip().split("\n")[-1]}), 400

        info = json.loads(result.stdout)
        entries = info.get("entries", [])
        urls = [entry.get("url") for entry in entries if entry.get("url")]
        return jsonify({"urls": urls})
    except subprocess.TimeoutExpired:
        return jsonify({"error": "Timed out fetching playlist info"}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 400



def telegram_callback(data, token=None):
    return f"{data}|{token}" if token else data


def build_telegram_menu(formats, is_image=False, token=None, qualities=False, image_audio=False):
    if is_image:
        buttons = [[InlineKeyboardButton("🖼️ Descargar imagen", callback_data=telegram_callback("dl|image", token))]]
        if image_audio:
            buttons.append([InlineKeyboardButton("🎬 Vídeo con música", callback_data=telegram_callback("dl|image_audio", token))])
    elif qualities:
        buttons = [[InlineKeyboardButton(f["label"], callback_data=telegram_callback(f"dl|f|{f['id']}", token))] for f in formats[:8]]
        buttons.append([InlineKeyboardButton("⬅️ Volver", callback_data=telegram_callback("menu|back", token))])
    else:
        buttons = [[
            InlineKeyboardButton("🎬 Vídeo", callback_data=telegram_callback("dl|best", token)),
            InlineKeyboardButton("🎵 Audio MP3", callback_data=telegram_callback("dl|audio", token)),
        ]]
        if formats:
            buttons.append([InlineKeyboardButton("⚙️ Elegir calidad", callback_data=telegram_callback("menu|qualities", token))])

    buttons.append([InlineKeyboardButton("✖️ Cancelar", callback_data=telegram_callback("dl|cancel", token))])
    return InlineKeyboardMarkup(buttons)


def first_url_from_text(text):
    if not text:
        return None
    match = re.search(r"https?://\S+", text)
    return match.group(0) if match else None


async def telegram_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    chat_id = update.effective_chat.id
    user = update.effective_user

    if acl_is_approved(chat_id):
        await update.message.reply_text(
            "👋 ¡Hola! Envíame un enlace de vídeo o imagen y elige cómo descargarlo.\n\nUsa /help para ver las opciones."
        )
        return

    code = secrets.token_hex(3).upper()
    pending_codes[code] = {
        "chat_id": chat_id,
        "username": user.username or "",
        "first_name": user.first_name or "",
        "created_at": time.time(),
    }
    base_url = os.environ.get("RECLIP_BASE_URL", "").rstrip("/")
    web_hint = f"\nWeb: {base_url}" if base_url else ""
    await update.message.reply_text(
        f"Para acceder necesitas autorización.\n\n"
        f"Tu código de acceso es:\n\n"
        f"<code>{code}</code>\n\n"
        f"Introduce este código en la sección de acceso de la web.{web_hint}",
        parse_mode="HTML",
    )


async def telegram_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👋 Envíame un enlace y elige vídeo, audio o imagen.\n\n"
        "/start — Acceder al bot\n"
        "/cookies — Configurar cookies de sitios que requieren autenticación\n"
        "/cancel — Cancelar la configuración de cookies\n"
        "/help — Mostrar esta ayuda"
    )


async def telegram_cookies(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    chat_id = update.effective_chat.id
    if not acl_is_approved(chat_id):
        await update.message.reply_text("No tienes acceso. Usa /start primero.")
        return

    pending_cookies_setup[chat_id] = time.time()
    await update.message.reply_text(
        "Enviame el contenido de cookies.txt en formato Netscape.\n\n"
        "Pega el texto completo en un solo mensaje.\n\n"
        "Ejemplo:\n"
        "<code>.instagram.com  TRUE  /  FALSE  0  sessionid  abc123...</code>\n\n"
        "Para cancelar, usa /cancel.",
        parse_mode="HTML",
    )


async def telegram_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    chat_id = update.effective_chat.id
    removed = pending_cookies_setup.pop(chat_id, None)
    if removed:
        await update.message.reply_text("Operacion cancelada.")
    else:
        await update.message.reply_text("No hay ninguna operacion pendiente de cancelar.")


async def telegram_on_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return

    chat_id = update.effective_chat.id
    if not acl_is_approved(chat_id):
        await update.message.reply_text(
            "No tienes acceso. Usa /start para obtener tu codigo de acceso e introdicelo en la web."
        )
        return

    if chat_id in pending_cookies_setup:
        content = (update.message.text or "").strip()
        if not content:
            await update.message.reply_text("No recibi contenido. Envia el texto de las cookies o usa /cancel.")
            return
        normalized, err = normalize_cookies(content)
        if err:
            await update.message.reply_text(
                f"Formato invalido: {err}\n\n"
                "Asegurate de exportar las cookies en formato Netscape "
                "(campos separados por tabuladores).\n"
                "Usa /cancel para salir o vuelve a enviar el contenido."
            )
            return
        try:
            with open(ADMIN_COOKIES_PATH, "w", encoding="utf-8") as f:
                f.write(normalized)
            await update.message.reply_text(
                "Cookies guardadas correctamente. Ya puedes descargar desde sitios que requieren autenticacion."
            )
        except OSError as e:
            await update.message.reply_text(f"Error al guardar las cookies: {e}. Intenta de nuevo o usa el panel web.")
        finally:
            del pending_cookies_setup[chat_id]
        return

    url = first_url_from_text(update.message.text or "")
    if not url:
        await update.message.reply_text("No detecte un enlace valido. Enviame una URL que empiece con http:// o https://")
        return

    loading_msg = await update.message.reply_text("Analizando enlace...")
    info = None
    try:
        info = await asyncio.to_thread(fetch_video_info, url, 60)
    except subprocess.TimeoutExpired:
        await loading_msg.edit_text("Se agoto el tiempo al leer info del video.")
        return
    except Exception as e:
        if not error_is_no_media(str(e)):
            await loading_msg.edit_text(f"No pude leer ese enlace: {e}")
            return

    image_audio = instagram_image_audio_format(url, info)
    is_image = info is None or info_is_image(info) or bool(image_audio)
    if is_image and await asyncio.to_thread(instagram_gallery_has_audio, url):
        image_audio = "gallery"
    formats = [] if is_image else build_quality_options(info)
    chat_id = update.effective_chat.id
    discard_images_pending(chat_sessions.get(chat_id))
    chat_sessions[chat_id] = {
        "url": url,
        "title": (info.get("title") or "").strip() if info else "",
        "formats": formats,
        "is_image": is_image,
        "image_audio_format": image_audio,
        "menu_token": secrets.token_hex(4),
    }

    if is_image:
        title = (info.get("title") or "Imagen") if info else "Imagen"
        text = f"🖼️ {title}\n\nElige cómo descargarlo:"
        host = (urlparse(url).hostname or "").lower()
        if not image_audio and (host == "instagram.com" or host.endswith(".instagram.com")):
            text += "\nSi la publicación tiene música, puede que Instagram no permita obtenerla."
    else:
        title = info.get("title", "Sin titulo")
        uploader = info.get("uploader") or "desconocido"
        duration = format_duration(info.get("duration"))
        text = f"🎬 {title}\nCanal: {uploader}\nDuración: {duration}\n\nElige cómo descargarlo:"
    chat_sessions[chat_id]["menu_text"] = text
    await loading_msg.edit_text(text, reply_markup=build_telegram_menu(formats, is_image, chat_sessions[chat_id]["menu_token"], image_audio=bool(image_audio)))


async def telegram_send_file(chat_id, bot, path, filename):
    size_mb = os.path.getsize(path) / (1024 * 1024)
    if size_mb > 49:
        base_url = os.environ.get("RECLIP_BASE_URL", "").rstrip("/")
        if not base_url:
            raise RuntimeError(
                f"El archivo pesa {size_mb:.0f} MB y supera el limite de 49 MB de Telegram, "
                "y RECLIP_BASE_URL no esta configurado para generar un enlace de descarga."
            )
        token = uuid.uuid4().hex
        download_tokens[token] = {"path": path, "filename": filename}
        link = f"{base_url}/dl/{token}"
        await bot.send_message(
            chat_id=chat_id,
            text=(
                f"El archivo pesa {size_mb:.0f} MB y supera el limite de Telegram.\n\n"
                f"Descargalo desde este enlace (expira tras la primera descarga):\n{link}"
            ),
        )
        return
    with open(path, "rb") as f:
        await bot.send_document(chat_id=chat_id, document=f, filename=filename)


def discard_images_pending(session):
    pending = session.pop("images_pending", None) if session else None
    if pending and pending.get("workdir"):
        shutil.rmtree(pending["workdir"], ignore_errors=True)


def build_images_pending_menu(pending, token=None):
    count = len(pending["files"])
    markup = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🖼️ Imágenes sueltas", callback_data=telegram_callback("img|loose", token)),
            InlineKeyboardButton("📦 Archivo ZIP", callback_data=telegram_callback("img|zip", token)),
        ],
        [InlineKeyboardButton("✖️ Cancelar", callback_data=telegram_callback("img|cancel", token))],
    ])
    return f"Encontré {count} imágenes. ¿Cómo quieres recibirlas?", markup


def download_image_audio_video(prefix, url, format_id, title, timeout=300):
    workdir = image_workdir(prefix)
    output = os.path.join(DOWNLOAD_DIR, f"{prefix}.mp4")
    try:
        if format_id == "gallery":
            files = gallery_dl_fetch(prefix, url, timeout, include_audio=True)
        else:
            files = gallery_dl_fetch(prefix, url, timeout)
        images = [path for path, _ in files if os.path.splitext(path)[1].lower() in {".jpg", ".jpeg", ".png", ".webp"}]
        if len(images) != 1:
            raise RuntimeError("No se encontró una única imagen para crear el vídeo.")
        if format_id == "gallery":
            audio_files = [path for path, _ in files if os.path.splitext(path)[1].lower() in {".mp3", ".m4a", ".aac", ".opus", ".ogg", ".wav"}]
        else:
            audio_template = os.path.join(workdir, "reclip_audio.%(ext)s")
            cmd = ["yt-dlp", "--no-playlist", "--socket-timeout", "30", "-f", format_id, "-o", audio_template]
            cmd += yt_dlp_cookies_args()
            cmd.append(url)
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            audio_files = glob.glob(os.path.join(workdir, "reclip_audio.*")) if not result.returncode else []
            audio_files = [path for path in audio_files if not path.endswith((".part", ".ytdl")) and os.path.isfile(path)]
        if len(audio_files) != 1:
            raise RuntimeError("No se pudo obtener la música de esta publicación.")
        cmd = [
            "ffmpeg", "-y", "-loop", "1", "-i", images[0], "-i", audio_files[0],
            "-map", "0:v:0", "-map", "1:a:0", "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
            "-c:v", "mpeg4", "-q:v", "3", "-pix_fmt", "yuv420p", "-c:a", "aac",
            "-shortest", "-movflags", "+faststart", output,
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if result.returncode or not os.path.isfile(output) or not os.path.getsize(output):
            raise RuntimeError("No se pudo crear el vídeo con música.")
        return output, sanitize_filename(title, os.path.basename(output))
    except BaseException:
        if os.path.exists(output):
            os.remove(output)
        raise
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


async def telegram_send_download(chat_id, bot, url, title, format_choice, format_id=None):
    prefix = f"tg_{uuid.uuid4().hex[:10]}"
    if format_choice == "image":
        await telegram_send_images(chat_id, bot, url, title, prefix)
        return

    path = None
    try:
        if format_choice == "image_audio":
            path, filename = await asyncio.to_thread(download_image_audio_video, prefix, url, format_id, title, 300)
        else:
            path, filename = await asyncio.to_thread(
                download_sync, prefix, url, format_choice, format_id, title, 300,
            )
        await telegram_send_file(chat_id, bot, path, filename)
    finally:
        if path and os.path.exists(path) and not any(
            t["path"] == path for t in download_tokens.values()
        ):
            try:
                os.remove(path)
            except OSError:
                pass


async def telegram_send_images(chat_id, bot, url, title, prefix):
    files = await asyncio.to_thread(gallery_dl_fetch, prefix, url, 300)
    workdir = image_workdir(prefix)

    if len(files) >= IMAGE_ZIP_MIN_FILES:
        zip_path = zip_image_files(files, os.path.join(DOWNLOAD_DIR, f"{prefix}.zip"))
        shutil.rmtree(workdir, ignore_errors=True)
        filename = sanitize_filename(title, os.path.basename(zip_path))
        try:
            await telegram_send_file(chat_id, bot, zip_path, filename)
        finally:
            if os.path.exists(zip_path) and not any(
                t["path"] == zip_path for t in download_tokens.values()
            ):
                try:
                    os.remove(zip_path)
                except OSError:
                    pass
        return

    if len(files) == 1:
        path, fname = files[0]
        fname = sanitize_filename(title, fname)
        try:
            await telegram_send_file(chat_id, bot, path, fname)
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
        return

    chat_sessions[chat_id]["images_pending"] = {
        "prefix": prefix,
        "workdir": workdir,
        "files": files,
        "url": url,
        "title": title,
        "created_at": time.time(),
    }


async def handle_images_callback(query, context, data, chat_id, session):
    pending = session.get("images_pending")
    if not pending:
        await query.edit_message_text("No hay imagenes pendientes.")
        return

    if data == "img|cancel":
        await query.edit_message_text("Operacion cancelada.")
        return

    files = pending["files"]
    actor = query.from_user.username or query.from_user.first_name or str(chat_id)

    if data == "img|zip":
        await query.edit_message_text("Comprimiendo imagenes...")
        zip_path = await asyncio.to_thread(
            zip_image_files,
            files,
            os.path.join(DOWNLOAD_DIR, f"{pending['prefix']}.zip"),
        )
        filename = sanitize_filename(pending.get("title", ""), os.path.basename(zip_path))
        await telegram_send_file(chat_id, context.bot, zip_path, filename)
        log_download_event(
            source="telegram",
            url=pending["url"],
            title=pending.get("title", ""),
            format_choice="image",
            actor=actor,
            filename=filename,
        )
        acl_increment_downloads(chat_id)
        await context.bot.send_message(chat_id=chat_id, text="Listo. Si quieres otro, enviame otro enlace.")
        return

    await query.edit_message_text(f"Enviando {len(files)} imagenes...")
    for path, fname in files:
        await telegram_send_file(chat_id, context.bot, path, fname)
    log_download_event(
        source="telegram",
        url=pending["url"],
        title=pending.get("title", ""),
        format_choice="image",
        actor=actor,
        filename=files[0][1],
    )
    acl_increment_downloads(chat_id)
    await context.bot.send_message(chat_id=chat_id, text="Listo. Si quieres otro, enviame otro enlace.")


async def telegram_on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return
    await query.answer()

    data = query.data or ""
    chat_id = query.message.chat_id if query.message else None
    if chat_id is None:
        return

    session = chat_sessions.get(chat_id)
    if not session:
        await query.edit_message_text("No tengo una URL activa. Enviame un enlace primero.")
        return

    token = session.get("menu_token")
    if token:
        if not data.endswith(f"|{token}"):
            await query.edit_message_text("Este menú ya no está activo. Usa el menú del enlace más reciente.")
            return
        data = data[:-(len(token) + 1)]

    if data in ("menu|qualities", "menu|back"):
        await query.edit_message_text(
            session.get("menu_text", "Elige cómo descargarlo:"),
            reply_markup=build_telegram_menu(session.get("formats", []), token=token, qualities=data == "menu|qualities"),
        )
        return

    if data == "dl|cancel":
        discard_images_pending(session)
        chat_sessions.pop(chat_id, None)
        await query.edit_message_text("Operacion cancelada.")
        return

    if data.startswith("img|"):
        try:
            await handle_images_callback(query, context, data, chat_id, session)
        except subprocess.TimeoutExpired:
            await context.bot.send_message(chat_id=chat_id, text="Tiempo agotado al preparar los archivos.")
        except Exception as e:
            await context.bot.send_message(chat_id=chat_id, text=f"Error al enviar las imagenes: {e}")
        finally:
            discard_images_pending(session)
        return

    if not data.startswith("dl|"):
        return

    format_choice = "video"
    format_id = None
    if data == "dl|audio":
        format_choice = "audio"
    elif data == "dl|best":
        format_choice = "video"
    elif data == "dl|image":
        format_choice = "image"
    elif data == "dl|image_audio" and session.get("image_audio_format"):
        format_choice = "image_audio"
        format_id = session["image_audio_format"]
    elif data.startswith("dl|f|"):
        format_choice = "video"
        format_id = data.split("|", 2)[2]
    else:
        await query.edit_message_text("Opcion no valida.")
        return

    await query.edit_message_text("Descargando... esto puede tardar un poco.")
    try:
        await telegram_send_download(
            chat_id=chat_id,
            bot=context.bot,
            url=session["url"],
            title=session.get("title", ""),
            format_choice=format_choice,
            format_id=format_id,
        )
        pending = chat_sessions.get(chat_id, {}).get("images_pending")
        if pending:
            text, markup = build_images_pending_menu(pending, token)
            await query.edit_message_text(text, reply_markup=markup)
            return
        actor = query.from_user.username or query.from_user.first_name or str(chat_id)
        log_download_event(
            source="telegram",
            url=session["url"],
            title=session.get("title", ""),
            format_choice=format_choice,
            actor=actor,
        )
        await context.bot.send_message(chat_id=chat_id, text="Listo. Si quieres otro, enviame otro enlace.")
        acl_increment_downloads(chat_id)
    except subprocess.TimeoutExpired:
        await context.bot.send_message(chat_id=chat_id, text="Tiempo agotado durante la descarga (5 min).")
    except Exception as e:
        await context.bot.send_message(chat_id=chat_id, text=f"Error al descargar o enviar: {e}")


@app.route("/health", methods=["GET"])
def health():
    state, healthy = telegram_health.status(
        bool(os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()), telegram_thread,
        float(os.environ.get("TELEGRAM_HANDLER_TIMEOUT", "900")),
    )
    response = jsonify({"status": "ok" if healthy else "unhealthy", "web": "ok", "telegram": state})
    response.headers["Cache-Control"] = "no-store"
    return response, 200 if healthy else 503


def monitored_telegram_handler(handler):
    @wraps(handler)
    async def monitored(update, context):
        telegram_health.handling(True)
        try:
            return await handler(update, context)
        finally:
            telegram_health.handling(False)
    return monitored


if TELEGRAM_LIB_AVAILABLE:
    class MonitoredTelegramBot(ExtBot):
        async def get_updates(self, *args, **kwargs):
            try:
                updates = await super().get_updates(*args, **kwargs)
            except Exception as error:
                telegram_health.polled("connection_error" if isinstance(error, NetworkError) else "polling_error")
                raise
            telegram_health.polled()
            return updates


async def telegram_heartbeat(application):
    while True:
        telegram_health.tick(application.running and application.updater.running)
        await asyncio.sleep(5)


def start_telegram_bot():
    global telegram_thread, telegram_started

    with telegram_lock:
        if telegram_started:
            return
        telegram_started = True

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        app.logger.info("Telegram bot disabled: TELEGRAM_BOT_TOKEN is not set")
        return

    if not TELEGRAM_LIB_AVAILABLE:
        app.logger.warning("Telegram bot disabled: install python-telegram-bot")
        return

    def run_bot():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        application = None
        heartbeat = None
        try:
            application = Application.builder().bot(MonitoredTelegramBot(token=token)).build()
            application.add_handler(CommandHandler("start", monitored_telegram_handler(telegram_start)))
            application.add_handler(CommandHandler("help", monitored_telegram_handler(telegram_help)))
            application.add_handler(CommandHandler("cookies", monitored_telegram_handler(telegram_cookies)))
            application.add_handler(CommandHandler("cancel", monitored_telegram_handler(telegram_cancel)))
            application.add_handler(CallbackQueryHandler(monitored_telegram_handler(telegram_on_callback)))
            application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, monitored_telegram_handler(telegram_on_message)))
            loop.run_until_complete(application.initialize())
            loop.run_until_complete(application.start())
            loop.run_until_complete(application.updater.start_polling(drop_pending_updates=True))
            heartbeat = loop.create_task(telegram_heartbeat(application))
            loop.run_forever()
        except Exception:
            app.logger.exception("Telegram bot crashed")
        finally:
            telegram_health.tick(False)
            if heartbeat is not None:
                heartbeat.cancel()
            try:
                if application is not None:
                    if application.updater.running:
                        loop.run_until_complete(application.updater.stop())
                    if application.running:
                        loop.run_until_complete(application.stop())
                    loop.run_until_complete(application.shutdown())
            except Exception:
                pass
            loop.close()

    telegram_thread = threading.Thread(target=run_bot, name="telegram-bot", daemon=True)
    telegram_thread.start()


# ---------------------------------------------------------------------------
# ACL web API
# ---------------------------------------------------------------------------

@app.route("/api/acl/approve", methods=["POST"])
def acl_approve_code():
    if not admin_session_active():
        return jsonify({"error": "Unauthorized"}), 401

    data = request.json or {}
    code = (data.get("code") or "").strip().upper()
    if not code:
        return jsonify({"error": "No code provided"}), 400

    entry = pending_codes.pop(code, None)
    if not entry:
        return jsonify({"error": "Invalid or expired code"}), 404


    if time.time() - entry["created_at"] > 1800:
        return jsonify({"error": "Code has expired"}), 410

    acl_approve(entry["chat_id"], entry["username"], entry["first_name"])
    return jsonify({"ok": True, "chat_id": entry["chat_id"], "username": entry["username"]})


@app.route("/api/acl/users", methods=["GET"])
def acl_list_users():
    if not admin_session_active():
        return jsonify({"error": "Unauthorized"}), 401
    return jsonify(acl_load())


@app.route("/api/acl/block", methods=["POST"])
def acl_block_user():
    if not admin_session_active():
        return jsonify({"error": "Unauthorized"}), 401

    data = request.json or {}
    chat_id = str(data.get("chat_id", "")).strip()
    if not chat_id:
        return jsonify({"error": "No chat_id provided"}), 400
    with acl_lock:
        acl_data = acl_load()
        if chat_id not in acl_data:
            return jsonify({"error": "User not found"}), 404
        acl_data[chat_id]["blocked"] = True
        acl_save(acl_data)
    return jsonify({"ok": True})


@app.route("/api/acl/unblock", methods=["POST"])
def acl_unblock_user():
    if not admin_session_active():
        return jsonify({"error": "Unauthorized"}), 401

    data = request.json or {}
    chat_id = str(data.get("chat_id", "")).strip()
    if not chat_id:
        return jsonify({"error": "No chat_id provided"}), 400
    with acl_lock:
        acl_data = acl_load()
        if chat_id not in acl_data:
            return jsonify({"error": "User not found"}), 404
        acl_data[chat_id]["blocked"] = False
        acl_save(acl_data)
    return jsonify({"ok": True})


@app.route("/dl/<token>")
def download_page(token):
    entry = download_tokens.get(token)
    if not entry:
        return "Enlace no valido o ya utilizado.", 404
    path = entry["path"]
    filename = entry["filename"]
    if not os.path.exists(path):
        download_tokens.pop(token, None)
        return "El archivo ya no esta disponible.", 410

    from flask import render_template_string
    return render_template_string("""<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Descargar — ReClip</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Instrument+Serif:ital@0;1&family=DM+Mono:wght@400;500&display=swap" rel="stylesheet">
<style>
*{margin:0;padding:0;box-sizing:border-box}
body{font-family:'DM Mono',monospace;background:#f4f1eb;color:#3a3a38;min-height:100vh;display:flex;align-items:center;justify-content:center}
body::after{content:'';position:fixed;inset:0;opacity:0.03;pointer-events:none;background-image:url("data:image/svg+xml,%3Csvg viewBox='0 0 256 256' xmlns='http://www.w3.org/2000/svg'%3E%3Cfilter id='noise'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='0.9' numOctaves='4' stitchTiles='stitch'/%3E%3C/filter%3E%3Crect width='100%25' height='100%25' filter='url(%23noise)'/%3E%3C/svg%3E");background-size:128px}
.card{background:#fff;border:1.5px solid #e2ded6;border-radius:14px;padding:48px 40px;text-align:center;max-width:440px;width:90%;position:relative;z-index:1}
.card h1{font-family:'Instrument Serif',serif;font-size:2.4rem;font-weight:400;letter-spacing:-0.03em;margin-bottom:12px}
.card h1 em{font-style:italic;color:#e85d2a}
.card p{font-size:0.8rem;color:#9c9889;margin-bottom:32px;line-height:1.6}
.btn{display:inline-block;background:#e85d2a;color:#fff;text-decoration:none;padding:14px 40px;border-radius:10px;font-family:'DM Mono',monospace;font-size:0.85rem;letter-spacing:0.03em;transition:background 0.2s}
.btn:hover{background:#d04e1f}
.note{font-size:0.68rem;color:#9c9889;margin-top:20px}
</style>
</head>
<body>
<div class="card">
<h1><em>↓</em> Descargar</h1>
<p>Haz clic en el boton para descargar <strong>{{ filename }}</strong>.<br>El enlace expira tras la primera descarga.</p>
<a class="btn" href="/dl/{{ token }}/download">Descargar archivo</a>
<p class="note">El archivo se eliminara automaticamente despues de la descarga.</p>
</div>
</body>
</html>""", filename=filename, token=token)


@app.route("/dl/<token>/download")
def download_by_token(token):
    entry = download_tokens.get(token)
    if not entry:
        return "Enlace no valido o ya utilizado.", 404
    path = entry["path"]
    filename = entry["filename"]
    if not os.path.exists(path):
        download_tokens.pop(token, None)
        return "El archivo ya no esta disponible.", 410

    def stream_and_delete():
        try:
            with open(path, "rb") as f:
                yield from f
        finally:
            try:
                os.remove(path)
            except OSError:
                pass
            download_tokens.pop(token, None)

    from flask import Response, stream_with_context
    import mimetypes
    mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    headers = {"Content-Disposition": f'attachment; filename="{filename}"'}
    return Response(stream_with_context(stream_and_delete()), headers=headers, mimetype=mime)


@app.route("/api/download", methods=["POST"])
def start_download():
    data = request.json
    url = data.get("url", "").strip()
    format_choice = data.get("format", "video")
    format_id = data.get("format_id")
    title = data.get("title", "")

    if not url:
        return jsonify({"error": "No URL provided"}), 400

    job_id = uuid.uuid4().hex[:10]
    web_user = web_session_user()
    actor = web_user.get("label") or web_user.get("code") or "web"
    jobs[job_id] = {
        "status": "downloading",
        "url": url,
        "title": title,
        "format": format_choice,
        "actor": actor,
    }

    thread = threading.Thread(target=run_download, args=(job_id, url, format_choice, format_id))
    thread.daemon = True
    thread.start()

    return jsonify({"job_id": job_id})


@app.route("/api/status/<job_id>")
def check_status(job_id):
    job = jobs.get(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    return jsonify({
        "status": job["status"],
        "error": job.get("error"),
        "filename": job.get("filename"),
        "files_count": job.get("files_count"),
    })


@app.route("/api/file/<job_id>")
def download_file(job_id):
    job = jobs.get(job_id)
    if not job or job["status"] != "done":
        return jsonify({"error": "File not ready"}), 404

    path = job["file"]
    filename = job["filename"]

    if not os.path.exists(path):
        jobs.pop(job_id, None)
        return jsonify({"error": "File not ready"}), 404

    def stream_and_delete():
        try:
            with open(path, "rb") as f:
                yield from f
        finally:
            try:
                os.remove(path)
            except OSError:
                pass
            jobs.pop(job_id, None)

    from flask import Response, stream_with_context
    import mimetypes
    mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    headers = {"Content-Disposition": f'attachment; filename="{filename}"'}
    return Response(stream_with_context(stream_and_delete()), headers=headers, mimetype=mime)


def _consume_job_file(job_id, job, index):
    served = job.setdefault("served", set())
    served.add(index)
    try:
        os.remove(job["files"][index][0])
    except OSError:
        pass
    if len(served) >= len(job["files"]):
        shutil.rmtree(job.get("workdir", ""), ignore_errors=True)
        jobs.pop(job_id, None)


@app.route("/api/file/<job_id>/<int:index>")
def download_file_index(job_id, index):
    job = jobs.get(job_id)
    files = job.get("files") if job and job.get("status") == "done" else None
    if not files or index >= len(files) or index in job.get("served", set()):
        return jsonify({"error": "File not ready"}), 404

    path, filename = files[index]
    if not os.path.exists(path):
        _consume_job_file(job_id, job, index)
        return jsonify({"error": "File not ready"}), 404

    def stream_and_delete():
        try:
            with open(path, "rb") as f:
                yield from f
        finally:
            _consume_job_file(job_id, job, index)

    from flask import Response, stream_with_context
    import mimetypes
    mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    headers = {"Content-Disposition": f'attachment; filename="{filename}"'}
    return Response(stream_with_context(stream_and_delete()), headers=headers, mimetype=mime)


@app.route("/api/zip/<job_id>")
def download_job_zip(job_id):
    job = jobs.get(job_id)
    files = job.get("files") if job and job.get("status") == "done" else None
    served = job.get("served", set()) if job else set()
    remaining = [f for i, f in enumerate(files or []) if i not in served]
    if not remaining:
        return jsonify({"error": "File not ready"}), 404

    zip_path = os.path.join(DOWNLOAD_DIR, f"{job_id}.zip")
    try:
        zip_image_files(remaining, zip_path)
    except OSError:
        return jsonify({"error": "File not ready"}), 404

    filename = sanitize_filename(job.get("title", ""), os.path.basename(zip_path))
    workdir = job.get("workdir", "")

    def stream_and_delete():
        try:
            with open(zip_path, "rb") as f:
                yield from f
        finally:
            try:
                os.remove(zip_path)
            except OSError:
                pass
            shutil.rmtree(workdir, ignore_errors=True)
            jobs.pop(job_id, None)

    from flask import Response, stream_with_context
    headers = {
        "Content-Disposition": f'attachment; filename="{filename}"',
        "Content-Type": "application/zip",
    }
    return Response(stream_with_context(stream_and_delete()), headers=headers)


start_cleanup_thread()
start_telegram_bot()

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    port = int(os.environ.get("PORT", 8899))
    host = os.environ.get("HOST", "127.0.0.1")
    app.run(host=host, port=port)
