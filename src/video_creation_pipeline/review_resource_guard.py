from __future__ import annotations

import copy
import json
import math
import os
import shutil
import subprocess
import tempfile
import threading
import time
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

import psutil

from .errors import ContractError

REVIEW_RESOURCE_POLICY_ID = "video-review-resource-guard-v1"
RESOURCE_PRESSURE_PAUSE_REQUIRED = "resource_pressure_pause_required"

_PROCESS_LOCKS: dict[str, threading.Lock] = {}
_PROCESS_LOCKS_GUARD = threading.Lock()
_VALID_PRIORITIES = {"below_normal", "normal"}
_BUILTIN_MODE_PROFILES: dict[str, dict[str, Any]] = {
    "light_office": {
        "process_priority": "below_normal",
        "max_cpu_percent": 70.0,
        "min_available_memory_bytes": 6 * 1024**3,
        "min_available_memory_percent": 15.0,
        "max_disk_busy_percent": 80.0,
        "max_gpu_vram_percent": 80.0,
        "min_free_gpu_vram_mb": 2048,
        "max_gpu_temp_c": 82.0,
        "ffmpeg_threads": 4,
        "remotion_concurrency": 2,
    },
    "full_throttle": {
        "process_priority": "below_normal",
        "max_cpu_percent": 85.0,
        "min_available_memory_bytes": 4 * 1024**3,
        "min_available_memory_percent": 12.0,
        "max_disk_busy_percent": 88.0,
        "max_gpu_vram_percent": 85.0,
        "min_free_gpu_vram_mb": 1536,
        "max_gpu_temp_c": 86.0,
        "ffmpeg_threads": 12,
        "remotion_concurrency": 4,
    },
}
_BUILTIN_ALIASES: dict[str, tuple[str, ...]] = {
    "light_office": ("light_office", "light-office", "office", "light", "轻办公", "轻办公共存"),
    "full_throttle": ("full_throttle", "full-throttle", "full", "max", "turbo", "全力", "全力推进"),
}


