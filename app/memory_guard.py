from __future__ import annotations

import asyncio
import gc
import logging
from pathlib import Path
from typing import Iterable

logger = logging.getLogger(__name__)

MIB = 1024 * 1024
MEMORY_GUARD_INTERVAL_SECONDS = 10
MEMORY_EMERGENCY_THRESHOLD_BYTES = 800 * MIB
MEMORY_CRITICAL_THRESHOLD_BYTES = 900 * MIB
MEMORY_RECOVERY_THRESHOLD_BYTES = 700 * MIB

# These jobs are optional/best-effort. Payment reconciliation, Telegram polling,
# live order delivery, and credit/billing workers are deliberately excluded.
PAUSABLE_TASK_NAMES = {
    "noyra-random-notifications",
    "noyra-weekend-broadcast",
    "noyra-feature-announcement",
    "noyra-engage-broadcast",
    "noyra-feature-vote-broadcast",
    "noyra-feedback-prompts",
    "noyra-raid-reader",
}


def _read_int(path: str) -> int | None:
    try:
        raw = Path(path).read_text(encoding="ascii").strip()
        if raw == "max":
            return None
        return int(raw)
    except (OSError, ValueError):
        return None


def _cgroup_memory() -> tuple[int | None, int | None, str]:
    """Return cgroup usage/limit in bytes, supporting cgroup v2 and v1."""
    usage = _read_int("/sys/fs/cgroup/memory.current")
    limit = _read_int("/sys/fs/cgroup/memory.max")
    if usage is not None:
        return usage, limit, "v2"

    usage = _read_int("/sys/fs/cgroup/memory/memory.usage_in_bytes")
    limit = _read_int("/sys/fs/cgroup/memory/memory.limit_in_bytes")
    if usage is not None:
        return usage, limit, "v1"
    return None, None, "unavailable"


def _process_rss_bytes() -> int | None:
    try:
        for line in Path("/proc/self/status").read_text(encoding="ascii").splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def _format_mib(value: int | None) -> str:
    return "unknown" if value is None else f"{value / MIB:.1f}MiB"


async def memory_emergency_guard(
    tasks: Iterable[asyncio.Task],
    *,
    service_name: str,
) -> None:
    """Observe container memory and cancel only explicitly optional tasks at 800 MiB.

    Cancelled jobs are not restarted automatically: a service restart is required
    after the memory incident is investigated. Durable payment/order workers remain
    untouched. This is containment, not a substitute for fixing a memory leak.
    """
    task_list = [task for task in tasks if task is not None]
    emergency_triggered = False
    critical_logged = False
    recovery_logged = False

    logger.info(
        "[MEMORY_GUARD] %s active; emergency=%s critical=%s recovery=%s interval=%ss",
        service_name,
        _format_mib(MEMORY_EMERGENCY_THRESHOLD_BYTES),
        _format_mib(MEMORY_CRITICAL_THRESHOLD_BYTES),
        _format_mib(MEMORY_RECOVERY_THRESHOLD_BYTES),
        MEMORY_GUARD_INTERVAL_SECONDS,
    )

    while True:
        try:
            usage, limit, version = _cgroup_memory()
            rss = _process_rss_bytes()
            logger.info(
                "[MEMORY_GUARD] service=%s cgroup=%s usage=%s limit=%s process_rss=%s",
                service_name, version, _format_mib(usage),
                _format_mib(limit), _format_mib(rss),
            )

            if usage is not None and usage >= MEMORY_EMERGENCY_THRESHOLD_BYTES and not emergency_triggered:
                emergency_triggered = True
                cancelled = []
                for task in task_list:
                    if task.done():
                        continue
                    if task.get_name() in PAUSABLE_TASK_NAMES:
                        task.cancel()
                        cancelled.append(task.get_name())
                gc.collect()
                logger.error(
                    "[MEMORY_GUARD] EMERGENCY service=%s usage=%s; cancelled_optional_tasks=%s; "
                    "payment, Telegram polling, live order, and billing workers were preserved. "
                    "Optional tasks stay stopped until service restart.",
                    service_name, _format_mib(usage), cancelled or "none",
                )

            if usage is not None and usage >= MEMORY_CRITICAL_THRESHOLD_BYTES and not critical_logged:
                critical_logged = True
                logger.critical(
                    "[MEMORY_GUARD] CRITICAL service=%s usage=%s; optional work already contained. "
                    "No forced process exit will be attempted because it could interrupt in-flight transactions.",
                    service_name, _format_mib(usage),
                )

            if usage is not None and usage < MEMORY_RECOVERY_THRESHOLD_BYTES:
                if emergency_triggered and not recovery_logged:
                    recovery_logged = True
                    logger.warning(
                        "[MEMORY_GUARD] service=%s memory fell below recovery threshold (%s). "
                        "Cancelled optional jobs remain stopped until a controlled service restart.",
                        service_name, _format_mib(usage),
                    )
                if not emergency_triggered:
                    critical_logged = False
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[MEMORY_GUARD] monitor pass failed for %s", service_name)

        await asyncio.sleep(MEMORY_GUARD_INTERVAL_SECONDS)
