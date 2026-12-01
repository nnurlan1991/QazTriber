from __future__ import annotations

import asyncio
import json
import os
import platform
import re
import sys
from pathlib import Path

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, StreamingResponse

from ..config import settings
from ..schemas import JobResponse, JobStatus, ModelResponse, ModelsStoragePathResponse, PreloadRequest, PreloadResponse, ResultResponse, SessionResponse, SystemInfoResponse, TranscriptionSegment
from ..services.gigaam import GigaAMService, MODELS, ModelPreloadManager, is_supported_language
from ..services.jobs import Job, JobManager

router = APIRouter(prefix="/api", tags=["transcriptions"])
SUPPORTED_EXTENSIONS = {".wav", ".mp3", ".m4a", ".flac", ".ogg", ".webm"}


def manager(request: Request) -> JobManager:
    return request.app.state.jobs


def job_response(job: Job) -> JobResponse:
    return JobResponse(
        id=job.id,
        status=job.status,
        progress=job.progress,
        stage=job.stage,
        error=job.error,
        error_code=job.error_code,
        model=job.model,  # type: ignore[arg-type]
        expected_language=job.expected_language,  # type: ignore[arg-type]
        filename=job.filename,
        stages=[{
            "name": s["name"],
            "status": s["status"],
            "progress": s["progress"],
            "detail": s["detail"],
        } for s in job.stages],
    )


def get_job(request: Request, job_id: str) -> Job:
    job = manager(request).get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Задача не найдена.")
    return job


@router.get("/models", response_model=list[ModelResponse])
def models(request: Request) -> list[ModelResponse]:
    gigaam = request.app.state.gigaam
    return [
        ModelResponse(**definition.__dict__, **gigaam.model_info(model_id))
        for model_id, definition in MODELS.items()
    ]


@router.get("/models/storage-path", response_model=ModelsStoragePathResponse)
def models_storage_path(request: Request) -> ModelsStoragePathResponse:
    """Returns the directory where model checkpoints are stored."""
    gigaam = request.app.state.gigaam
    path = gigaam.models_dir
    return ModelsStoragePathResponse(path=str(path), exists=path.is_dir())


@router.get("/system", response_model=SystemInfoResponse)
def system_info(request: Request) -> SystemInfoResponse:
    """Возвращает характеристики устройства для оценки времени транскрипции."""
    gigaam = request.app.state.gigaam
    device = GigaAMService.device()

    # Определяем CPU brand
    cpu_brand = platform.processor() or "Unknown CPU"
    if sys.platform == "darwin":
        try:
            import subprocess
            result = subprocess.run(
                ["sysctl", "-n", "machdep.cpu.brand_string"],
                capture_output=True, text=True, timeout=2,
            )
            if result.returncode == 0 and result.stdout.strip():
                cpu_brand = result.stdout.strip()
        except Exception:
            pass
    elif sys.platform == "win32":
        cpu_brand = platform.processor() or os.environ.get("PROCESSOR_IDENTIFIER", "Unknown CPU")

    # Определяем объём памяти
    memory_gb = 0.0
    try:
        if sys.platform == "darwin":
            import subprocess
            result = subprocess.run(
                ["sysctl", "-n", "hw.memsize"],
                capture_output=True, text=True, timeout=2,
            )
            if result.returncode == 0:
                memory_gb = int(result.stdout.strip()) / (1024 ** 3)
        elif sys.platform == "win32":
            import ctypes
            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]
            stat = MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(stat)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat))
            memory_gb = stat.ullTotalPhys / (1024 ** 3)
    except Exception:
        pass

    # Оценка скорости: множитель относительно реального времени
    # На основе empirics: модель 220M на MPS ~0.35x, на CPU ~1.2x
    # 600M примерно в 2x медленнее 220M
    if device == "mps":
        speed_220m = 0.35
        speed_600m = 0.70
        # Спайк v2 на MPS: RTF 0.05–0.06 (31.7s аудио → 1.5s инференс)
        speed_v2 = 0.06
    elif device == "cuda":
        speed_220m = 0.20
        speed_600m = 0.45
        speed_v2 = 0.05
    else:
        # CPU — зависит от ядер
        cpu_count = os.cpu_count() or 4
        base = max(0.8, 2.5 - cpu_count * 0.15)
        speed_220m = base
        speed_600m = base * 2.0
        # Спайк v2 на CPU (M-серия, 8 ядер): RTF 0.10–0.17
        speed_v2 = base * 0.12

    return SystemInfoResponse(
        device=device,
        cpu_count=os.cpu_count() or 1,
        cpu_brand=cpu_brand,
        memory_gb=round(memory_gb, 1),
        os=f"{platform.system()} {platform.release()}",
        arch=platform.machine(),
        speed_multiplier_220m=speed_220m,
        speed_multiplier_600m=speed_600m,
        speed_multiplier_v2=round(speed_v2, 2),
    )