@dataclass(frozen=True)
class ReviewResourcePolicy:
    policy_id: str = REVIEW_RESOURCE_POLICY_ID
    max_cpu_percent: float = 70.0
    min_available_memory_bytes: int = 8 * 1024**3
    min_available_memory_percent: float = 20.0
    max_disk_busy_percent: float = 80.0
    sample_interval_s: float = 0.1
    ffmpeg_threads: int = 2
    mode: str = "light_office"
    process_priority: str = "below_normal"
    remotion_concurrency: int = 2
    max_gpu_vram_percent: float | None = None
    min_free_gpu_vram_mb: int | None = None
    max_gpu_temp_c: float | None = None

    def __post_init__(self) -> None:
        if not self.policy_id.strip():
            raise ContractError("resource guard policy_id is required")
        if not 0 <= float(self.max_cpu_percent) <= 100:
            raise ContractError("resource guard max_cpu_percent is invalid")
        if int(self.min_available_memory_bytes) < 0:
            raise ContractError("resource guard memory threshold is invalid")
        if not 0 <= float(self.min_available_memory_percent) <= 100:
            raise ContractError("resource guard memory percent threshold is invalid")
        if not 0 <= float(self.max_disk_busy_percent) <= 100:
            raise ContractError("resource guard disk threshold is invalid")
        if not 0 < float(self.sample_interval_s) <= 1:
            raise ContractError("resource guard sample interval is invalid")
        if not 1 <= int(self.ffmpeg_threads) <= 64:
            raise ContractError("resource guard FFmpeg thread limit is invalid")
        if not str(self.mode or "").strip():
            raise ContractError("resource guard mode is required")
        normalized_priority = str(self.process_priority or "").strip().lower()
        if normalized_priority not in _VALID_PRIORITIES:
            raise ContractError("resource guard process_priority is invalid")
        if not 1 <= int(self.remotion_concurrency) <= 32:
            raise ContractError("resource guard Remotion concurrency is invalid")
        if self.max_gpu_vram_percent is not None and not 0 <= float(self.max_gpu_vram_percent) <= 100:
            raise ContractError("resource guard max_gpu_vram_percent is invalid")
        if self.min_free_gpu_vram_mb is not None and int(self.min_free_gpu_vram_mb) < 0:
            raise ContractError("resource guard min_free_gpu_vram_mb is invalid")
        if self.max_gpu_temp_c is not None and not 0 < float(self.max_gpu_temp_c) <= 120:
            raise ContractError("resource guard max_gpu_temp_c is invalid")

    @classmethod
    def from_environment(cls) -> ReviewResourcePolicy:
        mode, profile = _resolve_heavy_mode_profile()
        default_priority = str(profile.get("process_priority", cls.process_priority)).strip().lower()
        raw_priority = os.environ.get("MVP_VIDEO_REVIEW_PROCESS_PRIORITY")
        priority = str(raw_priority).strip().lower() if raw_priority is not None else default_priority

        return cls(
            max_cpu_percent=_environment_float(
                "MVP_VIDEO_REVIEW_MAX_CPU_PERCENT", float(profile["max_cpu_percent"])
            ),
            min_available_memory_bytes=_environment_int(
                "MVP_VIDEO_REVIEW_MIN_AVAILABLE_MEMORY_BYTES",
                int(profile["min_available_memory_bytes"]),
            ),
            min_available_memory_percent=_environment_float(
                "MVP_VIDEO_REVIEW_MIN_AVAILABLE_MEMORY_PERCENT",
                float(profile["min_available_memory_percent"]),
            ),
            max_disk_busy_percent=_environment_float(
                "MVP_VIDEO_REVIEW_MAX_DISK_BUSY_PERCENT",
                float(profile["max_disk_busy_percent"]),
            ),
            sample_interval_s=_environment_float(
                "MVP_VIDEO_REVIEW_SAMPLE_INTERVAL_S", cls.sample_interval_s
            ),
            ffmpeg_threads=_environment_int(
                "MVP_VIDEO_REVIEW_FFMPEG_THREADS", int(profile["ffmpeg_threads"])
            ),
            mode=mode,
            process_priority=priority,
            remotion_concurrency=_environment_int(
                "MVP_VIDEO_REVIEW_REMOTION_CONCURRENCY",
                int(profile.get("remotion_concurrency", cls.remotion_concurrency)),
            ),
            max_gpu_vram_percent=_environment_optional_float(
                "MVP_VIDEO_REVIEW_MAX_GPU_VRAM_PERCENT",
                profile.get("max_gpu_vram_percent"),
            ),
            min_free_gpu_vram_mb=_environment_optional_int(
                "MVP_VIDEO_REVIEW_MIN_FREE_GPU_VRAM_MB",
                profile.get("min_free_gpu_vram_mb"),
            ),
            max_gpu_temp_c=_environment_optional_float(
                "MVP_VIDEO_REVIEW_MAX_GPU_TEMP_C",
                profile.get("max_gpu_temp_c"),
            ),
        )

    def limits(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "max_cpu_percent": float(self.max_cpu_percent),
            "min_available_memory_bytes": int(self.min_available_memory_bytes),
            "min_available_memory_percent": float(
                self.min_available_memory_percent
            ),
            "max_disk_busy_percent": float(self.max_disk_busy_percent),
        }
        if self.max_gpu_vram_percent is not None:
            payload["max_gpu_vram_percent"] = float(self.max_gpu_vram_percent)
        if self.min_free_gpu_vram_mb is not None:
            payload["min_free_gpu_vram_mb"] = int(self.min_free_gpu_vram_mb)
        if self.max_gpu_temp_c is not None:
            payload["max_gpu_temp_c"] = float(self.max_gpu_temp_c)
        return payload


class ResourcePressurePauseRequired(ContractError):
    code = RESOURCE_PRESSURE_PAUSE_REQUIRED

    def __init__(self, reason: str, resource_guard: Mapping[str, Any]) -> None:
        super().__init__(self.code)
        self.reason = str(reason)
        self.resource_guard = copy.deepcopy(dict(resource_guard))

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": "blocked",
            "code": self.code,
            "reason": self.reason,
            "automatic_retry": False,
            "resource_guard": copy.deepcopy(self.resource_guard),
        }


