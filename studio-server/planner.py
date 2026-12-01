"""Turn a chat idea into a video plan. Generation is a separate, billed step.

`pipeline` stays `clip` for the current photo/video and transform modes.
A future director pass can switch that field to `director` without changing
the plan shape.
"""

from __future__ import annotations

import json
import math
import re
import os
from typing import Any

import httpx

ALLOWED_SECONDS = tuple(range(5, 61, 5))  # every 5 s clip count; 35 s etc. must not snap to 30
MAX_SECONDS = 60
GENERATION_MODES = {"video", "transform"}
PIPELINE_CLIP = "clip"

TEMPLATES: dict[str, dict[str, Any]] = {
    "room": {
        "label": "Ремонт комнаты",
        "mode": "transform",
        "seconds": 10,
        "title": "Ремонт комнаты",
        "stages": ["Комната как есть", "Смена отделки и света", "Готовая комната"],
        "before": "Та же комната до ремонта: прежняя мебель, тусклый свет, старые поверхности.",
        "after": "Та же комната после ремонта: светлые стены, новый свет, аккуратная мебель.",
        "prompt": "Одна и та же комната до и после ремонта. Сначала устаревшая отделка и тусклый свет, затем обновлённые стены, свет и мебель. Камера не прыгает, люди не появляются.",
    },
    "facade": {
        "label": "Фасад",
        "mode": "transform",
        "seconds": 10,
        "title": "Обновление фасада",
        "stages": ["Фасад как есть", "Ремонт стен и окон", "Свежий фасад"],
        "before": "Фасад дома до работ: прежняя штукатурка, старые окна, тусклый цвет.",
        "after": "Тот же фасад после ремонта: чистые стены, обновлённые окна, ровный свет.",
        "prompt": "Один и тот же фасад дома до и после ремонта. Камера статичная, ракурс не меняется, без людей и без новых зданий вокруг.",
    },
    "yard": {
        "label": "Двор",
        "mode": "video",
        "seconds": 10,
        "title": "Двор",
        "stages": ["Общий вид двора", "Проход по дорожке", "Зелень и свет"],
        "before": "Двор в начале кадра: дорожка, дом и растения как есть.",
        "after": "Тот же двор ближе к зелени, с мягким дневным светом.",
        "prompt": "Короткий спокойный проход по двору частного дома: дорожка, зелень, фасад. Без людей, без текста, естественный дневной свет.",
    },
    "before-after": {
        "label": "Было → стало",
        "mode": "transform",
        "seconds": 10,
        "title": "Было → стало",
        "stages": ["Кадр «было»", "Плавная смена", "Кадр «стало»"],
        "before": "Исходное состояние объекта, без новых предметов.",
        "after": "Тот же объект после изменения, тот же ракурс.",
        "prompt": "Один и тот же объект до и после изменения. Ракурс и камера стабильные, без людей и без текста в кадре.",
    },
    "door": {
        "label": "Пролёт через дверь",
        "mode": "video",
        "seconds": 5,
        "title": "Пролёт через дверь",
        "stages": ["Подход к двери", "Проход в проём", "Комната за дверью"],
        "before": "Закрытая или приоткрытая дверь в начале движения.",
        "after": "Комната, которая открывается за дверью.",
        "prompt": "Плавный пролёт камеры через дверной проём в соседнюю комнату. Одно непрерывное движение, без склеек, без людей и без текста.",
    },
    "product": {
        "label": "Реклама товара",
        "mode": "video",
        "seconds": 10,
        "title": "Реклама товара",
        "stages": ["Товар в кадре", "Медленный обход", "Финальный акцент"],
        "before": "Товар целиком на чистом фоне.",
        "after": "Тот же товар крупнее, с мягким светом.",
        "prompt": "Короткая рекламная сцена одного товара на чистом фоне: медленный обход камеры, мягкий свет, без текста, без рук и без других предметов.",
    },
}


def snap_seconds(value: Any) -> int:
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        seconds = 10
    if seconds in ALLOWED_SECONDS:
        return seconds
    return min(ALLOWED_SECONDS, key=lambda item: abs(item - max(5, seconds)))


_TIMED_STAGE = re.compile(
    r"(?:^|[\s(;.])(\d{1,3})\s*(?:с|s|сек\w*|sec\w*)?\s*[-–—]\s*(\d{1,3})\s*(?:с|s|сек\w*|sec\w*)?\s*\)?\s*[:—–-]",
    re.IGNORECASE,
)