def preload_response(preload: ModelPreloadManager) -> PreloadResponse:
    snapshot = preload.snapshot()
    return PreloadResponse(**snapshot)  # type: ignore[arg-type]


@router.get("/models/preload", response_model=PreloadResponse)
def preload_status(request: Request) -> PreloadResponse:
    return preload_response(request.app.state.preload)


@router.post("/models/preload", response_model=PreloadResponse, status_code=202)
def preload_models(request: Request, body: PreloadRequest | None = None) -> PreloadResponse:
    """Start downloading selected models (or all if body omitted).

    Body: ``{"models": ["220m", "600m"]}`` or ``null`` to download all.
    Without explicit body, FastAPI treats ``models`` as a query parameter —
    which previously caused silent download of ALL models regardless of user
    selection. We now require the JSON body form.
    """
    if request.app.state.preload.status == "downloading":
        return preload_response(request.app.state.preload)
    selected = body.models if body and body.models else None
    return PreloadResponse(**request.app.state.preload.start(selected))  # type: ignore[arg-type]


@router.post("/models/preload/cancel", response_model=PreloadResponse)
def cancel_preload(request: Request) -> PreloadResponse:
    """Отменяет загрузку моделей."""
    preload = request.app.state.preload
    snapshot = preload.cancel()
    return PreloadResponse(**snapshot)


@router.get("/sessions", response_model=list[SessionResponse])
def list_sessions(request: Request) -> list[SessionResponse]:
    """Сканирует jobs/ директорию и возвращает список сессий на диске.

    In-memory jobs (active) также включаются с их текущим статусом.
    Jobs без metadata.json помечаются как 'interrupted'.
    """
    jobs_dir = settings.jobs_dir
    sessions: list[SessionResponse] = []

    # Get in-memory jobs for status override
    mgr = manager(request)
    in_memory: dict[str, Job] = {}
    with mgr._lock:
        in_memory = dict(mgr._jobs)

    if not jobs_dir.is_dir():
        return []

    for job_dir in jobs_dir.iterdir():
        if not job_dir.is_dir():
            continue
        job_id = job_dir.name

        # Read metadata.json
        metadata_path = job_dir / "metadata.json"
        metadata: dict = {}
        if metadata_path.is_file():
            try:
                metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                pass

        # Determine status
        has_result = (job_dir / "transcription.txt").is_file()
        has_source = (job_dir / "source").is_file()

        # If job is in memory, use its live status
        if job_id in in_memory:
            live_job = in_memory[job_id]
            live_status = live_job.status.value
            if live_status in ("completed", "failed", "cancelled"):
                status = live_status
            else:
                status = "active"  # queued/preparing/loading_model/transcribing
        elif "status" in metadata:
            status = metadata["status"]
        elif has_result:
            status = "completed"
        else:
            status = "interrupted"

        # Determine created_at
        created_at = metadata.get("created_at")
        if created_at is None:
            # Fallback to directory mtime
            try:
                created_at = job_dir.stat().st_mtime
            except OSError:
                created_at = 0.0

        sessions.append(SessionResponse(
            id=job_id,
            status=status,
            created_at=created_at,
            filename=metadata.get("filename"),
            model=metadata.get("model"),
            expected_language=metadata.get("expected_language"),
            has_result=has_result,
            has_source=has_source,
            duration_seconds=metadata.get("duration_seconds"),
            error=metadata.get("error"),
        ))

    # Sort by created_at descending (newest first)
    sessions.sort(key=lambda s: s.created_at, reverse=True)
    return sessions


