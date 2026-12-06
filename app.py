import json
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

app = FastAPI(title="ShadowFlow YouTube API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

YOUTUBE_URL_RE = re.compile(
    r"^https?://(www\.|m\.)?(youtube\.com|youtu\.be)/.+",
    re.IGNORECASE,
)


class InfoRequest(BaseModel):
    url: str


class SliceRequest(BaseModel):
    url: str
    startSeconds: float = Field(default=0.0, ge=0.0)
    durationSeconds: float = Field(default=60.0, ge=5.0, le=120.0)


def validate_url(url: str) -> str:
    cleaned = url.strip()
    if not YOUTUBE_URL_RE.match(cleaned):
        raise HTTPException(status_code=400, detail="Geçerli bir YouTube linki girin.")
    return cleaned


def run_ytdlp(args: list[str], timeout: int = 90) -> subprocess.CompletedProcess:
    cmd = [
        "yt-dlp",
        "--no-playlist",
        "--no-warnings",
        "--extractor-args",
        "youtube:player_client=android,ios,web",
        *args,
    ]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


@app.get("/health")
def health():
    return {"status": "ok", "service": "shadowflow-youtube-api"}


@app.post("/api/youtube/info")
def youtube_info(req: InfoRequest):
    url = validate_url(req.url)
    try:
        proc = run_ytdlp(["--dump-json", "--skip-download", url], timeout=45)
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="YouTube bilgisi alınırken zaman aşımı oldu.")

    if proc.returncode != 0 or not proc.stdout.strip():
        err = (proc.stderr or "Video bilgisi alınamadı.").strip().splitlines()[-1]
        raise HTTPException(status_code=422, detail=f"YouTube videosu okunamadı: {err}")

    try:
        meta = json.loads(proc.stdout.splitlines()[0])
    except Exception:
        raise HTTPException(status_code=500, detail="YouTube yanıtı çözümlenemedi.")

    return {
        "title": meta.get("title") or "YouTube Videosu",
        "speaker": meta.get("uploader") or meta.get("channel") or "YouTube",
        "durationSeconds": float(meta.get("duration") or 0.0),
        "thumbnailURL": meta.get("thumbnail"),
        "videoId": meta.get("id"),
    }


@app.post("/api/youtube/slice")
def youtube_slice(req: SliceRequest, background_tasks: BackgroundTasks):
    url = validate_url(req.url)
    work_dir = Path(tempfile.mkdtemp(prefix="sf_yt_"))
    raw_template = str(work_dir / "source.%(ext)s")
    out_m4a = work_dir / f"clip_{uuid.uuid4().hex[:8]}.m4a"

    start = max(0.0, req.startSeconds)
    end = start + min(120.0, max(5.0, req.durationSeconds))
    section_spec = f"*{start:.2f}-{end:.2f}"

    try:
        # Try fast partial section download first
        proc = run_ytdlp(
            [
                "-f",
                "bestaudio[ext=m4a]/bestaudio/best",
                "--download-sections",
                section_spec,
                "--force-keyframes-at-cuts",
                "-o",
                raw_template,
                url,
            ],
            timeout=120,
        )

        downloaded = [p for p in work_dir.glob("source.*") if p.is_file() and p.stat().st_size > 1024]

        # Fallback if partial section failed on a specific format
        if proc.returncode != 0 or not downloaded:
            proc2 = run_ytdlp(
                [
                    "-f",
                    "bestaudio[ext=m4a]/bestaudio/best",
                    "-o",
                    raw_template,
                    url,
                ],
                timeout=150,
            )
            downloaded = [p for p in work_dir.glob("source.*") if p.is_file() and p.stat().st_size > 1024]
            if proc2.returncode != 0 or not downloaded:
                err = (proc2.stderr or proc.stderr or "Ses indirilemedi.").strip().splitlines()[-1]
                shutil.rmtree(work_dir, ignore_errors=True)
                raise HTTPException(status_code=422, detail=f"YouTube sesi indirilemedi: {err}")

            # Trim exact range with ffmpeg
            ff = subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-ss",
                    f"{start:.2f}",
                    "-t",
                    f"{end - start:.2f}",
                    "-i",
                    str(downloaded[0]),
                    "-vn",
                    "-af",
                    "highpass=f=80,loudnorm=I=-16:TP=-1.5:LRA=11",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "128k",
                    "-ar",
                    "48000",
                    "-ac",
                    "1",
                    "-movflags",
                    "+faststart",
                    str(out_m4a),
                ],
                capture_output=True,
                text=True,
                timeout=90,
            )
        else:
            # Normalize & transcode cleanly to 48kHz AAC M4A
            ff = subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-i",
                    str(downloaded[0]),
                    "-t",
                    f"{end - start:.2f}",
                    "-vn",
                    "-af",
                    "highpass=f=80,loudnorm=I=-16:TP=-1.5:LRA=11",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "128k",
                    "-ar",
                    "48000",
                    "-ac",
                    "1",
                    "-movflags",
                    "+faststart",
                    str(out_m4a),
                ],
                capture_output=True,
                text=True,
                timeout=90,
            )

        if ff.returncode != 0 or not out_m4a.exists() or out_m4a.stat().st_size < 1024:
            shutil.rmtree(work_dir, ignore_errors=True)
            raise HTTPException(status_code=500, detail="Ses dosyası dönüştürülemedi.")

        background_tasks.add_task(shutil.rmtree, work_dir, True)
        return FileResponse(
            path=str(out_m4a),
            media_type="audio/mp4",
            filename=out_m4a.name,
        )
    except HTTPException:
        raise
    except subprocess.TimeoutExpired:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise HTTPException(status_code=504, detail="YouTube işleme zaman aşımına uğradı.")
    except Exception as exc:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise HTTPException(status_code=500, detail=f"Beklenmeyen hata: {exc}")