def idea_missing_from_prompt(idea: str, prompt: str) -> bool:
    """True when the user's words are not already a whole word or phrase in the plan.

    Case does not matter. A short idea must not match inside a longer word
    («сад» is not «фасада»).
    """
    text = (idea or "").strip()
    if not text:
        return False
    pattern = r"(?<!\w)" + re.escape(text.casefold()) + r"(?!\w)"
    return re.search(pattern, (prompt or "").casefold()) is None


def timed_seconds(prompt: Any) -> int:
    """Length implied by timed stages like '0-5s: ... 30-35s: ...': last end, rounded up to 5 s, capped.
    0 when the prompt has fewer than two timed stages."""
    ends = []
    for match in _TIMED_STAGE.finditer(str(prompt or "")):
        start, end = int(match.group(1)), int(match.group(2))
        if 0 < end - start <= 30:
            ends.append(end)
    if len(ends) < 2:
        return 0
    return min(MAX_SECONDS, int(math.ceil(max(ends) / 5.0)) * 5)


def request_portion(prompt: Any) -> str:
    """The new request only. A revision appends the previous timeline under Video context."""
    text = str(prompt or "")
    for marker in ("\nVideo context:", "\nPrevious version request:"):
        cut = text.find(marker)
        if cut >= 0:
            text = text[:cut]
    return text.strip()


def generation_seconds(seconds: Any, prompt: Any, *, locked: bool = False) -> int:
    """Honor an explicit length. Otherwise a staged prompt can only lengthen the clip, never via old context."""
    try:
        chosen = max(5, int(seconds or 5))
    except (TypeError, ValueError):
        chosen = 5
    if locked:
        return chosen
    implied = timed_seconds(request_portion(prompt))
    return implied if implied > chosen else chosen


def credits_for(seconds: int) -> int:
    return max(1, math.ceil(max(5, int(seconds or 5)) / 5))


def _director_hook() -> dict[str, Any]:
    return {"available": False, "mode": "director"}


def _plan(
    *,
    title: str,
    seconds: int,
    stages: list[str],
    before: str,
    after: str,
    prompt: str,
    mode: str,
    template: str | None,
    source: str,
) -> dict[str, Any]:
    duration = snap_seconds(max(int(seconds or 0), timed_seconds(prompt)))
    clean_mode = mode if mode in GENERATION_MODES else "video"
    clean_stages = [str(step).strip() for step in stages if str(step).strip()][:6]
    if len(clean_stages) < 2:
        clean_stages = ["Начало", "Финальный кадр"]
    return {
        "title": (title or "План ролика").strip()[:80] or "План ролика",
        "seconds": duration,
        "stages": clean_stages,
        "frames": {"before": before.strip()[:400], "after": after.strip()[:400]},
        "clips": credits_for(duration),
        "credits": credits_for(duration),
        "prompt": prompt.strip()[:4000],
        "mode": clean_mode,
        "pipeline": PIPELINE_CLIP,
        "director": _director_hook(),
        "template": template,
        "source": source,
    }


def template_plan(template_id: str, idea: str = "") -> dict[str, Any] | None:
    template = TEMPLATES.get(template_id)
    if not template:
        return None
    prompt = template["prompt"]
    if idea.strip():
        prompt = (idea.strip() + "\n\nРекомендации по съёмке, если подходят к запросу: " + prompt)[:4000]
    return _plan(
        title=template["title"],
        seconds=template["seconds"],
        stages=list(template["stages"]),
        before=template["before"],
        after=template["after"],
        prompt=prompt,
        mode=template["mode"],
        template=template_id,
        source="template",
    )


def _match_template(idea: str) -> str | None:
    text = idea.lower()
    rules = (
        ("product", ("товар", "реклам", "продукт")),
        ("facade", ("фасад",)),
        ("door", ("через дверь", "через дверной", "через проём", "через проем", "сквозь дверь")),
        ("yard", ("двор", "сад", "участок")),
        ("room", ("комнат", "ремонт", "кухн", "гости")),
        ("before-after", ("было", "стало", "до и после")),
    )
    for template_id, words in rules:
        if any(word in text for word in words):
            return template_id
    return None