class ReviewResourceGuard(AbstractContextManager["ReviewResourceGuard"]):
    """Non-waiting, cross-process single-slot gate for heavy local review work."""

    def __init__(
        self,
        *,
        policy: ReviewResourcePolicy | None = None,
        lock_path: str | Path | None = None,
        snapshot_provider: Callable[[], Mapping[str, Any]] | None = None,
    ) -> None:
        self.policy = policy or ReviewResourcePolicy.from_environment()
        self.lock_path = _resolve_lock_path(lock_path)
        self.snapshot_provider = snapshot_provider
        self._process_lock: threading.Lock | None = None
        self._handle: Any = None
        self._os_lock_acquired = False
        self.metadata: dict[str, Any] = {
            "policy_id": self.policy.policy_id,
            "mode": self.policy.mode,
            "decision": "pending",
            "automatic_retry": False,
            "snapshot": None,
            "limits": self.policy.limits(),
            "ffmpeg": {
                "thread_limit": int(self.policy.ffmpeg_threads),
                "priority": _priority_metadata(self.policy.process_priority),
            },
            "remotion": {
                "concurrency": int(self.policy.remotion_concurrency),
                "priority": _priority_metadata(self.policy.process_priority),
            },
            "lock": {
                "scope": "cross_process_single_slot",
                "slots": 1,
                "path": str(self.lock_path),
                "mechanism": "msvcrt.locking" if os.name == "nt" else "fcntl.flock",
                "non_blocking": True,
                "acquired": False,
                "released": False,
                "lock_file_retained": True,
            },
            "cache": {
                "resource_snapshot": "uncached",
                "snapshot_reused": False,
                "ttl_s": 0,
            },
        }

    def __enter__(self) -> ReviewResourceGuard:
        self._acquire_lock()
        try:
            self.metadata["snapshot"] = self._take_snapshot()
            reason = _pressure_reason(self.metadata["snapshot"], self.policy)
            if reason is not None:
                self.metadata["decision"] = "pause_required"
                self.release()
                raise ResourcePressurePauseRequired(reason, self.metadata)
            self.metadata["decision"] = "admitted"
            return self
        except ResourcePressurePauseRequired:
            raise
        except Exception as exc:
            self.metadata["decision"] = "pause_required"
            self.release()
            raise ResourcePressurePauseRequired(
                "resource_snapshot_unavailable", self.metadata
            ) from exc

    def __exit__(self, *_exc: object) -> None:
        self.release()

    def release(self) -> None:
        if self._handle is not None:
            if self._os_lock_acquired:
                _unlock_file(self._handle)
                self._os_lock_acquired = False
            self._handle.close()
            self._handle = None
        if self._process_lock is not None:
            self._process_lock.release()
            self._process_lock = None
        if self.metadata["lock"]["acquired"]:
            self.metadata["lock"]["released"] = True

    def receipt_metadata(self) -> dict[str, Any]:
        return copy.deepcopy(self.metadata)

    def _acquire_lock(self) -> None:
        key = os.path.normcase(str(self.lock_path))
        with _PROCESS_LOCKS_GUARD:
            process_lock = _PROCESS_LOCKS.setdefault(key, threading.Lock())
        if not process_lock.acquire(blocking=False):
            self.metadata["decision"] = "pause_required"
            raise ResourcePressurePauseRequired("single_slot_busy", self.metadata)
        self._process_lock = process_lock
        try:
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
            handle = self.lock_path.open("a+b")
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            _lock_file(handle)
            self._handle = handle
            self._os_lock_acquired = True
            self.metadata["lock"]["acquired"] = True
        except (OSError, BlockingIOError) as exc:
            if "handle" in locals():
                handle.close()
            process_lock.release()
            self._process_lock = None
            self.metadata["decision"] = "pause_required"
            raise ResourcePressurePauseRequired("single_slot_busy", self.metadata) from exc

    def _take_snapshot(self) -> dict[str, Any]:
        raw = (
            self.snapshot_provider()
            if self.snapshot_provider is not None
            else capture_resource_snapshot(self.policy.sample_interval_s)
        )
        return normalize_resource_snapshot(raw)


