"""CLI-режим QazTriber: одноразовая транскрипция из терминала.

`qaztriber-backend transcribe file.mp3` — тот же бинарь, что и sidecar, но без
HTTP-сервера: грузит модель, расшифровывает, печатает текст в stdout и
выгружает модель из памяти (load → transcribe → unload, как jobs-воркер).

Контракт для агентов:
- stdout — только текст (или JSON с --json);
- stderr — прогресс и предупреждения;
- exit codes: 0 — ок, 1 — ошибка, 2 — модель не скачана (перезапустить с --download).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

from .config import settings
from .services.audio import run_ffmpeg, wav_duration_seconds
from .services.cpu_tuning import configure_windows_cpu

# До импорта gigaam/torch: OpenMP читает env один раз при загрузке либы.
configure_windows_cpu()

from .services.gigaam import GigaAMService, MODELS  # noqa: E402

MIN_DURATION_SECONDS = 0.25


def _report(stage: str, progress: float) -> None:
    print(f"[{stage} {int(progress * 100)}%]", file=sys.stderr, flush=True)


def _warn(message: str) -> None:
    print(f"warning: {message}", file=sys.stderr, flush=True)


def _collect_inputs(paths: list[str]) -> tuple[list[tuple[Path, str]], list[Path]]:
    """Разбирает аргументы в [(Path, метка)]; `-` читается из stdin. Возвращает (входы, временные файлы)."""
    inputs: list[tuple[Path, str]] = []
    tmp_files: list[Path] = []
    for raw in paths:
        if raw == "-":
            data = sys.stdin.buffer.read()
            if not data:
                raise ValueError("Пустой ввод (stdin).")
            fd, name = tempfile.mkstemp(prefix="qaztriber-stdin-", suffix=".audio")
            tmp = Path(name)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            inputs.append((tmp, "-"))
            tmp_files.append(tmp)
            continue
        path = Path(raw).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"Файл не найден: {path}")
        inputs.append((path, str(path)))
    return inputs, tmp_files


def _transcribe_files(args: argparse.Namespace) -> int:
    inputs, tmp_files = _collect_inputs(args.files)
    try:
        gigaam = GigaAMService(settings.models_dir)
        if not gigaam.is_cached(args.model):
            if not args.download:
                print(
                    f"Модель {args.model} не скачана. Запустите ещё раз с --download "
                    f"или скачайте её в приложении QazTriber (раздел «Модели»).",
                    file=sys.stderr,
                    flush=True,
                )
                return 2
            gigaam.ensure_download(args.model, _report)

        # Пунктуация: у v2 встроена (e2e-голова); --no-punct отдаёт сырую голову raw.
        # У 220m внешнего punct-restore больше нет — быстрый сырой текст.
        head: str | None = None
        if args.model == "v2":
            head = "raw" if args.no_punct else "e2e"

        results: list[dict[str, object]] = []
        try:
            gigaam.load(args.model, _report)
            with tempfile.TemporaryDirectory(prefix="qaztriber-cli-") as tmp:
                work = Path(tmp)
                for source, label in inputs:
                    normalized = work / "input.wav"
                    run_ffmpeg(source, normalized, None, None)
                    duration = wav_duration_seconds(normalized)
                    text = ""
                    if duration >= MIN_DURATION_SECONDS:
                        text = gigaam.transcribe(
                            args.model, normalized, work / "chunks", _report, lambda: False,
                            language=args.language, head=head,
                        )
                    results.append(
                        {
                            "file": label,
                            "text": text,
                            "duration_seconds": round(duration, 2),
                        }
                    )
        finally:
            # Процесс CLI завершается — память освободит ОС; idle-таймер — daemon и не мешает.
            pass

        if args.json:
            payload: object = results[0] if len(results) == 1 else results
            print(json.dumps(payload, ensure_ascii=False))
        elif len(results) == 1:
            print(results[0]["text"])
        else:
            for result in results:
                print(f"==> {result['file']} <==")
                print(result["text"])
                print()
        return 0
    except (ValueError, FileNotFoundError) as error:
        print(str(error), file=sys.stderr, flush=True)
        return 1
    except KeyboardInterrupt:
        return 1
    except Exception as error:
        print(f"Ошибка транскрипции: {error}", file=sys.stderr, flush=True)
        return 1
    finally:
        for tmp in tmp_files:
            tmp.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="qaztriber-backend", description="QazTriber: локальная офлайн-транскрипция."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("transcribe", help="Расшифровать аудиофайл (wav/mp3/m4a/flac/ogg/webm или `-` для stdin).")
    p.add_argument("files", nargs="+", help="Аудиофайл(ы); `-` читает WAV из stdin.")
    p.add_argument("--model", choices=sorted(MODELS), default="220m", help="220M — быстрая (сырой текст), v2 — точная со встроенной пунктуацией и 21 языком.")
    p.add_argument("--language", default=None, help="Язык распознавания (для v2): auto, ru, kk, ky, uz... или kazakh/russian/mixed.")
    p.add_argument("--no-punct", action="store_true", help="Не восстанавливать пунктуацию (для v2 — сырая голова raw).")
    p.add_argument("--json", action="store_true", help="JSON в stdout вместо простого текста.")
    p.add_argument("--download", action="store_true", help="Скачать модель, если её нет на диске.")
    args = parser.parse_args(argv)
    return _transcribe_files(args)


if __name__ == "__main__":
    sys.exit(main())