def template_plan_for_idea(idea: str, *, seconds: int | None = None, mode: str | None = None) -> dict[str, Any]:
    matched = _match_template(idea)
    if matched:
        plan = template_plan(matched, idea)
        assert plan is not None
        if seconds:
            plan["seconds"] = snap_seconds(seconds)
            plan["clips"] = plan["credits"] = credits_for(plan["seconds"])
        if mode in GENERATION_MODES:
            plan["mode"] = mode
        return plan
    duration = snap_seconds(seconds or 10)
    title = idea.strip().split("\n", 1)[0][:80] or "План ролика"
    chosen = mode if mode in GENERATION_MODES else "video"
    return _plan(
        title=title,
        seconds=duration,
        stages=["Первый кадр", "Основное действие", "Финальный кадр"],
        before="Сцена в начале ролика, без текста.",
        after="Та же сцена в конце, с понятным итогом.",
        prompt=idea.strip()[:4000] or "Короткий ролик по описанию пользователя, без текста в кадре.",
        mode=chosen,
        template=None,
        source="template",
    )


def plan_from_llm_payload(payload: Any, *, fallback: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    prompt = str(payload.get("prompt") or "").strip()
    if not prompt:
        return None
    mode = payload.get("mode")
    if mode not in GENERATION_MODES:
        mode = fallback["mode"]
    stages = payload.get("stages") if isinstance(payload.get("stages"), list) else fallback["stages"]
    frames = payload.get("frames") if isinstance(payload.get("frames"), dict) else {}
    before = str(payload.get("before") or frames.get("before") or fallback["frames"]["before"])
    after = str(payload.get("after") or frames.get("after") or fallback["frames"]["after"])
    plan = _plan(
        title=str(payload.get("title") or fallback["title"]),
        seconds=payload.get("seconds") or fallback["seconds"],
        stages=stages,
        before=before,
        after=after,
        prompt=prompt,
        mode=mode,
        template=fallback.get("template"),
        source="llm",
    )
    return plan


def _extract_json(text: str) -> Any:
    raw = text.strip()
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[-1]
        raw = raw.rsplit("```", 1)[0]
    start = raw.find("{")
    end = raw.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        return json.loads(raw[start:end + 1])
    except json.JSONDecodeError:
        return None


async def llm_plan(idea: str, fallback: dict[str, Any]) -> dict[str, Any] | None:
    key = os.environ.get("LLM_API_KEY", "").strip()
    if not key:
        return None
    model = os.environ.get("LLM_MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini"
    base = os.environ.get("LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    system = (
        "Составь план короткого ролика. Верни только JSON с полями "
        "title, seconds (кратно 5, от 5 до 60; если в запросе есть этапы вида «0-5 с: … 30-35 с: …», то последняя граница), stages (массив коротких фраз), "
        "before, after, prompt, mode (video или transform). "
        "Сохрани порядок событий, постоянные ориентиры, требования к ракурсу и финальный кадр. "
        "mode=transform только для «было → стало». Не добавляй mode=director."
    )
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            response = await client.post(
                base + "/chat/completions",
                headers={"Authorization": "Bearer " + key},
                json={
                    "model": model,
                    "temperature": 0.2,
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": idea or fallback["title"]},
                    ],
                },
            )
        response.raise_for_status()
        content = response.json()["choices"][0]["message"]["content"]
    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError):
        return None
    return plan_from_llm_payload(_extract_json(str(content)), fallback=fallback)


async def create_plan(
    *,
    idea: str = "",
    template_id: str | None = None,
    seconds: int | None = None,
    mode: str | None = None,
    pipeline: str | None = None,
    scene: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if template_id:
        plan = template_plan(template_id, idea)
        if plan is None:
            plan = template_plan_for_idea(idea or template_id, seconds=seconds, mode=mode)
        else:
            if seconds:
                plan["seconds"] = snap_seconds(seconds)
                plan["clips"] = plan["credits"] = credits_for(plan["seconds"])
            if mode in GENERATION_MODES:
                plan["mode"] = mode
    else:
        fallback = template_plan_for_idea(idea, seconds=seconds, mode=mode)
        planned = await llm_plan(idea, fallback)
        plan = planned or fallback
        if planned and idea_missing_from_prompt(idea, plan.get("prompt") or ""):
            plan["prompt"] = (idea.strip() + "\n\nУточнения плана, если подходят к запросу: " + plan["prompt"])[:4000]
    implied = timed_seconds(idea) or timed_seconds(plan.get("prompt"))
    if implied and implied > int(plan.get("seconds") or 0):
        plan["seconds"] = implied  # the prompt's own timeline wins over a smaller snapped length
        plan["clips"] = plan["credits"] = credits_for(implied)
    if isinstance(scene, dict) and scene.get("assetId"):
        plan["scene"] = {
            "assetId": scene.get("assetId"),
            "room": str(scene.get("room") or "")[:80],
            "character": str(scene.get("character") or "")[:80],
        }
    if pipeline == "director":
        from director import apply_director
        plan = apply_director(plan)
    return plan