def capture_resource_snapshot(sample_interval_s: float = 0.1) -> dict[str, Any]:
    disk_start, disk_source = _disk_busy_counter_ms()
    started = time.perf_counter()
    cpu_percent = float(psutil.cpu_percent(interval=float(sample_interval_s)))
    elapsed_ms = max((time.perf_counter() - started) * 1000.0, 0.001)
    disk_end, end_source = _disk_busy_counter_ms()
    memory = psutil.virtual_memory()
    disk_busy: float | None = None
    errors: list[str] = []
    if disk_start is None or disk_end is None or disk_source != end_source:
        errors.append("disk_busy_unavailable")
    else:
        disk_busy = min(100.0, max(0.0, (disk_end - disk_start) / elapsed_ms * 100.0))
    gpu = _capture_gpu_vram_snapshot()
    return {
        "captured_at_utc": datetime.now(timezone.utc).isoformat(),
        "cpu_percent": cpu_percent,
        "available_memory_bytes": int(memory.available),
        "available_memory_percent": round(
            (float(memory.available) / float(memory.total)) * 100.0, 3
        ),
        "disk_busy_percent": disk_busy,
        "disk_busy_counter": disk_source or end_source or "unavailable",
        "sample_window_ms": round(elapsed_ms, 3),
        "measurement_errors": errors,
        **gpu,
    }


def normalize_resource_snapshot(raw: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise TypeError("resource snapshot must be a mapping")
    gpu_used_pct = _optional_float(raw.get("gpu_vram_used_percent"))
    gpu_free_mb = _optional_int(raw.get("gpu_vram_free_mb"))
    gpu_used_mb = _optional_int(raw.get("gpu_vram_used_mb"))
    gpu_total_mb = _optional_int(raw.get("gpu_vram_total_mb"))
    gpu_temp_c = _optional_float(raw.get("gpu_temperature_c"))
    gpu_status = raw.get("gpu_telemetry_status")
    if gpu_status is None:
        gpu_status = (
            "available"
            if (gpu_used_pct is not None or gpu_free_mb is not None or gpu_temp_c is not None)
            else "unavailable"
        )
    normalized: dict[str, Any] = {
        "captured_at_utc": str(
            raw.get("captured_at_utc") or datetime.now(timezone.utc).isoformat()
        ),
        "cpu_percent": _optional_float(raw.get("cpu_percent")),
        "available_memory_bytes": _optional_int(raw.get("available_memory_bytes")),
        "available_memory_percent": _optional_float(
            raw.get("available_memory_percent")
        ),
        "disk_busy_percent": _optional_float(raw.get("disk_busy_percent")),
        "disk_busy_counter": str(raw.get("disk_busy_counter") or "provided"),
        "sample_window_ms": _optional_float(raw.get("sample_window_ms")) or 0.0,
        "measurement_errors": [
            str(value) for value in (raw.get("measurement_errors") or [])
        ],
        "gpu_telemetry_status": str(gpu_status),
    }
    if gpu_used_pct is not None:
        normalized["gpu_vram_used_percent"] = gpu_used_pct
    if gpu_free_mb is not None:
        normalized["gpu_vram_free_mb"] = gpu_free_mb
    if gpu_used_mb is not None:
        normalized["gpu_vram_used_mb"] = gpu_used_mb
    if gpu_total_mb is not None:
        normalized["gpu_vram_total_mb"] = gpu_total_mb
    if gpu_temp_c is not None:
        normalized["gpu_temperature_c"] = gpu_temp_c
    return normalized


def apply_ffmpeg_thread_limit(command: list[str], threads: int) -> list[str]:
    normalized = [str(value) for value in command]
    if not normalized or normalized[0] != "ffmpeg":
        raise ContractError("FFmpeg outlet command must start with ffmpeg")
    if type(threads) is not int or not 1 <= threads <= 64:
        raise ContractError("FFmpeg thread limit must be an integer from 1 to 64")
    limit = threads
    effective = list(normalized)
    for option in ("-threads", "-filter_threads", "-filter_complex_threads"):
        found = False
        for index, value in enumerate(effective[:-1]):
            if value.split(":", 1)[0] == option:
                found = True
                try:
                    requested = int(effective[index + 1])
                    effective[index + 1] = str(min(requested, limit) if requested > 0 else limit)
                except ValueError:
                    effective[index + 1] = str(limit)
        if not found:
            effective[1:1] = [option, str(limit)]
    return effective


def process_priority_kwargs(priority: str = "below_normal") -> dict[str, int]:
    normalized = str(priority or "below_normal").strip().lower()
    if normalized not in _VALID_PRIORITIES:
        raise ContractError("resource guard process_priority is invalid")
    if os.name != "nt":
        return {}
    if normalized == "normal":
        flag = int(getattr(subprocess, "NORMAL_PRIORITY_CLASS", 0x00000020))
    else:
        flag = int(getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0x00004000))
    return {"creationflags": flag}