@router.delete("/models/{model_id}", status_code=204)
def delete_model(request: Request, model_id: str) -> None:
    if model_id not in MODELS:
        raise HTTPException(status_code=404, detail="Модель не найдена.")
    preload = request.app.state.preload
    if preload.status == "downloading":
        raise HTTPException(status_code=409, detail="Дождитесь окончания текущей загрузки моделей.")
    request.app.state.gigaam.delete(model_id)


@router.post("/transcriptions", response_model=JobResponse, status_code=202)
async def create_transcription(
    request: Request,
    file: UploadFile = File(...),
    model: str = Form(...),
    expected_language: str = Form("mixed"),
    start_seconds: float | None = Form(None),
    end_seconds: float | None = Form(None),
) -> JobResponse:
    if model not in MODELS:
        raise HTTPException(status_code=422, detail="Выберите модель 220M, 600M или v2.")
    if not is_supported_language(model, expected_language):
        raise HTTPException(status_code=422, detail="Недопустимый язык распознавания для выбранной модели.")
    filename = file.filename or "recording.webm"
    if Path(filename).suffix.lower() not in SUPPORTED_EXTENSIONS:
        raise HTTPException(status_code=415, detail="Поддерживаются WAV, MP3, M4A, FLAC, OGG и WEBM.")
    if start_seconds is not None and start_seconds < 0:
        raise HTTPException(status_code=422, detail="Начало обрезки не может быть отрицательным.")
    if end_seconds is not None and end_seconds <= (start_seconds or 0):
        raise HTTPException(status_code=422, detail="Конец обрезки должен быть позже начала.")

    job = manager(request).create(model, expected_language, Path(filename).name, start_seconds, end_seconds)
    received = 0
    try:
        with job.source_path.open("wb") as destination:
            while chunk := await file.read(1024 * 1024):
                received += len(chunk)
                if received > settings.max_upload_bytes:
                    raise HTTPException(status_code=413, detail="Аудиофайл превышает разрешённый размер.")
                destination.write(chunk)
    except Exception:
        manager(request).cancel(job.id)
        manager(request).delete(job.id)
        raise
    finally:
        await file.close()
    manager(request).enqueue(job)
    return job_response(job)


@router.get("/transcriptions/{job_id}", response_model=JobResponse)
def transcription(request: Request, job_id: str) -> JobResponse:
    return job_response(get_job(request, job_id))


@router.get("/transcriptions/{job_id}/events")
async def transcription_events(request: Request, job_id: str) -> StreamingResponse:
    job = get_job(request, job_id)

    async def stream():
        revision = -1
        while True:
            if await request.is_disconnected():
                break
            with job.condition:
                if revision != job.revision:
                    revision = job.revision
                    payload = job_response(job).model_dump(mode="json")
                    message = f"event: progress\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
                else:
                    message = None
                done = job.status in {JobStatus.completed, JobStatus.failed, JobStatus.cancelled}
            if message:
                yield message
            if done:
                break
            await asyncio.sleep(0.35)

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


