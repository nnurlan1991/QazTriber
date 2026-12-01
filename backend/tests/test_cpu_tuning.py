from __future__ import annotations

import os
import sys

import pytest

from backend.app.services import cpu_tuning


def test_noop_on_non_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv("OMP_NUM_THREADS", "keep-me")
    cpu_tuning.configure_windows_cpu()
    assert os.environ["OMP_NUM_THREADS"] == "keep-me"
    assert cpu_tuning.batch_size("220m") is None
    cpu_tuning.apply_torch_threads()  # must not raise


def test_thread_env_cap_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(cpu_tuning, "_physical_cores", lambda: 4)
    monkeypatch.delenv("OMP_NUM_THREADS", raising=False)
    monkeypatch.delenv("MKL_NUM_THREADS", raising=False)
    cpu_tuning.configure_windows_cpu()
    assert os.environ["OMP_NUM_THREADS"] == "4"
    assert os.environ["MKL_NUM_THREADS"] == "4"


def test_env_override_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(cpu_tuning, "_physical_cores", lambda: 16)
    monkeypatch.setenv("QAZTRIBER_CPU_THREADS", "3")
    assert cpu_tuning.recommended_threads() == 3


def test_batch_presets_scale_with_cores(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("QAZTRIBER_BATCH_220M", raising=False)
    monkeypatch.setattr(cpu_tuning, "_physical_cores", lambda: 4)
    assert cpu_tuning.batch_size("220m") == 6
    monkeypatch.setattr(cpu_tuning, "_physical_cores", lambda: 8)
    assert cpu_tuning.batch_size("220m") == 8
    monkeypatch.setattr(cpu_tuning, "_physical_cores", lambda: 2)
    assert cpu_tuning.batch_size("220m") == 4
    assert cpu_tuning.batch_size("600m") == 2
    monkeypatch.setenv("QAZTRIBER_BATCH_220M", "5")
    assert cpu_tuning.batch_size("220m") == 5