def below_normal_priority_kwargs() -> dict[str, int]:
    return process_priority_kwargs("below_normal")


def _priority_metadata(priority: str = "below_normal") -> dict[str, Any]:
    normalized = str(priority or "below_normal").strip().lower()
    kwargs = process_priority_kwargs(normalized)
    return {
        "requested": normalized,
        "applied": bool(kwargs),
        "creationflags": int(kwargs.get("creationflags", 0)),
        "platform": os.name,
    }


def _pressure_reason(
    snapshot: Mapping[str, Any], policy: ReviewResourcePolicy
) -> str | None:
    if snapshot.get("measurement_errors"):
        return "resource_snapshot_unavailable"
    cpu = snapshot.get("cpu_percent")
    memory = snapshot.get("available_memory_bytes")
    memory_percent = snapshot.get("available_memory_percent")
    disk = snapshot.get("disk_busy_percent")
    if cpu is None or memory is None or memory_percent is None or disk is None:
        return "resource_snapshot_unavailable"
    if any(not 0 <= float(value) <= 100 for value in (cpu, memory_percent, disk)) or int(memory) < 0:
        return "resource_snapshot_unavailable"
    if float(cpu) >= float(policy.max_cpu_percent):
        return "cpu_pressure"
    if int(memory) < int(policy.min_available_memory_bytes) or float(
        memory_percent
    ) < float(policy.min_available_memory_percent):
        return "memory_pressure"
    if float(disk) >= float(policy.max_disk_busy_percent):
        return "disk_pressure"
    if snapshot.get("gpu_telemetry_status") == "available" and (
        policy.max_gpu_vram_percent is not None
        or policy.min_free_gpu_vram_mb is not None
        or policy.max_gpu_temp_c is not None
    ):
        gpu_used_pct = snapshot.get("gpu_vram_used_percent")
        gpu_free_mb = snapshot.get("gpu_vram_free_mb")
        gpu_temp_c = snapshot.get("gpu_temperature_c")
        if gpu_used_pct is not None and policy.max_gpu_vram_percent is not None:
            if not 0 <= float(gpu_used_pct) <= 100:
                return "resource_snapshot_unavailable"
            if float(gpu_used_pct) >= float(policy.max_gpu_vram_percent):
                return "gpu_vram_pressure"
        if gpu_free_mb is not None and policy.min_free_gpu_vram_mb is not None:
            if int(gpu_free_mb) < 0:
                return "resource_snapshot_unavailable"
            if int(gpu_free_mb) < int(policy.min_free_gpu_vram_mb):
                return "gpu_vram_pressure"
        if gpu_temp_c is not None and policy.max_gpu_temp_c is not None:
            if not 0 <= float(gpu_temp_c) <= 120:
                return "resource_snapshot_unavailable"
            if float(gpu_temp_c) >= float(policy.max_gpu_temp_c):
                return "gpu_temp_pressure"
    return None


def _resolve_lock_path(value: str | Path | None) -> Path:
    configured = (
        value
        or os.environ.get("SELF_MEDIA_HEAVY_LOCK_PATH")
        or os.environ.get("MVP_VIDEO_REVIEW_RESOURCE_LOCK_PATH")
    )
    if configured:
        return Path(configured).expanduser().resolve()
    config_path, _ = _find_heavy_media_paths()
    rel = Path("video-creation-pipeline") / "single-ffmpeg-outlet.lock"
    if config_path is not None and config_path.is_file():
        try:
            cfg = json.loads(config_path.read_text(encoding="utf-8-sig"))
            shared_rel = str((cfg or {}).get("shared_lock_relative") or "").strip()
            if shared_rel:
                rel = Path(shared_rel)
        except (OSError, ValueError):
            pass
    return (Path(tempfile.gettempdir()) / rel).resolve()


def _disk_busy_counter_ms() -> tuple[float | None, str | None]:
    counters = psutil.disk_io_counters()
    if counters is None:
        return None, None
    busy_time = getattr(counters, "busy_time", None)
    if busy_time is not None:
        return float(busy_time), "busy_time"
    read_time = getattr(counters, "read_time", None)
    write_time = getattr(counters, "write_time", None)
    if read_time is None or write_time is None:
        return None, None
    return float(read_time) + float(write_time), "read_time_plus_write_time"


