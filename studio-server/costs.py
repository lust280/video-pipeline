"""Cost, revenue and GPU-timing helpers for Video Studio (no DB imports)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

BERLIN = ZoneInfo("Europe/Berlin")


def pack_unit_price(pack: dict[str, Any] | None) -> float:
    if not pack:
        return 0.0
    credits = int(pack.get("credits") or 0)
    if credits <= 0:
        return 0.0
    return float(pack["amount"]) / 100.0 / credits


def unit_price_for_reason(reason: str | None, packs: dict[str, dict[str, Any]]) -> float:
    text = (reason or "").strip()
    if not text or text == "welcome" or text.startswith("welcome"):
        return 0.0
    if text.startswith("stripe:"):
        pack_id = text.split(":", 1)[1].strip()
        if pack_id in packs:
            return pack_unit_price(packs[pack_id])
        # unknown paid pack: conservative estimate at the cheapest listed rate
        # (Studio, currently 99.99/250 = $0.40 per credit)
        if "studio" in packs:
            return pack_unit_price(packs["studio"])
        return 0.0
    return 0.0


def estimate_revenue(
    ledger: list[tuple[int, str]],
    charged: int,
    *,
    unlimited: bool = False,
    packs: dict[str, dict[str, Any]] | None = None,
) -> float:
    """USD revenue for `charged` credits using FIFO lots from the ledger.

    Welcome lots and FREE_EMAILS (unlimited / charged=0) are 0. Stripe pack
    lots use that pack's price per credit. generate_refund puts the most
    recently consumed lots back at the front, in their original FIFO order,
    so a refunded welcome lot stays ahead of a paid pack.
    """
    if unlimited or charged <= 0:
        return 0.0
    packs = packs or {}
    lots: list[list[float]] = []
    consumed: list[list[float]] = []
    for delta, reason in ledger:
        qty = int(delta)
        if qty > 0:
            if (reason or "").strip() == "generate_refund" and consumed:
                left = qty
                restored: list[list[float]] = []
                while left > 0 and consumed:
                    last = consumed.pop()
                    take = min(last[0], left)
                    restored.append([take, last[1]])
                    left -= take
                    if last[0] > take:
                        consumed.append([last[0] - take, last[1]])
                # Pop order is newest-first; reversing puts the oldest lot first.
                lots = list(reversed(restored)) + lots
                if left > 0:
                    lots.append([float(left), unit_price_for_reason("stripe:studio", packs)])
            else:
                lots.append([float(qty), unit_price_for_reason(reason, packs)])
        elif qty < 0:
            left = float(-qty)
            i = 0
            while left > 0 and i < len(lots):
                take = min(lots[i][0], left)
                if take:
                    lots[i][0] -= take
                    consumed.append([take, lots[i][1]])
                    left -= take
                i += 1
            lots = [lot for lot in lots if lot[0] > 0]
    left = float(charged)
    revenue = 0.0
    for lot in lots:
        if left <= 0:
            break
        take = min(lot[0], left)
        revenue += take * lot[1]
        left -= take
    if left > 0:
        revenue += left * pack_unit_price(packs.get("studio"))
    return round(revenue, 6)


def _as_nonneg_float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number < 0 or number > 10_000_000:
        return None
    return number


def _as_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value
    if isinstance(value, (int, float)) and value > 1_000_000_000:
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            parsed = datetime.fromisoformat(text)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed
        except ValueError:
            return None
    return None


def gpu_seconds_from_status(
    status: dict[str, Any] | None,
    started_at: datetime | None = None,
    ended_at: datetime | None = None,
) -> float | None:
    """Prefer explicit GPU/elapsed seconds from the pod status payload.

    Known shapes include elapsed_s (studio/job APIs), gpu_seconds, and
    timing.total. Falls back to wall-clock started/ended if present.
    """
    data = status if isinstance(status, dict) else {}
    for key in (
        "gpu_seconds",
        "gpuSeconds",
        "elapsed_s",
        "elapsed",
        "elapsedSec",
        "duration_s",
        "gpu_s",
    ):
        if key in data:
            value = _as_nonneg_float(data.get(key))
            if value is not None:
                return round(value, 3)
    timing = data.get("timing") or data.get("timings") or {}
    if isinstance(timing, dict):
        for key in ("gpu_seconds", "gpu", "elapsed_s", "elapsed", "total"):
            value = _as_nonneg_float(timing.get(key))
            if value is not None:
                return round(value, 3)
    start = _as_datetime(data.get("started") or data.get("started_at") or data.get("start"))
    end = _as_datetime(data.get("finished") or data.get("ended_at") or data.get("finished_at") or data.get("end"))
    if start and end and end >= start:
        return round((end - start).total_seconds(), 3)
    if started_at and ended_at and ended_at >= started_at:
        return round((ended_at - started_at).total_seconds(), 3)
    return None


def compute_gpu_cost(gpu_seconds: float | None, hourly: float) -> float:
    seconds = max(0.0, float(gpu_seconds or 0))
    return round(seconds * float(hourly) / 3600.0, 6)


def avg_cost_per_5s(compute_cost: float, video_seconds: float | int | None) -> float | None:
    units = max(0.0, float(video_seconds or 0)) / 5.0
    if units <= 0:
        return None
    return round(float(compute_cost) / units, 6)


def berlin_date(value: datetime | None) -> str | None:
    if not value:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(BERLIN).date().isoformat()


def summarize_days(videos: list[dict[str, Any]]) -> list[dict[str, Any]]:
    buckets: dict[str, dict[str, Any]] = {}
    for video in videos:
        day = berlin_date(video.get("started_at") or video.get("created_at")) or "unknown"
        bucket = buckets.setdefault(
            day,
            {
                "date": day,
                "videos": 0,
                "video_seconds": 0,
                "gpu_seconds": 0.0,
                "credits_charged": 0,
                "compute_cost": 0.0,
                "revenue": 0.0,
            },
        )
        bucket["videos"] += 1
        bucket["video_seconds"] += int(video.get("video_seconds") or 0)
        bucket["gpu_seconds"] += float(video.get("gpu_seconds") or 0)
        bucket["credits_charged"] += int(video.get("credits_charged") or 0)
        bucket["compute_cost"] += float(video.get("compute_cost") or 0)
        bucket["revenue"] += float(video.get("revenue") or 0)
    days = []
    for day in sorted(buckets, reverse=True):
        bucket = buckets[day]
        bucket["gpu_seconds"] = round(bucket["gpu_seconds"], 3)
        bucket["compute_cost"] = round(bucket["compute_cost"], 6)
        bucket["revenue"] = round(bucket["revenue"], 6)
        bucket["margin"] = round(bucket["revenue"] - bucket["compute_cost"], 6)
        bucket["avg_cost_per_5s"] = avg_cost_per_5s(bucket["compute_cost"], bucket["video_seconds"])
        days.append(bucket)
    return days


TERMINAL_STATES = {"done", "error", "failed", "cancelled", "canceled"}