@router.post("/transcriptions/{job_id}/cancel", response_model=JobResponse)
def cancel_transcription(request: Request, job_id: str) -> JobResponse:
    job = manager(request).cancel(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Задача не найдена.")
    return job_response(job)


@router.post("/transcriptions/{job_id}/pause", response_model=JobResponse)
def pause_transcription(request: Request, job_id: str) -> JobResponse:
    job = manager(request).pause(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Задача не найдена или не может быть приостановлена.")
    return job_response(job)


@router.post("/transcriptions/{job_id}/resume", response_model=JobResponse)
def resume_transcription(request: Request, job_id: str) -> JobResponse:
    job = manager(request).resume(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Задача не найдена или не может быть продолжена.")
    return job_response(job)


def _load_segments(job_id: str) -> list[TranscriptionSegment] | None:
    """Пословные таймкоды (v2) из transcription_segments.json, если есть."""
    path = settings.jobs_dir / job_id / "transcription_segments.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return [TranscriptionSegment(**item) for item in data]
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return None


@router.get("/transcriptions/{job_id}/result", response_model=ResultResponse)
def transcription_result(request: Request, job_id: str) -> ResultResponse:
    """Return transcription result.

    Works for both in-memory jobs and on-disk-only sessions (after backend
    restart). Falls back to reading transcription.txt + metadata.json from disk.
    """
    # Try in-memory job first (don't use get_job() — it raises 404 if not found)
    job = manager(request).get(job_id)
    segments = _load_segments(job_id)
    if job and job.status == JobStatus.completed and job.text is not None:
        return ResultResponse(
            id=job.id, text=job.text, model=job.model,
            expected_language=job.expected_language,
            duration_seconds=job.duration_seconds,
            segments=segments,
        )

    # Fallback: read from disk
    job_dir = settings.jobs_dir / job_id
    text_path = job_dir / "transcription.txt"
    metadata_path = job_dir / "metadata.json"

    if not text_path.is_file():
        raise HTTPException(status_code=409, detail="Результат ещё не готов.")

    try:
        text = text_path.read_text(encoding="utf-8")
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"Не удалось прочитать результат: {e}")

    # Read model/language/duration from metadata
    model = "220m"
    expected_language = "mixed"
    duration_seconds = None
    if metadata_path.is_file():
        try:
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            model = metadata.get("model", "220m")
            expected_language = metadata.get("expected_language", "mixed")
            duration_seconds = metadata.get("duration_seconds")
        except (OSError, json.JSONDecodeError):
            pass

    return ResultResponse(
        id=job_id, text=text, model=model,
        expected_language=expected_language,
        duration_seconds=duration_seconds,
        segments=segments,
    )


@router.get("/transcriptions/{job_id}/source")
async def get_source_audio(job_id: str, request: Request):
    """Return the original source audio file.

    Works for both in-memory jobs and on-disk-only sessions (after backend
    restart). Falls back to reading source file + metadata.json from disk.
    """
    # Try in-memory job first (don't use get_job() — it raises 404 if not found)
    job = manager(request).get(job_id)
    source_path = None
    original_filename = None

    if job and job.source_path and job.source_path.is_file():
        source_path = job.source_path
        original_filename = job.filename or job.source_path.name
    else:
        # Fallback: read from disk
        job_dir = settings.jobs_dir / job_id
        disk_source = job_dir / "source"
        if not disk_source.is_file():
            raise HTTPException(status_code=404, detail="Source audio not available")
        source_path = disk_source
        # Read original filename from metadata.json to determine extension
        metadata_path = job_dir / "metadata.json"
        if metadata_path.is_file():
            try:
                metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
                original_filename = metadata.get("filename")
            except (OSError, json.JSONDecodeError):
                pass

    # Detect actual audio format from file content (magic bytes).
    # MediaRecorder на macOS пишет MP4, но filename может быть .webm —
    # доверяем содержимому, а не расширению.
    media_type, ext = _detect_audio_format(source_path)

    # Use original filename for download, but correct extension if mismatched
    if original_filename and "." in original_filename:
        orig_ext = "." + original_filename.rsplit(".", 1)[-1].lower()
        if orig_ext != ext:
            # Replace extension to match actual format
            original_filename = original_filename.rsplit(".", 1)[0] + ext

    download_name = original_filename or f"{job_id}{ext}"
    return FileResponse(
        path=str(source_path),
        media_type=media_type,
        filename=download_name,
    )


def _detect_audio_format(path: Path) -> tuple[str, str]:
    """Detect audio format from file magic bytes. Returns (media_type, extension)."""
    try:
        with open(path, "rb") as f:
            header = f.read(12)
    except OSError:
        return "application/octet-stream", ""

    # MP4/M4A: bytes 4-7 are 'ftyp'
    if len(header) >= 8 and header[4:8] == b"ftyp":
        return "audio/mp4", ".m4a"
    # WebM/Matroska: EBML header
    if header[:4] == b"\x1a\x45\xdf\xa3":
        return "audio/webm", ".webm"
    # WAV: RIFF....WAVE
    if header[:4] == b"RIFF" and header[8:12] == b"WAVE":
        return "audio/wav", ".wav"
    # MP3: ID3 tag or frame sync
    if header[:3] == b"ID3" or (len(header) >= 2 and header[0] == 0xFF and (header[1] & 0xE0) == 0xE0):
        return "audio/mpeg", ".mp3"
    # FLAC
    if header[:4] == b"fLaC":
        return "audio/flac", ".flac"
    # OGG
    if header[:4] == b"OggS":
        return "audio/ogg", ".ogg"

    return "application/octet-stream", ""


@router.get("/sessions/{job_id}/files")
def session_files(job_id: str) -> dict:
    """Return the directory path and file listing for a session on disk.

    Works for both in-memory and on-disk-only (post-restart) sessions.
    Used by the UI to show 'Open folder' button and list session files.
    """
    job_dir = settings.jobs_dir / job_id
    if not job_dir.is_dir():
        raise HTTPException(status_code=404, detail="Сессия не найдена.")

    files: list[dict] = []
    for entry in sorted(job_dir.iterdir()):
        if not entry.is_file():
            continue
        try:
            size = entry.stat().st_size
        except OSError:
            size = 0
        # Categorize file
        name = entry.name
        if name == "source":
            kind = "audio"
        elif name == "transcription.txt":
            kind = "transcript"
        elif name == "metadata.json":
            kind = "metadata"
        elif name.endswith(".wav"):
            kind = "audio"
        elif name.endswith(".txt"):
            kind = "text"
        else:
            kind = "other"
        files.append({"name": name, "size": size, "kind": kind})

    return {
        "directory": str(job_dir),
        "files": files,
    }


@router.get("/transcriptions/{job_id}/result.txt")
def transcription_txt(request: Request, job_id: str) -> FileResponse:
    job = get_job(request, job_id)
    if job.status != JobStatus.completed or job.text is None:
        raise HTTPException(status_code=409, detail="Результат ещё не готов.")
    result_path = job.directory / "transcription.txt"
    result_path.write_text(job.text, encoding="utf-8")
    return FileResponse(result_path, media_type="text/plain; charset=utf-8", filename="qaztriber-transcription.txt")


@router.delete("/transcriptions/{job_id}", status_code=204)
def delete_transcription(request: Request, job_id: str) -> None:
    if not manager(request).delete(job_id):
        raise HTTPException(status_code=409, detail="Задачу нельзя удалить во время обработки.")


@router.get("/first-launch")
def check_first_launch() -> dict[str, bool]:
    """Возвращает {first_launch: bool}. Не создаёт маркер — только проверяет."""
    return {"first_launch": not settings.initialized_marker.exists()}


@router.post("/first-launch/initialize")
def mark_initialized() -> dict[str, bool]:
    """Создаёт маркер первого запуска."""
    marker = settings.initialized_marker
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("1", encoding="utf-8")
    return {"initialized": True}


_LEVEL_ORDER: dict[str, int] = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40, "CRITICAL": 50}
_LOG_LEVEL_RE = re.compile(r"\[(DEBUG|INFO|WARNING|ERROR|CRITICAL)\]")


@router.get("/logs")
def api_logs(
    tail: int = Query(default=100, ge=1, le=1000),
    level: str = Query(default="INFO"),
) -> dict[str, object]:
    log_path = settings.logs_dir / "sidecar.log"
    if not log_path.is_file():
        return {"lines": [], "total_in_file": 0, "returned": 0}

    try:
        raw = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {"lines": [], "total_in_file": 0, "returned": 0}

    all_lines = raw.splitlines()
    total_in_file = len(all_lines)

    # Apply tail
    if tail < total_in_file:
        all_lines = all_lines[-tail:]

    # Level filtering
    if level.upper() != "ALL":
        min_priority = _LEVEL_ORDER.get(level.upper(), 20)
        filtered: list[str] = []
        keep = False
        for line in all_lines:
            match = _LOG_LEVEL_RE.search(line)
            if match:
                line_level = _LEVEL_ORDER.get(match.group(1), 0)
                keep = line_level >= min_priority
            # Non-matching lines (stack traces) are kept if they follow a matching line
            if keep:
                filtered.append(line)
        all_lines = filtered

    # Enforce 1 MB response cap
    max_bytes = 1024 * 1024
    truncated = False
    cumulative = 0
    cutoff = 0
    for i, line in enumerate(all_lines):
        cumulative += len(line.encode("utf-8")) + 1  # +1 for newline in JSON array
        if cumulative > max_bytes:
            cutoff = i
            truncated = True
            break

    if truncated:
        all_lines = all_lines[:cutoff] + ["[truncated]"]

    return {"lines": all_lines, "total_in_file": total_in_file, "returned": len(all_lines)}
