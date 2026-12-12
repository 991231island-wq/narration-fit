"""第 1 步的分段材料。改稿前收成时间轴 JSON 和按段口播，不改校验脚本。

打点只记「从这里切开」。确定分段时，开头是 0，结尾是视频自己的长度。
再确定一次时，已写的口播跟着原来的段走。
"""

from __future__ import annotations

import json
from typing import Any

from studio_lib.align_and_rewrite import _split_paragraphs
from studio_lib.pipeline import EXAMPLES

VISUAL_FALLBACK = "（这段还没写画面）"
MAX_SEGMENTS = 16
_CLOSE = 0.05
_EPS = 0.001


def parse_seconds(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = round(float(value), 2)
    except (TypeError, ValueError):
        return None
    if number < 0:
        return None
    return number


def format_seconds(value: float) -> str:
    number = round(float(value), 2)
    if number == int(number):
        return str(int(number))
    return f"{number:.2f}".rstrip("0").rstrip(".")


def format_clock(value: float) -> str:
    """和播放器一样的分:秒。有小数就留下，13.5 秒写成 0:13.5。"""
    total = round(float(value) + 1e-9, 2)
    if total < 0:
        total = 0.0
    minutes = int(total // 60)
    seconds = round(total - minutes * 60, 2)
    if seconds >= 60:
        minutes += 1
        seconds = round(seconds - 60, 2)
    whole = int(seconds)
    fraction = round(seconds - whole, 2)
    if fraction < 0.005:
        return f"{minutes}:{whole:02d}"
    text = f"{fraction:.2f}".rstrip("0").rstrip(".")
    return f"{minutes}:{whole:02d}{text[1:]}"


def _fmt(value: float) -> str:
    return format_seconds(value)


def sort_segments(segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(segments, key=lambda row: (float(row["start_s"]), float(row["end_s"])))


def _copy(segments: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    copied = []
    for row in segments or []:
        copied.append(
            {
                "start_s": float(row.get("start_s") or 0),
                "end_s": float(row.get("end_s") or 0),
                "narration": str(row.get("narration") or ""),
                "visual": str(row.get("visual") or ""),
                "label": str(row.get("label") or ""),
            }
        )
    return copied


def _blank(start_s: float, end_s: float) -> dict[str, Any]:
    return {
        "start_s": float(start_s),
        "end_s": float(end_s),
        "narration": "",
        "visual": "",
        "label": "",
    }


def _copy_words(dst: dict[str, Any], src: dict[str, Any]) -> None:
    dst["narration"] = str(src.get("narration") or "").strip()
    dst["visual"] = str(src.get("visual") or "").strip()
    dst["label"] = str(src.get("label") or "")


def _overlaps(left: dict[str, Any], right: dict[str, Any]) -> bool:
    return float(left["start_s"]) < float(right["end_s"]) - _EPS and float(right["start_s"]) < float(
        left["end_s"]
    ) - _EPS


def _overlap_len(left: dict[str, Any], right: dict[str, Any]) -> float:
    start = max(float(left["start_s"]), float(right["start_s"]))
    end = min(float(left["end_s"]), float(right["end_s"]))
    if end <= start + _EPS:
        return 0.0
    return end - start


def overlap_message(segments: list[dict[str, Any]]) -> str:
    ordered = sort_segments(segments)
    for previous, current in zip(ordered, ordered[1:]):
        if float(current["start_s"]) < float(previous["end_s"]) - _EPS:
            return (
                f"{_fmt(previous['start_s'])}–{_fmt(previous['end_s'])} 秒和 "
                f"{_fmt(current['start_s'])}–{_fmt(current['end_s'])} 秒重叠了。"
            )
    return ""


def _clean_marks(marks: list[Any] | None, duration: float) -> list[float]:
    cleaned: list[float] = []
    for mark in marks or []:
        moment = parse_seconds(mark)
        if moment is None:
            continue
        if moment <= _CLOSE or moment >= duration - _CLOSE:
            continue
        if any(abs(moment - kept) < _CLOSE for kept in cleaned):
            continue
        cleaned.append(moment)
    cleaned.sort()
    return cleaned[: MAX_SEGMENTS - 1]


def add_mark(marks: list[Any] | None, moment: Any, duration: Any) -> tuple[list[float], str]:
    """加上一个切开的时间点。点不是一段的结尾。"""
    duration_s = parse_seconds(duration)
    current = _clean_marks(marks, duration_s) if duration_s else []
    if duration_s is None or duration_s <= 0:
        kept = []
        for mark in marks or []:
            parsed = parse_seconds(mark)
            if parsed is not None and parsed > _CLOSE:
                kept.append(parsed)
        kept.sort()
        return kept, "还没读到视频长度。请先上传视频。"
    point = parse_seconds(moment)
    if point is None:
        return current, "时间点要是大于 0 的秒数。"
    if point <= _CLOSE:
        return current, "开头不用点。点是从这里切开。"
    if point >= duration_s - _CLOSE:
        return current, "结尾不用点。结尾用视频自己的结束时间。"
    for kept in current:
        if abs(kept - point) < _CLOSE:
            return current, "这个点和已有的点太近，没有新加。"
    if len(current) >= MAX_SEGMENTS - 1:
        return current, f"点太多了。一次最多分成 {MAX_SEGMENTS} 段。"
    current.append(point)
    current.sort()
    return current, f"已在 {format_clock(point)} 标记。这个点从这里切开。"


def remove_mark_at(marks: list[Any] | None, index: Any) -> tuple[list[float], str]:
    current: list[float] = []
    for mark in marks or []:
        parsed = parse_seconds(mark)
        if parsed is not None:
            current.append(parsed)
    current.sort()
    try:
        chosen = int(index)
    except (TypeError, ValueError):
        return current, "先选一个要去掉的点。"
    if chosen < 0 or chosen >= len(current):
        return current, "先选一个要去掉的点。"
    gone = current.pop(chosen)
    return current, f"已去掉 {format_clock(gone)}。"


def _bounds(marks: list[float], duration: float) -> list[float]:
    return [0.0, *marks, float(duration)]


def _build_segments(marks: list[float], duration: float) -> list[dict[str, Any]]:
    fresh = []
    edges = _bounds(marks, duration)
    for start, end in zip(edges, edges[1:]):
        if end - start <= _EPS:
            continue
        fresh.append(_blank(start, end))
    return fresh


def _gaps(segments: list[dict[str, Any]], duration: float) -> list[tuple[float, float]]:
    rows = sort_segments(segments)
    gaps: list[tuple[float, float]] = []
    cursor = 0.0
    for row in rows:
        if float(row["start_s"]) > cursor + _EPS:
            gaps.append((cursor, float(row["start_s"])))
        cursor = max(cursor, float(row["end_s"]))
    if duration > cursor + _EPS:
        gaps.append((cursor, float(duration)))
    return gaps


def _in_untouched_gap(segment: dict[str, Any], gaps: list[tuple[float, float]], marks: list[float]) -> bool:
    start = float(segment["start_s"])
    end = float(segment["end_s"])
    for gap_start, gap_end in gaps:
        inside = start >= gap_start - _EPS and end <= gap_end + _EPS
        if not inside:
            continue
        if any(gap_start + _EPS < mark < gap_end - _EPS for mark in marks):
            return False
        return True
    return False


def _merge_notice(leftovers: list[str]) -> str:
    texts = [text.strip() for text in leftovers if text and text.strip()]
    if not texts:
        return ""
    lines = ["被并掉的那段还有这些字，没有删掉。需要的话，复制回上面的口播里。"]
    for index, text in enumerate(texts, start=1):
        lines.append(f"（{index}）{text}")
    return "\n".join(lines)


def _inherit_more(old: list[dict[str, Any]], fresh: list[dict[str, Any]]) -> str:
    """段变多：被切开的字留在前半段，新的后半段是空的。"""
    leftovers: list[str] = []
    index = 0
    for src in old:
        while index < len(fresh) and float(fresh[index]["end_s"]) <= float(src["start_s"]) + _EPS:
            index += 1
        if index >= len(fresh) or not _overlaps(src, fresh[index]):
            text = str(src.get("narration") or "").strip()
            if text:
                leftovers.append(text)
            continue
        _copy_words(fresh[index], src)
        index += 1
        while index < len(fresh) and float(fresh[index]["start_s"]) < float(src["end_s"]) - _EPS:
            index += 1
    return _merge_notice(leftovers)


def _best_host(src: dict[str, Any], fresh: list[dict[str, Any]], start_index: int) -> int | None:
    best_index = None
    best_overlap = 0.0
    for index in range(start_index, len(fresh)):
        if float(fresh[index]["start_s"]) >= float(src["end_s"]) - _EPS:
            break
        overlap = _overlap_len(src, fresh[index])
        if overlap > best_overlap:
            best_overlap = overlap
            best_index = index
    return best_index


def _inherit_fewer(old: list[dict[str, Any]], fresh: list[dict[str, Any]]) -> str:
    """段变少：合成时留更早那段的字，后面的字交给提示。"""
    leftovers: list[str] = []
    start_index = 0
    for src in old:
        host = _best_host(src, fresh, start_index)
        text = str(src.get("narration") or "").strip()
        if host is None:
            if text:
                leftovers.append(text)
            continue
        if fresh[host].get("_claimed"):
            if text:
                leftovers.append(text)
        else:
            _copy_words(fresh[host], src)
            fresh[host]["_claimed"] = True
        start_index = host
    for segment in fresh:
        segment.pop("_claimed", None)
    return _merge_notice(leftovers)


def _inherit(old: list[dict[str, Any]], fresh: list[dict[str, Any]]) -> str:
    if not old or not fresh:
        return ""
    if len(old) == len(fresh):
        for dst, src in zip(fresh, old):
            _copy_words(dst, src)
        return ""
    if len(fresh) > len(old):
        return _inherit_more(old, fresh)
    return _inherit_fewer(old, fresh)


def confirm_segments(
    marks: list[Any] | None,
    duration: Any,
    previous: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """按切点把 0 到视频结尾分成段，并尽量留住已经写过的口播。"""
    duration_s = parse_seconds(duration)
    if duration_s is None or duration_s <= 0:
        return _copy(previous), "还没读到视频长度。请先上传视频。"
    cuts = _clean_marks(marks, duration_s)
    fresh = _build_segments(cuts, duration_s)
    old = sort_segments(_copy(previous))
    if not old:
        return fresh, ""
    gaps = _gaps(old, duration_s)
    kept = [segment for segment in fresh if not _in_untouched_gap(segment, gaps, cuts)]
    if kept:
        fresh = kept
    return fresh, _inherit(old, fresh)


def remove_segment(
    segments: list[dict[str, Any]] | None,
    index: Any,
) -> tuple[list[dict[str, Any]], str]:
    """删掉一整段。调用前应先问过用户。"""
    current = _copy(segments)
    try:
        chosen = int(index)
    except (TypeError, ValueError):
        return current, "先选定要删的一段。"
    if chosen < 0 or chosen >= len(current):
        return current, "先选定要删的一段。"
    current.pop(chosen)
    if not current:
        return [], "分段已清空。可以重新打点，再确定。"
    return current, "已删掉这一段，里面的字也去掉了。"


def apply_slot_text(
    segments: list[dict[str, Any]] | None,
    narrations: list[Any],
    visuals: list[Any],
) -> list[dict[str, Any]]:
    rows = _copy(segments)
    for index, row in enumerate(rows):
        if index < len(narrations) and narrations[index] is not None:
            row["narration"] = str(narrations[index]).strip()
        if index < len(visuals) and visuals[index] is not None:
            row["visual"] = str(visuals[index]).strip()
    return rows


def marks_from_segments(segments: list[dict[str, Any]] | None, duration: Any) -> list[float]:
    duration_s = parse_seconds(duration)
    marks: list[float] = []
    rows = sort_segments(_copy(segments))
    for previous, current in zip(rows, rows[1:]):
        if abs(float(current["start_s"]) - float(previous["end_s"])) > _EPS:
            continue
        edge = float(previous["end_s"])
        if edge <= _CLOSE:
            continue
        if duration_s is not None and edge >= duration_s - _CLOSE:
            continue
        if any(abs(edge - kept) < _CLOSE for kept in marks):
            continue
        marks.append(edge)
    marks.sort()
    return marks


def segments_ready(segments: list[dict[str, Any]] | None) -> bool:
    rows = _copy(segments)
    if not rows:
        return False
    if overlap_message(rows):
        return False
    for row in rows:
        if float(row["end_s"]) <= float(row["start_s"]):
            return False
        if not row["narration"].strip():
            return False
    return True


def readiness_note(segments: list[dict[str, Any]] | None) -> str:
    rows = _copy(segments)
    if not rows:
        return "还没有分段。"
    problem = overlap_message(rows)
    if problem:
        return problem
    missing = [str(index) for index, row in enumerate(rows, start=1) if not row["narration"].strip()]
    if missing:
        return "还没写口播：" + "、".join(f"第 {item} 段" for item in missing) + "。"
    return "口播已齐。"


def build_job_inputs(title: str, segments: list[dict[str, Any]] | None) -> tuple[str, str]:
    """收成脚本认识的时间轴 JSON，以及按段用空行隔开的口播。"""
    rows = sort_segments(_copy(segments))
    timeline_rows = []
    paragraphs = []
    for index, row in enumerate(rows, start=1):
        narration = " ".join(part.strip() for part in row["narration"].splitlines() if part.strip())
        paragraphs.append(narration)
        visual = row["visual"].strip() or VISUAL_FALLBACK
        label = row["label"].strip() or f"第{index}段"
        timeline_rows.append(
            {
                "segment_id": f"s{index}",
                "start_s": float(row["start_s"]),
                "end_s": float(row["end_s"]),
                "label": label,
                "visual": visual,
            }
        )
    timeline = {
        "title": (title or "").strip() or "口播对照",
        "segments": timeline_rows,
    }
    return json.dumps(timeline, ensure_ascii=False), "\n\n".join(paragraphs)


def example_materials() -> tuple[str, list[dict[str, Any]], str, float, str, float]:
    """示例视频不附文件。时间和口播来自仓库里的馒头示例。"""
    timeline = json.loads((EXAMPLES / "demo-timeline.json").read_text(encoding="utf-8"))
    draft = (EXAMPLES / "demo-draft-overlong.txt").read_text(encoding="utf-8")
    paragraphs = _split_paragraphs(draft)
    segments = []
    for item, paragraph in zip(timeline["segments"], paragraphs):
        segments.append(
            {
                "start_s": float(item["start_s"]),
                "end_s": float(item["end_s"]),
                "narration": paragraph,
                "visual": str(item.get("visual") or ""),
                "label": str(item.get("label") or ""),
            }
        )
    must_keep = "气孔是发酵留下的，不是后来吹进去的"
    return str(timeline.get("title") or ""), segments, "trim", 4.7, must_keep, 0.7
