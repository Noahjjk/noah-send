import os
import time
import uuid
import sqlite3
import asyncio
from pathlib import Path
from urllib.parse import quote, unquote
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, Response, JSONResponse

BASE_DIR = Path(__file__).resolve().parent
STORAGE = Path(os.environ.get("SEND_STORAGE", "/www/send_storage"))
FILES_DIR = STORAGE / "files"
FILES_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = STORAGE / "files.db"

MAX_FILE_SIZE = int(os.environ.get("MAX_FILE_SIZE", str(2 * 1024 ** 3)))
MAX_TOTAL_SIZE = int(os.environ.get("MAX_TOTAL_SIZE", str(12 * 1024 ** 3)))
TTL_SECONDS = int(os.environ.get("FILE_TTL", str(7 * 24 * 3600)))

NOAH_BASE = "https://jiankuo.top"
TIMEOUT = 15.0


def db():
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    with db() as con:
        con.execute(
            "CREATE TABLE IF NOT EXISTS files ("
            "id TEXT PRIMARY KEY, name TEXT NOT NULL, size INTEGER NOT NULL, "
            "mime TEXT, stored TEXT NOT NULL, created INTEGER NOT NULL, expires INTEGER NOT NULL)"
        )
        con.commit()


def cleanup_files():
    now = int(time.time())
    try:
        with db() as con:
            rows = con.execute("SELECT id, stored FROM files WHERE expires < ?", (now,)).fetchall()
            for r in rows:
                try:
                    (FILES_DIR / r["stored"]).unlink(missing_ok=True)
                except Exception:
                    pass
            con.execute("DELETE FROM files WHERE expires < ?", (now,))
            con.commit()
    except Exception:
        pass


async def _cleanup_loop():
    while True:
        try:
            cleanup_files()
        except Exception:
            pass
        await asyncio.sleep(1800)


@asynccontextmanager
async def lifespan(app):
    init_db()
    cleanup_files()
    task = asyncio.create_task(_cleanup_loop())
    try:
        yield
    finally:
        task.cancel()


app = FastAPI(lifespan=lifespan)


def safe_name(raw):
    name = unquote(raw or "file")
    name = name.replace("\\", "/").split("/")[-1].strip()
    name = "".join(ch for ch in name if ch >= " " and ch != "\x7f")
    if not name:
        name = "file"
    if len(name) > 180:
        stem, dot, ext = name.rpartition(".")
        if dot and len(ext) <= 12:
            name = stem[:160] + "." + ext
        else:
            name = name[:180]
    return name


def safe_ext(name):
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext and ext.isalnum() and len(ext) <= 10:
        return "." + ext
    return ".bin"


def serialize(row):
    r = dict(row)
    return {
        "id": r["id"],
        "name": r["name"],
        "size": r["size"],
        "mime": r["mime"],
        "created": r["created"],
        "expires": r["expires"],
        "created_at": time.strftime("%Y-%m-%d %H:%M", time.localtime(r["created"])),
        "expires_at": time.strftime("%Y-%m-%d %H:%M", time.localtime(r["expires"])),
        "url": "/api/files/" + r["id"],
    }


@app.get("/", response_class=HTMLResponse)
@app.get("/send", response_class=HTMLResponse)
async def send_page():
    return (BASE_DIR / "send.html").read_text(encoding="utf-8")


@app.post("/api/files/upload")
async def upload(request: Request):
    name = safe_name(request.query_params.get("name") or request.headers.get("x-file-name"))
    mime = (request.query_params.get("mime") or request.headers.get("content-type") or "application/octet-stream").split(";")[0].strip()
    if not mime:
        mime = "application/octet-stream"

    try:
        with db() as con:
            total = con.execute("SELECT COALESCE(SUM(size), 0) AS s FROM files").fetchone()["s"]
    except Exception:
        total = 0
    if total > MAX_TOTAL_SIZE:
        return JSONResponse({"code": 507, "msg": "服务器存储空间已满，请稍后再试。"}, status_code=507)

    cl = request.headers.get("content-length")
    if cl and cl.isdigit() and int(cl) > MAX_FILE_SIZE:
        return JSONResponse({"code": 413, "msg": "文件超过单文件上限（2GB）。"}, status_code=413)

    fid = uuid.uuid4().hex[:16]
    stored = fid + safe_ext(name)
    path = FILES_DIR / stored
    size = 0
    ok = True
    try:
        with open(path, "wb") as f:
            async for chunk in request.stream():
                if not chunk:
                    continue
                size += len(chunk)
                if size > MAX_FILE_SIZE:
                    ok = False
                    break
                f.write(chunk)
    except Exception:
        ok = False

    if (not ok) or size == 0:
        try:
            path.unlink(missing_ok=True)
        except Exception:
            pass
        if size == 0 and ok:
            return JSONResponse({"code": 400, "msg": "空文件无法上传。"}, status_code=400)
        return JSONResponse({"code": 413, "msg": "上传失败或文件超过 2GB 上限。"}, status_code=413)

    try:
        os.chmod(path, 0o644)
    except Exception:
        pass

    now = int(time.time())
    expires = now + TTL_SECONDS
    with db() as con:
        con.execute(
            "INSERT INTO files (id, name, size, mime, stored, created, expires) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (fid, name, size, mime, stored, now, expires),
        )
        con.commit()
        row = con.execute("SELECT * FROM files WHERE id = ?", (fid,)).fetchone()
    return {"code": 200, "item": serialize(row)}


@app.get("/api/files/list")
def files_list():
    cleanup_files()
    with db() as con:
        rows = con.execute("SELECT * FROM files ORDER BY created DESC LIMIT 200").fetchall()
    return {"code": 200, "items": [serialize(r) for r in rows]}


@app.api_route("/api/files/{fid}", methods=["GET", "HEAD"])
def download(fid: str, inline: int = 0):
    with db() as con:
        row = con.execute("SELECT * FROM files WHERE id = ?", (fid,)).fetchone()
    if not row:
        return JSONResponse({"code": 404, "msg": "文件不存在或已过期。"}, status_code=404)
    disp = "inline" if inline else "attachment"
    resp = Response(status_code=200)
    resp.headers["X-Accel-Redirect"] = "/_files/" + row["stored"]
    resp.headers["Content-Type"] = row["mime"] or "application/octet-stream"
    resp.headers["Content-Disposition"] = disp + "; filename=\"" + row["id"] + "\"; filename*=UTF-8''" + quote(row["name"])
    resp.headers["Cache-Control"] = "private, max-age=86400"
    return resp


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.post("/api/clipboard/public-send")
async def proxy_send(request: Request):
    body = await request.body()
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        r = await client.post(
            NOAH_BASE + "/api/clipboard/public-send",
            content=body,
            headers={"Content-Type": "application/json"},
        )
    return Response(content=r.content, status_code=r.status_code, media_type="application/json")


@app.get("/api/clipboard/public-list")
async def proxy_list():
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        r = await client.get(NOAH_BASE + "/api/clipboard/public-list")
    return Response(content=r.content, status_code=r.status_code, media_type="application/json")