def _lock_file(handle: Any) -> None:
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        return
    import fcntl

    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_file(handle: Any) -> None:
    handle.seek(0)
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        return
    import fcntl

    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _environment_float(name: str, default: float) -> float:
    value = os.environ.get(name)
    if value is None:
        return float(default)
    try:
        return float(value)
    except ValueError as exc:
        raise ContractError(f"invalid {name}") from exc


def _environment_int(name: str, default: int) -> int:
    value = os.environ.get(name)
    if value is None:
        return int(default)
    try:
        return int(value)
    except ValueError as exc:
        raise ContractError(f"invalid {name}") from exc


def _optional_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _optional_int(value: Any) -> int | None:
    return None if value is None or isinstance(value, bool) else int(value)


def _environment_optional_float(name: str, default: Any) -> float | None:
    value = os.environ.get(name)
    if value is None:
        return None if default is None else float(default)
    if not str(value).strip():
        return None
    try:
        return float(value)
    except ValueError as exc:
        raise ContractError(f"invalid {name}") from exc


def _environment_optional_int(name: str, default: Any) -> int | None:
    value = os.environ.get(name)
    if value is None:
        return None if default is None else int(default)
    if not str(value).strip():
        return None
    try:
        return int(value)
    except ValueError as exc:
        raise ContractError(f"invalid {name}") from exc


def _find_heavy_media_paths() -> tuple[Path | None, Path | None]:
    env_cfg = os.environ.get("SELF_MEDIA_HEAVY_GATE_CONFIG", "").strip()
    env_state = os.environ.get("SELF_MEDIA_HEAVY_STATE_PATH", "").strip()
    cfg_path = Path(env_cfg).expanduser().resolve() if env_cfg else None
    state_path = Path(env_state).expanduser().resolve() if env_state else None
    search_roots: list[Path] = []
    for env_root_name in ("SELF_MEDIA_WORKSPACE_ROOT", "MVP_VIDEO_WORKSPACE"):
        raw_root = os.environ.get(env_root_name, "").strip()
        if raw_root:
            search_roots.append(Path(raw_root).expanduser().resolve())
    search_roots.extend(Path(__file__).resolve().parents[:3])
    for parent in search_roots:
        if cfg_path is None:
            candidate_cfg = parent / "config" / "heavy-media-gate.v1.json"
            if candidate_cfg.is_file():
                cfg_path = candidate_cfg
        if state_path is None:
            for candidate_state in (
                parent / "state" / "heavy-media-mode.json",
                parent / "heavy-media-mode.json",
            ):
                if candidate_state.is_file():
                    state_path = candidate_state
                    break
        if cfg_path is not None and state_path is not None:
            break
    return cfg_path, state_path


def _normalize_heavy_mode(raw: str, cfg: Mapping[str, Any] | None) -> str:
    token = str(raw or "").strip().casefold()
    modes = (cfg or {}).get("modes") if isinstance(cfg, Mapping) else None
    if not isinstance(modes, Mapping):
        modes = _BUILTIN_MODE_PROFILES
    for canonical in modes:
        if token == str(canonical).casefold():
            return str(canonical)
    aliases = (cfg or {}).get("aliases") if isinstance(cfg, Mapping) else None
    if not isinstance(aliases, Mapping):
        aliases = _BUILTIN_ALIASES
    for canonical, alias_list in aliases.items():
        if canonical in modes and any(
            token == str(alias).strip().casefold() for alias in (alias_list or ())
        ):
            return str(canonical)
    raise ContractError(f"invalid heavy-media mode: {raw}")


_BUILTIN_EXEMPT_COMMANDS: dict[str, tuple[str, ...]] = {
    "vkp": (
        "quick-health",
        "asr-env-status",
        "media-capability-status",
        "media-route-status",
        "local-vlm-adapter-plan",
        "openclaw-video-plan",
        "video-closure-doctor",
        "video-closure-status",
        "prepare-grounded-summary-handoff",
        "submit-grounded-summary",
        "verify-single-video",
        "help",
        "-h",
        "--help",
    ),
    "ffmpeg": (
        "probe",
        "ffprobe",
        "version",
        "-version",
        "-filters",
        "-encoders",
        "-formats",
        "-help",
        "--help",
    ),
    "remotion": ("doctor", "compositions", "-h", "--help"),
    "audio_timeline": ("prepare", "doctor", "-h", "--help"),
}


