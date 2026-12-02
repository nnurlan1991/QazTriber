from __future__ import annotations

import gc
import hashlib
import json
import logging
import os
import shutil
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import torch

logger = logging.getLogger(__name__)

from .audio import ffmpeg_executable, merge_chunk_texts, split_wav, split_wav_arrays
from .cpu_tuning import apply_torch_threads, batch_size as cpu_batch_size

# Источники моделей в порядке приоритета: родной CDN GigaAM (быстрый),
# наш сервер — fallback. Файлы идентичны, md5-хэши сверяются после скачивания.
MODEL_DOWNLOAD_BASES = (
    "https://cdn.chatwm.opensmodel.sberdevices.ru/GigaAM",
    "https://qaztribber.aidi-lab.kz/models/desktop",
)
_DOWNLOAD_ATTEMPTS = 5
_RETRY_PAUSE_SECONDS = 3.0


@dataclass(frozen=True)
class ModelDefinition:
    id: str
    title: str
    gigaam_name: str
    parameters: str
    description: str


MODELS: dict[str, ModelDefinition] = {
    "220m": ModelDefinition(
        id="220m",
        title="Быстрая — 220M",
        gigaam_name="multilingual_ctc",
        parameters="220M",
        description="Быстрая локальная расшифровка казахской и русской речи.",
    ),
    "v2": ModelDefinition(
        id="v2",
        title="Точная v2 (large-v.2) — 776M",
        gigaam_name="multilingual_v2_rnnt",
        parameters="776M",
        description="Новое поколение GigaAM-Multilingual-v2: пунктуация и регистр встроены, 21 язык, VAD-сегментация, пословные таймкоды.",
    ),
}

# Языки language-conditioning GigaAM-Multilingual-v2 (порядок из config.json модели).
V2_LANGUAGES: tuple[str, ...] = (
    "ru", "en", "kk", "ky", "uz", "be", "fr", "es", "ba", "ka", "hy",
    "ro", "tk", "az", "tg", "de", "it", "nl", "pl", "pt", "tt",
)

# Значения старого API (кнопки kazakh/russian/mixed в UI, настройки Rust-диктовки),
# которые имеют смысл и для v2.
_V2_LANGUAGE_ALIASES: dict[str, str | None] = {
    "mixed": None,
    "auto": None,
    "kazakh": "kk",
    "russian": "ru",
}

OLD_LANGUAGES: frozenset[str] = frozenset({"kazakh", "russian", "mixed"})


def v2_language_tag(language: str | None) -> str | None:
    """Значение старого API ('mixed'/'kazakh'/...) → тег conditioning v2; теги v2 проходят как есть.

    Неизвестный тег безопасно маппится в авто-режим (None): модель с unknown_policy='raise'
    иначе уронила бы транскрипцию.
    """
    if not language:
        return None
    if language in _V2_LANGUAGE_ALIASES:
        return _V2_LANGUAGE_ALIASES[language]
    return language if language in V2_LANGUAGES else None


def is_supported_language(model_id: str, language: str | None) -> bool:
    """Валидация expected_language для модели: старые значения для 220m, старые + теги v2 для v2."""
    if not language:
        return True
    if model_id == "v2":
        return language in OLD_LANGUAGES or language in V2_LANGUAGES
    return language in OLD_LANGUAGES


# Токенизаторы двух голов и нативный VAD скачиваются вместе с ckpt v2
# (имена ровно те, что ожидает gigaam._resolve_dual_tokenizers / load_model("vad")).
_V2_EXTRA_FILES: tuple[str, ...] = (
    "multilingual_v2_rnnt_raw_tokenizer.model",
    "multilingual_v2_rnnt_e2e_tokenizer.model",
    "vad.ckpt",
)


