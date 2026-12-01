"""Windows-only CPU tuning: thread caps and batch presets.

On macOS/Linux every function here is a no-op — those platforms are already
fine (MPS on Apple Silicon, tuned defaults elsewhere).

The target is Intel i3/i5/i7 Windows machines, where PyTorch defaults its
thread pool to the *logical* core count. With Hyper-Threading (all of these
CPUs) and, on recent chips, hybrid P/E cores, that oversubscribes and the
OpenMP/MKL runtime thrashes. We cap to the physical core count instead, which
is the count that actually does the work.

Env calibration knobs (set before launch if the heuristic is off):
  QAZTRIBER_CPU_THREADS   — override the thread count
  QAZTRIBER_BATCH_220M    — override the 220M batch size
"""

from __future__ import annotations

import ctypes
import os
import sys

_ENV_THREADS = "QAZTRIBER_CPU_THREADS"
_ENV_BATCH_220M = "QAZTRIBER_BATCH_220M"

# LOGICAL_PROCESSOR_RELATIONSHIP
_RELATION_PROCESSOR_CORE = 0


class _CacheDescriptor(ctypes.Structure):
    _fields_ = [
        ("Level", ctypes.c_uint8),
        ("Associativity", ctypes.c_uint8),
        ("LineSize", ctypes.c_uint16),
        ("CacheSize", ctypes.c_uint32),
        ("Type", ctypes.c_int),
    ]


class _ProcessorInfoUnion(ctypes.Union):
    # The real union embeds ULONGLONG-aligned members, so it is 16 bytes on
    # x64. Mirror that alignment here so our entry stride matches Windows.
    _fields_ = [("Cache", _CacheDescriptor), ("_align", ctypes.c_uint64 * 2)]


class _SystemLogicalProcessorInformation(ctypes.Structure):
    _fields_ = [
        ("ProcessorMask", ctypes.c_size_t),
        ("Relationship", ctypes.c_int),
        ("Info", _ProcessorInfoUnion),
    ]


def _physical_cores() -> int | None:
    """Physical core count on Windows via GetLogicalProcessorInformation.

    Returns None on any failure so callers can fall back to os.cpu_count().
    """
    if sys.platform != "win32":
        return None
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        get_info = kernel32.GetLogicalProcessorInformation
        get_info.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        get_info.restype = ctypes.c_bool

        length = ctypes.c_uint32(0)
        get_info(None, ctypes.byref(length))  # sets length, returns FALSE
        if length.value == 0:
            return None
        buffer = ctypes.create_string_buffer(length.value)
        if not get_info(ctypes.byref(buffer), ctypes.byref(length)):
            return None

        entry_size = ctypes.sizeof(_SystemLogicalProcessorInformation)
        if entry_size == 0:
            return None
        count = length.value // entry_size
        entries = ctypes.cast(
            buffer, ctypes.POINTER(_SystemLogicalProcessorInformation)
        )
        cores = sum(
            1 for i in range(count)
            if entries[i].Relationship == _RELATION_PROCESSOR_CORE
        )
        return cores or None
    except Exception:
        return None


def _env_int(name: str) -> int | None:
    raw = os.environ.get(name)
    if raw and raw.strip().isdigit() and int(raw) > 0:
        return int(raw)
    return None


def recommended_threads() -> int:
    override = _env_int(_ENV_THREADS)
    if override is not None:
        return override
    logical = os.cpu_count() or 4
    physical = _physical_cores()
    if physical is None:
        return logical
    return max(1, min(physical, logical))


def batch_size(model_id: str) -> int | None:
    """Windows CPU batch preset; None means "keep the caller's default"."""
    if sys.platform != "win32":
        return None
    if model_id == "220m":
        override = _env_int(_ENV_BATCH_220M)
        if override is not None:
            return override
        threads = recommended_threads()
        if threads >= 8:
            return 8
        if threads >= 4:
            return 6
        return 4
    if model_id == "600m":
        # 600M activations are memory-heavy: keep 4 on quad-core+, drop to 2
        # on ancient dual-core machines to avoid swapping.
        return 4 if recommended_threads() >= 4 else 2
    return None


def configure_windows_cpu() -> None:
    """Cap OpenMP/MKL threads. Must run BEFORE torch is imported."""
    if sys.platform != "win32":
        return
    threads = str(recommended_threads())
    os.environ.setdefault("OMP_NUM_THREADS", threads)
    os.environ.setdefault("MKL_NUM_THREADS", threads)


def apply_torch_threads() -> None:
    """Apply thread caps through torch's API (covers dev/test paths)."""
    if sys.platform != "win32":
        return
    try:
        import torch

        torch.set_num_threads(recommended_threads())
        # Inference-only workload: inter-op parallelism only adds sync overhead.
        torch.set_num_interop_threads(1)
    except (ImportError, RuntimeError, ValueError):
        pass