def is_operation_exempt_from_heavy_gate(tool: str, operation: str) -> bool:
    """Fail-closed allowlist check: only listed lightweight read/probe operations bypass the gate."""
    tool_key = str(tool or "").strip()
    op_norm = str(operation or "").strip().casefold()
    if not tool_key or not op_norm:
        return False

    cfg_path, _ = _find_heavy_media_paths()
    if cfg_path is not None and cfg_path.is_file():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            allowlist = (cfg or {}).get("allowlist") or {}
            managed = allowlist.get("managed_heavy_tools") or {}
            if tool_key not in managed:
                return False
            exempt_raw = (managed.get(tool_key) or {}).get("lightweight_exempt_commands") or []
            exempt_set = {str(item).strip().casefold() for item in exempt_raw if str(item).strip()}
            return op_norm in exempt_set
        except (OSError, ValueError):
            pass

    if tool_key not in _BUILTIN_EXEMPT_COMMANDS:
        return False
    return op_norm in _BUILTIN_EXEMPT_COMMANDS[tool_key]


def _resolve_heavy_mode_profile() -> tuple[str, dict[str, Any]]:
    cfg_path, state_path = _find_heavy_media_paths()
    cfg: dict[str, Any] | None = None
    if cfg_path is not None and cfg_path.is_file():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict) and isinstance(loaded.get("modes"), dict):
                cfg = loaded
        except (OSError, ValueError):
            cfg = None

    modes = (cfg or {}).get("modes") or _BUILTIN_MODE_PROFILES
    env_mode = os.environ.get("SELF_MEDIA_HEAVY_MODE", "").strip()
    raw_mode = ""
    if env_mode:
        raw_mode = env_mode
    elif state_path is not None and state_path.is_file():
        try:
            state_obj = json.loads(state_path.read_text(encoding="utf-8-sig"))
            raw_mode = str((state_obj or {}).get("mode") or "").strip()
        except (OSError, ValueError):
            raw_mode = ""
    if not raw_mode:
        raw_mode = str((cfg or {}).get("default_mode") or "light_office")

    mode = _normalize_heavy_mode(raw_mode, cfg)
    profile = dict(_BUILTIN_MODE_PROFILES.get(mode, _BUILTIN_MODE_PROFILES["light_office"]))
    if isinstance(modes, Mapping) and isinstance(modes.get(mode), Mapping):
        profile.update(dict(modes[mode]))
    return mode, profile


def _capture_gpu_vram_snapshot(timeout_s: float = 1.5) -> dict[str, Any]:
    exe = shutil.which("nvidia-smi")
    if not exe:
        return {"gpu_telemetry_status": "unavailable"}
    try:
        proc = subprocess.run(
            [
                exe,
                "--query-gpu=name,memory.used,memory.total,memory.free,temperature.gpu",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=float(timeout_s),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {"gpu_telemetry_status": "unavailable"}
    if proc.returncode != 0:
        return {"gpu_telemetry_status": "unavailable"}

    worst: dict[str, Any] | None = None
    for raw_line in (proc.stdout or "").splitlines():
        parts = [part.strip() for part in raw_line.strip().split(",")]
        if len(parts) < 4:
            continue
        try:
            used_mb = float(parts[1])
            total_mb = float(parts[2])
            free_mb = float(parts[3])
        except ValueError:
            continue
        if not (math.isfinite(used_mb) and math.isfinite(total_mb) and math.isfinite(free_mb)) or total_mb <= 0:
            continue
        temp_c: float | None = None
        if len(parts) >= 5:
            try:
                parsed_temp = float(parts[4])
                if math.isfinite(parsed_temp):
                    temp_c = parsed_temp
            except ValueError:
                temp_c = None
        used_pct = round((used_mb / total_mb) * 100.0, 2)
        row = {
            "gpu_telemetry_status": "available",
            "gpu_name": parts[0],
            "gpu_vram_used_mb": int(round(used_mb)),
            "gpu_vram_total_mb": int(round(total_mb)),
            "gpu_vram_free_mb": int(round(free_mb)),
            "gpu_vram_used_percent": used_pct,
        }
        if temp_c is not None:
            row["gpu_temperature_c"] = temp_c
        if worst is None or row["gpu_vram_used_percent"] > worst["gpu_vram_used_percent"]:
            worst = row
    return worst if worst is not None else {"gpu_telemetry_status": "unavailable"}