class ModelPreloadManager:
    """Скачивает чекпойнты на диск и сообщает честный прогресс скачивания."""

    def __init__(self, gigaam: "GigaAMService"):
        self.gigaam = gigaam
        self.status = "idle"
        self.progress = 0.0
        self.stage = "Модели ещё не подготовлены"
        self.error: str | None = None
        self.error_code: str | None = None
        self._lock = threading.RLock()
        self._cancelled = threading.Event()
        self._model_status: dict[str, dict[str, object]] = {
            mid: {"status": "pending", "progress": 0.0} for mid in MODELS
        }
        self._restore_status()

    # ------------------------------------------------------------------
    # snapshot / start / cancel
    # ------------------------------------------------------------------

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            return {
                "status": self.status,
                "progress": self.progress,
                "stage": self.stage,
                "error": self.error,
                "error_code": self.error_code,
                "models": [
                    {"model_id": mid, "status": s["status"], "progress": s["progress"]}
                    for mid, s in self._model_status.items()
                ],
            }

    def start(self, models: list[str] | None = None) -> dict[str, object]:
        with self._lock:
            if self.status == "downloading":
                return self.snapshot()
            self._cancelled.clear()
            self.status = "downloading"
            self.progress = 0.0
            self.stage = "Подготовка загрузки моделей…"
            self.error = None
            self.error_code = None
            # Determine which models to download
            if models:
                self._models_to_download = [m for m in models if m in MODELS]
            else:
                self._models_to_download = list(MODELS.keys())
            # Reset per-model status for selected models
            for mid in MODELS:
                if mid in self._models_to_download:
                    self._model_status[mid] = {"status": "pending", "progress": 0.0}
                else:
                    self._model_status[mid] = {"status": "completed" if self.gigaam.is_cached(mid) else "pending", "progress": 0.0}
        threading.Thread(target=self._run, name="qaztriber-model-preload", daemon=True).start()
        return self.snapshot()

    def cancel(self) -> dict[str, object]:
        """Request cancellation of ongoing download. Returns current snapshot."""
        with self._lock:
            self._cancelled.set()
            if self.status == "downloading":
                self.status = "cancelled"
                self.stage = "Загрузка отменена пользователем"
                self.error_code = "cancelled"
            self._persist_status()
        return self.snapshot()

    # ------------------------------------------------------------------
    # persistence
    # ------------------------------------------------------------------

    def _persist_status(self) -> None:
        """Persist download status to downloads.json for recovery across restarts."""
        try:
            from ..config import settings

            with self._lock:
                status_data = {
                    "status": self.status,
                    "progress": self.progress,
                    "stage": self.stage,
                    "error": self.error,
                    "error_code": self.error_code,
                    "timestamp": time.time(),
                }
            settings.downloads_status_path.parent.mkdir(parents=True, exist_ok=True)
            temp_path = settings.downloads_status_path.with_suffix(".json.tmp")
            temp_path.write_text(
                json.dumps(status_data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(temp_path, settings.downloads_status_path)
        except (OSError, json.JSONDecodeError):
            pass  # best-effort

    def _restore_status(self) -> None:
        """Restore download status from downloads.json. In-progress downloads become 'paused'."""
        try:
            from ..config import settings

            if not settings.downloads_status_path.is_file():
                return
            data = json.loads(settings.downloads_status_path.read_text(encoding="utf-8"))
            persisted_status = data.get("status", "idle")
            if persisted_status == "downloading":
                self.status = "paused"
                self.progress = data.get("progress", 0.0)
                self.stage = "Загрузка прервана. Нажмите «Продолжить» для возобновления."
                self.error_code = data.get("error_code")
            else:
                self.status = persisted_status
                self.progress = data.get("progress", 0.0)
                self.stage = data.get("stage", "Модели ещё не подготовлены")
                self.error = data.get("error")
                self.error_code = data.get("error_code")
        except (OSError, json.JSONDecodeError):
            pass  # best-effort

    # ------------------------------------------------------------------
    # download loop
    # ------------------------------------------------------------------

    def _run(self) -> None:
        try:
            self._cancelled.clear()
            models_to_download = getattr(self, "_models_to_download", list(MODELS.keys()))
            definitions = [MODELS[mid] for mid in models_to_download if mid in MODELS]
            for index, definition in enumerate(definitions):
                if self._cancelled.is_set():
                    break

                base = index / len(definitions)

                # Mark this model as downloading
                with self._lock:
                    self._model_status[definition.id] = {"status": "downloading", "progress": 0.0}

                def report(stage: str, fraction: float, base: float = base, did: str = definition.id) -> None:
                    with self._lock:
                        if self._cancelled.is_set():
                            return
                        self.stage = stage
                        self.progress = min(0.98, base + fraction / len(definitions))
                        self._model_status[did] = {"status": "downloading", "progress": fraction}

                self.gigaam.ensure_download(definition.id, report, self._cancelled.is_set)

                # Mark this model as completed
                with self._lock:
                    if not self._cancelled.is_set():
                        self._model_status[definition.id] = {"status": "completed", "progress": 1.0}
                self._persist_status()

                if self._cancelled.is_set():
                    break

            with self._lock:
                if self._cancelled.is_set():
                    self.status = "cancelled"
                    self.stage = "Загрузка отменена пользователем"
                    self.error_code = "cancelled"
                else:
                    self.status = "completed"
                    self.progress = 1.0
                    downloaded_names = ", ".join(d.parameters for d in definitions)
                    self.stage = f"Скачаны: {downloaded_names}. Приложение готово к работе."
                self._persist_status()
        except Exception as error:
            with self._lock:
                self.status = "failed"
                self.error = str(error)
                error_lower = str(error).lower()
                if "insufficient_disk_space" in error_lower:
                    self.error_code = "insufficient_disk_space"
                elif "checksum" in error_lower or "контрольная сумма" in error_lower:
                    self.error_code = "checksum_mismatch"
                elif "download" in error_lower or "timeout" in error_lower or "url" in error_lower:
                    self.error_code = "model_download_failed"
                else:
                    self.error_code = "unknown_error"
                self.stage = "Не удалось подготовить модели"
                self._persist_status()


class GigaAMService:
    """Потокобезопасный singleton: в памяти находится максимум одна модель."""

    def __init__(self, models_dir: Path):
        self.models_dir = models_dir
        self._model = None
        self._active_model_id: str | None = None
        self._lock = threading.RLock()
        # ponytail: одна модель держится тёплой 10 минут после последнего
        # использования (reload v2 стоил 40–80с на каждую задачу); при нехватке
        # памяти на слабых машинах уменьшить TTL здесь.
        self.idle_unload_seconds = 600
        self._idle_timer: threading.Timer | None = None
        apply_torch_threads()

    @staticmethod
    def device() -> str:
        return "mps" if torch.backends.mps.is_available() else "cpu"

    @staticmethod
    def _configure_bundled_ffmpeg() -> None:
        """Направляет внутренний вызов ИИ модели на FFmpeg из установщика.

        ИИ модель вызывает команду ``ffmpeg`` напрямую даже для уже нормализованного
        WAV. В Windows-пакете системный FFmpeg отсутствует, но imageio-ffmpeg
        поставляет собственный бинарник с другим именем.
        """
        import gigaam.preprocess as preprocess

        if getattr(preprocess, "_qaztriber_ffmpeg_configured", False):
            return
        original_run = preprocess.run

        def bundled_run(command: list[str], *args: object, **kwargs: object):
            if command and command[0] == "ffmpeg":
                command = [ffmpeg_executable(), *command[1:]]
            return original_run(command, *args, **kwargs)

        preprocess.run = bundled_run
        preprocess._qaztriber_ffmpeg_configured = True

    def is_cached(self, model_id: str) -> bool:
        return self.model_path(model_id).is_file()

    def is_loaded(self, model_id: str) -> bool:
        """Модель уже в памяти (нужно для warmup диктовки)."""
        return self._active_model_id == model_id and self._model is not None

    def unload_active(self) -> bool:
        """Выгружает активную модель из памяти (диктовка выключена)."""
        with self._lock:
            was_loaded = self._model is not None
            self.unload()
            return was_loaded

    def model_path(self, model_id: str) -> Path:
        if model_id not in MODELS:
            raise ValueError("Допустимы только модели 220M и v2.")
        return self.models_dir / f"{MODELS[model_id].gigaam_name}.ckpt"

    def model_info(self, model_id: str) -> dict[str, object]:
        path = self.model_path(model_id)
        return {
            "cached": path.is_file(),
            "storage_path": str(path) if path.is_file() else None,
            "size_bytes": path.stat().st_size if path.is_file() else 0,
        }

    @staticmethod
    def _format_bytes(value: int) -> str:
        return f"{value / (1024 * 1024):.0f} МБ"

    @staticmethod
    def _checksum(path: Path) -> str:
        digest = hashlib.md5()
        with path.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def _model_files(self, model_id: str) -> list[tuple[str, str | None]]:
        """Файлы модели: (имя файла, ожидаемый md5 или None — не проверяем)."""
        import gigaam

        name = MODELS[model_id].gigaam_name
        files: list[tuple[str, str | None]] = [(f"{name}.ckpt", gigaam._MODEL_HASHES.get(name))]
        if model_id == "v2":
            files.extend(
                (extra, gigaam._MODEL_HASHES.get("vad") if extra == "vad.ckpt" else None)
                for extra in _V2_EXTRA_FILES
            )
        return files

    def _download_one(
        self,
        target: Path,
        name: str,
        expected_hash: str | None,
        parameters: str,
        report: Callable[[str, float], None],
        cancelled: Callable[[], bool] | None,
    ) -> None:
        """Скачивает один файл модели: зеркала, повторы с докачкой, атомарная замена."""
        if target.exists():
            target.unlink()
        temporary = target.with_name(target.name + ".part")

        last_error: Exception | None = None
        for attempt in range(1, _DOWNLOAD_ATTEMPTS + 1):
            base = MODEL_DOWNLOAD_BASES[(attempt - 1) % len(MODEL_DOWNLOAD_BASES)]
            try:
                self._download_attempt(
                    temporary,
                    f"{base}/{name}",
                    target,
                    name,
                    expected_hash,
                    parameters,
                    report,
                    cancelled,
                )
                break  # успех
            except InterruptedError:
                raise
            except RuntimeError:
                # контрольная сумма и пр. — повторы не помогут
                raise
            except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
                last_error = error
                logger.warning(
                    "Download of %s failed (attempt %d/%d via %s): %s",
                    name,
                    attempt,
                    _DOWNLOAD_ATTEMPTS,
                    base,
                    error,
                )
                if attempt < _DOWNLOAD_ATTEMPTS:
                    report(
                        f"Соединение прервано ({name}). Повтор {attempt + 1}/{_DOWNLOAD_ATTEMPTS}…",
                        0.0,
                    )
                    if cancelled and cancelled():
                        raise InterruptedError("Загрузка отменена пользователем") from error
                    time.sleep(_RETRY_PAUSE_SECONDS)
            except Exception as error:
                logger.error(
                    "Download failed for %s: %s. Partial file preserved at %s",
                    name,
                    error,
                    temporary,
                )
                raise RuntimeError(
                    f"Не удалось скачать {parameters} ({name}): {error}"
                ) from error
        else:
            # Все попытки исчерпаны — последняя ошибка уходит в UI
            assert last_error is not None
            if isinstance(last_error, socket.timeout):
                logger.error(
                    "Download timeout for %s: %s. Partial file preserved at %s",
                    name,
                    last_error,
                    temporary,
                )
                raise RuntimeError(
                    f"Таймаут загрузки {parameters} ({name}): {last_error}"
                ) from last_error
            logger.error(
                "Download failed for %s: %s. Partial file preserved at %s",
                name,
                last_error,
                temporary,
            )
            raise RuntimeError(
                f"Не удалось скачать {parameters} ({name}): {last_error}"
            ) from last_error

        report(f"Файл {name} сохранён на диске.", 1.0)

    def _download_attempt(
        self,
        temporary: Path,
        url: str,
        target: Path,
        name: str,
        expected_hash: str | None,
        parameters: str,
        report: Callable[[str, float], None],
        cancelled: Callable[[], bool] | None,
    ) -> None:
        """Одна попытка скачивания с докачкой (.part); сетевые ошибки — наверх для повтора."""
        # Check for existing partial file for resume
        existing_size = 0
        if temporary.is_file():
            existing_size = temporary.stat().st_size
            if existing_size > 0:
                logger.info(
                    "Found partial download of %s: %s, attempting resume",
                    name,
                    self._format_bytes(existing_size),
                )
                report(
                    f"Возобновление загрузки {parameters} ({name}) "
                    f"с {self._format_bytes(existing_size)}…",
                    0.0,
                )
            else:
                temporary.unlink(missing_ok=True)
        else:
            report(f"Подключение к серверу для загрузки {parameters} ({name})…", 0.0)

        # Build request with Range header if resuming
        headers: dict[str, str] = {}
        mode = "wb"
        if existing_size > 0:
            headers["Range"] = f"bytes={existing_size}-"
            mode = "ab"

        request = urllib.request.Request(url, headers=headers)

        # CA-бандл certifi: в замороженных сборках (PyInstaller) у urllib нет
        # системного CA-стора → CERTIFICATE_VERIFY_FAILED на любом HTTPS
        ssl_context: ssl.SSLContext | None = None
        try:
            import certifi

            ssl_context = ssl.create_default_context(cafile=certifi.where())
        except ImportError:
            pass

        with urllib.request.urlopen(
            request, timeout=60, context=ssl_context
        ) as response:
            status_code = response.getcode()

            # Check if server supports Range
            if existing_size > 0 and status_code == 200:
                # Server doesn't support Range — start fresh
                logger.info(
                    "Server doesn't support Range for %s, starting fresh download",
                    name,
                )
                existing_size = 0
                mode = "wb"
                report(
                    "Сервер не поддерживает возобновление. Начинаем загрузку заново…",
                    0.0,
                )
            elif existing_size > 0 and status_code == 206:
                logger.info(
                    "Server supports Range, resuming %s from byte %d",
                    name,
                    existing_size,
                )

            # Determine total size
            content_length = int(response.headers.get("Content-Length", "0"))
            content_range = response.headers.get("Content-Range", "")

            if content_range and "/" in content_range:
                # Format: "bytes start-end/total"
                total = int(content_range.split("/")[1])
            elif existing_size > 0 and status_code == 206:
                total = existing_size + content_length
            else:
                total = content_length

            received = existing_size

            with temporary.open(mode) as output:
                while chunk := response.read(1024 * 1024):
                    if cancelled and cancelled():
                        logger.info(
                            "Download of %s cancelled by user",
                            name,
                        )
                        raise InterruptedError("Загрузка отменена пользователем")
                    output.write(chunk)
                    received += len(chunk)
                    if total:
                        fraction = min(received / total, 0.99)
                        report(
                            f"Скачивание {parameters}: {name} — "
                            f"{self._format_bytes(received)} / {self._format_bytes(total)}",
                            fraction,
                        )
                    else:
                        report(
                            f"Скачивание {parameters}: {name} — {self._format_bytes(received)}",
                            0.0,
                        )

        if expected_hash is not None:
            report(f"Проверка файла {name}…", 0.995)
            if self._checksum(temporary) != expected_hash:
                temporary.unlink(missing_ok=True)  # Corrupted — delete
                raise RuntimeError("контрольная сумма не совпала; файл не сохранён")

        os.replace(temporary, target)
        logger.info("Download of %s completed successfully", name)

    def ensure_download(
        self,
        model_id: str,
        report: Callable[[str, float], None],
        cancelled: Callable[[], bool] | None = None,
    ) -> None:
        """Скачивает файлы модели (ckpt, токенизаторы, VAD) с прогрессом и атомарным сохранением."""
        if model_id not in MODELS:
            raise ValueError("Допустимы только модели 220M и v2.")
        with self._lock:
            definition = MODELS[model_id]
            self.models_dir.mkdir(parents=True, exist_ok=True)

            import gigaam  # noqa: F401 — нужен для _MODEL_HASHES в _model_files

            files = self._model_files(model_id)

            def cached(name: str, expected_hash: str | None) -> bool:
                # Только существование: md5-проверка гигабайтных файлов на каждый
                # load() стоила секунд и шла под локом. Целостность гарантируют
                # атомарная замена после скачивания и проверка суммы там же.
                return (self.models_dir / name).is_file()

            if all(cached(name, expected) for name, expected in files):
                report(f"Модель {definition.parameters} уже сохранена на диске.", 1.0)
                return

            # Check disk space before download (only runs when something is missing)
            model_size_bytes = 2_500_000_000  # Conservative estimate: 2.5GB (largest is the v2 ckpt at ~1.6GB; 2x headroom for .part)
            try:
                disk_usage = shutil.disk_usage(str(self.models_dir))
                if disk_usage.free < model_size_bytes * 2:  # Require 2x model size for safety
                    free_gb = disk_usage.free / (1024 ** 3)
                    required_gb = (model_size_bytes * 2) / (1024 ** 3)
                    raise RuntimeError(
                        f"insufficient_disk_space: free={free_gb:.1f}GB, required={required_gb:.1f}GB"
                    )
            except RuntimeError:
                raise
            except Exception:
                # If disk check fails, proceed with download (don't block on check failure)
                pass

            files_count = len(files)
            for index, (name, expected_hash) in enumerate(files):
                if cancelled is not None and cancelled():
                    raise InterruptedError("Загрузка отменена пользователем")
                if cached(name, expected_hash):
                    continue
                base = index / files_count

                def report_file(stage: str, fraction: float, base: float = base) -> None:
                    report(stage, min(0.99, base + fraction / files_count))

                self._download_one(
                    self.models_dir / name,
                    name,
                    expected_hash,
                    definition.parameters,
                    report_file,
                    cancelled,
                )

    def delete(self, model_id: str) -> None:
        """Удаляет сохранённую модель и освобождает занятую ею память, если нужно."""
        with self._lock:
            if self._active_model_id == model_id:
                self.unload()
            self.model_path(model_id).unlink(missing_ok=True)
            self.model_path(model_id).with_suffix(".ckpt.part").unlink(missing_ok=True)
            if model_id == "v2":
                for name in _V2_EXTRA_FILES:
                    (self.models_dir / name).unlink(missing_ok=True)
                    (self.models_dir / (name + ".part")).unlink(missing_ok=True)

    def unload(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None
        self._model = None
        self._active_model_id = None
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
        if torch.backends.mps.is_available():
            try:
                torch.mps.empty_cache()
            except RuntimeError:
                pass
        gc.collect()

    def _arm_idle_unload(self) -> None:
        """Перезаводит таймер: выгрузить модель после idle_unload_seconds бездействия."""
        if self._idle_timer is not None:
            self._idle_timer.cancel()
        timer = threading.Timer(self.idle_unload_seconds, self._idle_unload)
        timer.daemon = True
        timer.start()
        self._idle_timer = timer

    def _idle_unload(self) -> None:
        with self._lock:
            if self._model is not None:
                logger.info(
                    "Модель %s выгружена после %d мин бездействия.",
                    self._active_model_id, self.idle_unload_seconds // 60,
                )
                self.unload()

    def load(self, model_id: str, report: Callable[[str, float], None]) -> None:
        if model_id not in MODELS:
            raise ValueError("Допустимы только модели 220M и v2.")
        with self._lock:
            if self._active_model_id == model_id and self._model is not None:
                return
            self.unload()
            definition = MODELS[model_id]
            self.ensure_download(model_id, lambda stage, fraction: report(stage, fraction * 0.22), lambda: False)
            report(f"Загрузка модели {definition.parameters} в память…", 0.24)
            try:
                import gigaam
            except ImportError as error:
                raise RuntimeError("ИИ модель не установлена. Выполните установку зависимостей backend.") from error
            self._configure_bundled_ffmpeg()
            # На CPU fp16_encoder=True даёт деградированное качество: операции не
            # падают, но точность вычислений снижается, модель выдаёт мусор.
            # Отключаем fp16 на CPU; на MPS/CUDA оставляем для скорости.
            device = self.device()
            self._model = gigaam.load_model(
                definition.gigaam_name,
                fp16_encoder=device != "cpu",
                device=device,
                download_root=str(self.models_dir),
            )
            self._active_model_id = model_id
            report(f"Модель {definition.parameters} готова.", 0.3)
            self._arm_idle_unload()

    def transcribe(
        self,
        model_id: str,
        wav_path: Path,
        chunks_dir: Path,
        report: Callable[[str, float], None],
        cancelled: Callable[[], bool],
        language: str | None = None,
        head: str | None = None,
        segments_out: list[dict] | None = None,
    ) -> str:
        """Расшифровывает WAV. Для v2: language — тег conditioning (None = авто), head — 'e2e'|'raw',
        segments_out — сюда складываются сегменты с пословными таймкодами (если передан список)."""
        result = self._transcribe_impl(
            model_id, wav_path, chunks_dir, report, cancelled,
            language=language, head=head, segments_out=segments_out,
        )
        # Модель остаётся тёплой: следующая задача/диктовка не платит 40–80с за reload.
        self._arm_idle_unload()
        # Кэш MPS/CUDA копится между задачами (веса остаются в памяти) — на 8 ГБ
        # машинах это выливалось в swap. Освобождаем неиспользуемые блоки.
        if torch.backends.mps.is_available():
            try:
                torch.mps.empty_cache()
            except RuntimeError:
                pass
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
        return result

    def _transcribe_impl(
        self,
        model_id: str,
        wav_path: Path,
        chunks_dir: Path,
        report: Callable[[str, float], None],
        cancelled: Callable[[], bool],
        language: str | None = None,
        head: str | None = None,
        segments_out: list[dict] | None = None,
    ) -> str:
        self.load(model_id, report)
        if model_id == "v2":
            return self._transcribe_v2(
                wav_path, report, cancelled,
                v2_language_tag(language), head or "e2e", segments_out,
            )
        chunks = split_wav_arrays(wav_path)
        total_chunks = len(chunks)
        if total_chunks == 0:
            return ""

        from gigaam.model import AudioDataset

        device = self.device()
        if device in {"mps", "cuda"}:
            batch_size = 8 if model_id == "220m" else 4
        else:
            batch_size = cpu_batch_size(model_id) or 4

        texts: list[str] = []
        for batch_start in range(0, total_chunks, batch_size):
            if cancelled():
                raise InterruptedError("Задача отменена пользователем.")
            batch_end = min(batch_start + batch_size, total_chunks)
            batch_chunks = chunks[batch_start:batch_end]

            fraction = 0.3 + 0.65 * (batch_start / total_chunks)
            if batch_end > batch_start + 1:
                report(f"Распознавание фрагментов {batch_start + 1}-{batch_end}/{total_chunks}…", fraction)
            else:
                report(f"Распознавание фрагмента {batch_start + 1}/{total_chunks}…", fraction)

            with self._lock:
                if self._model is None:
                    # Гонка с выгрузкой модели (выключение диктовки) между батчами.
                    self.load(model_id, report)
                with torch.inference_mode():
                    tensors = [torch.from_numpy(c) for c in batch_chunks]
                    wav_pad, wav_lens = AudioDataset.collate(tensors)
                    wav_pad = wav_pad.to(self._model._device).to(self._model._dtype)
                    wav_lens = wav_lens.to(self._model._device)
                    encoded, encoded_len = self._model.forward(wav_pad, wav_lens)
                    decoded = self._model._decode(encoded, encoded_len, wav_lens, word_timestamps=False)
                    for item in decoded:
                        raw_text = item[0] if isinstance(item, (tuple, list)) else getattr(item, "text", str(item))
                        texts.append(str(raw_text).strip())

        report("Объединение результата…", 0.97)
        return merge_chunk_texts(texts)

    def _transcribe_v2(
        self,
        wav_path: Path,
        report: Callable[[str, float], None],
        cancelled: Callable[[], bool],
        language_tag: str | None,
        head: str,
        segments_out: list[dict] | None,
    ) -> str:
        """GigaAM-Multilingual-v2 (dual-head RNNT): нативная VAD-сегментация + батч-декод.

        Повторяет логику gigaam.transcribe_longform, но с прогрессом, отменой
        между батчами и сбором пословных таймкодов (абсолютные секунды от начала файла).
        """
        import torch
        from torch.utils.data import DataLoader

        from gigaam.model import AudioDataset
        from gigaam.preprocess import SAMPLE_RATE
        from gigaam.vad_utils import segment_audio_file

        device = self.device()
        report("Поиск речи (VAD)…", 0.31)
        vad_path = self.models_dir / "vad.ckpt"
        segments, boundaries = segment_audio_file(
            str(wav_path),
            SAMPLE_RATE,
            device=torch.device(device),
            vad_model_path=str(vad_path) if vad_path.is_file() else None,
        )
        if not segments:
            report("Речь не найдена.", 0.97)
            if segments_out is not None:
                segments_out.clear()
            return ""

        batch_size = 4 if device in {"mps", "cuda"} else (cpu_batch_size("v2") or 4)
        want_words = segments_out is not None
        texts: list[str] = []
        dataset = AudioDataset(segments, tokenizer=None)
        loader = DataLoader(
            dataset,
            batch_size=batch_size,
            shuffle=False,
            collate_fn=AudioDataset.collate,
        )
        done = 0
        for wav_pad, wav_lens in loader:
            if cancelled():
                raise InterruptedError("Задача отменена пользователем.")
            with self._lock:
                if self._model is None:
                    # Гонка с выгрузкой модели (выключение диктовки) между батчами.
                    self.load("v2", report)
                    assert self._model is not None
                with torch.inference_mode():
                    encoded, encoded_len = self._model.forward(wav_pad.to(device), wav_lens.to(device), language_tag)
                    decoded = self._model._decode(encoded, encoded_len, wav_lens.to(device), word_timestamps=want_words)
            for offset, (text, words) in enumerate(decoded[head]):
                index = done + offset
                seg_start, seg_end = boundaries[index]
                clean = str(text).strip()
                texts.append(clean)
                if want_words and segments_out is not None:
                    segments_out.append({
                        "start": round(float(seg_start), 3),
                        "end": round(float(seg_end), 3),
                        "text": clean,
                        "words": [
                            {
                                "text": w.text,
                                "start": round(float(w.start) + float(seg_start), 3),
                                "end": round(float(w.end) + float(seg_start), 3),
                            }
                            for w in (words or [])
                        ],
                    })
            done += wav_pad.shape[0]
            report(f"Распознавание фрагментов {done}/{len(segments)}…", 0.3 + 0.65 * done / len(segments))

        report("Объединение результата…", 0.97)
        return "\n".join(t for t in texts if t)
