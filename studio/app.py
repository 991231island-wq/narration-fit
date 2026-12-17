#!/usr/bin/env python3
"""口播对轴改稿 · 本地 Gradio 工作室。

四步向导：准备材料 → 选怎么改 → 改稿 → 对照下载。
在仓库根目录启动：python studio/app.py
监听 0.0.0.0:7860。令牌只读环境变量 MODELSCOPE_API_TOKEN。
"""

from __future__ import annotations

import hashlib
import html
import inspect
import os
import subprocess
import sys
import warnings
from pathlib import Path
from typing import Any

STUDIO_DIR = Path(__file__).resolve().parent
if str(STUDIO_DIR) not in sys.path:
    sys.path.insert(0, str(STUDIO_DIR))

import gradio as gr

from studio_lib.errors import humanize
from studio_lib.materials import (
    MAX_SEGMENTS,
    add_mark,
    apply_slot_text,
    build_job_inputs,
    confirm_segments,
    example_materials,
    format_clock,
    format_seconds,
    marks_from_segments,
    parse_seconds,
    readiness_note,
    remove_mark_at,
    remove_segment,
    segments_ready,
)
from studio_lib.pipeline import (
    InputError,
    RewritesBlocked,
    revalidate,
    stream_pipeline,
)
from studio_lib.present import (
    EMPTY_DIFF,
    FOOTER_HTML,
    HERO_HTML,
    TABLE_HEADERS,
    clamp_wizard_target,
    diff_preview,
    overview_html,
    result_status,
    segment_fields,
    segment_ids,
    status_block,
    steps_html,
    table_rows,
    wizard_caption,
)

THEME_PATH = STUDIO_DIR / "theme.css"

VIDEO_RELABEL_HEAD = """
<script>
(function () {
  const pairs = [
    ["将视频文件拖放到此处以上传", "把视频拖到这里"],
    ["将视频拖放到此处", "把视频拖到这里"],
    ["点击上传", "选择本地视频"],
    ["Click to Upload", "选择本地视频"],
    ["Drop Video Here", "把视频拖到这里"],
    ["- or -", ""],
    ["- 或 -", ""]
  ];
  function relabel() {
    const root = document.getElementById("clip-video");
    if (!root) return;
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    const nodes = [];
    while (walker.nextNode()) nodes.push(walker.currentNode);
    for (const node of nodes) {
      let text = node.textContent;
      for (const pair of pairs) {
        if (text.includes(pair[0])) text = text.split(pair[0]).join(pair[1]);
      }
      const trimmed = text.trim();
      if (trimmed === "or" || trimmed === "-" || trimmed === "或") text = "";
      if (text !== node.textContent) node.textContent = text;
    }
  }
  function start() {
    relabel();
    new MutationObserver(relabel).observe(document.documentElement, {
      childList: true,
      subtree: true,
      characterData: true
    });
  }
  if (document.body) start();
  else document.addEventListener("DOMContentLoaded", start);
})();
</script>
<script>
(function () {
  function clickId(id) {
    var root = document.getElementById(id);
    if (!root) return;
    var btn = root.matches("button") ? root : root.querySelector("button");
    if (btn) btn.click();
  }
  var lastSrc = "";
  function pushDuration() {
    var video = document.querySelector("#clip-video video");
    var src = video ? (video.currentSrc || video.src || "") : "";
    if (src !== lastSrc) {
      lastSrc = src;
      window.__nfSentDuration = null;
    }
    if (!video || !isFinite(video.duration) || video.duration <= 0 || video.duration === Infinity) return;
    var shown = Math.round(video.duration * 100) / 100;
    if (window.__nfSentDuration === shown) return;
    window.__nfSentDuration = shown;
    window.__nfDuration = shown;
    clickId("btn-read-duration");
  }
  function seekVideo(t) {
    var video = document.querySelector("#clip-video video");
    if (!video || !isFinite(video.duration) || !isFinite(t)) return;
    video.pause();
    var ceiling = Math.max(0, video.duration - 0.01);
    try { video.currentTime = Math.min(Math.max(t, 0), ceiling); } catch (err) {}
  }
  function seekTyped() {
    var input = document.querySelector("#mark-time input");
    if (!input) return;
    var t = Number(input.value);
    if (input.value === "" || !isFinite(t)) return;
    seekVideo(t);
  }
  document.addEventListener("click", function (event) {
    var add = event.target.closest && event.target.closest("#btn-add-mark");
    if (add) seekTyped();
  }, true);
  document.addEventListener("keydown", function (event) {
    if (event.key !== "Enter") return;
    var inTime = event.target.closest && event.target.closest("#mark-time");
    if (!inTime) return;
    event.preventDefault();
    seekTyped();
    clickId("btn-add-mark");
  });
  document.addEventListener("click", function (event) {
    var mark = event.target.closest && event.target.closest(".nf-mark");
    if (mark && mark.dataset.index != null && mark.dataset.index !== "") {
      event.preventDefault();
      window.__nfPendingRemove = Number(mark.dataset.index);
      clickId("btn-mark-remove");
      return;
    }
    var bar = event.target.closest && event.target.closest("#nf-mark-bar");
    if (bar && !bar.classList.contains("is-wait")) {
      var duration = Number(bar.dataset.duration);
      if (isFinite(duration) && duration > 0) {
        var rect = bar.getBoundingClientRect();
        if (rect.width) {
          var ratio = (event.clientX - rect.left) / rect.width;
          ratio = Math.min(1, Math.max(0, ratio));
          var t = Math.round(ratio * duration * 100) / 100;
          seekVideo(t);
          window.__nfPendingMark = t;
          clickId("btn-mark-mouse");
        }
      }
      return;
    }
    var block = event.target.closest && event.target.closest(".nf-time-block");
    if (!block) return;
    var start = Number(block.dataset.start);
    var player = document.querySelector("#clip-video video");
    if (!player || !isFinite(start)) return;
    player.pause();
    try { player.currentTime = start; } catch (err) {}
  });
  setInterval(pushDuration, 400);
})();
</script>
"""

EMPTY_OVERVIEW = """
<section class="nf-overview">
  <h2>这次没有对照稿</h2>
  <p>原因在上面。</p>
</section>
""".strip()


def _fresh_state(state: dict | None) -> dict:
    data = dict(state or {})
    data["wizard_step"] = int(data.get("wizard_step") or 1)
    data["max_reached"] = int(data.get("max_reached") or 1)
    data["segments"] = [dict(row) for row in (data.get("segments") or [])]
    marks = []
    for mark in data.get("marks") or []:
        parsed = parse_seconds(mark)
        if parsed is not None:
            marks.append(parsed)
    data["marks"] = marks
    data["title"] = str(data.get("title") or "")
    phase = data.get("phase")
    data["phase"] = phase if phase in {"mark", "write"} else "mark"
    duration = parse_seconds(data.get("duration"))
    data["duration"] = duration if duration else None
    data["notice"] = str(data.get("notice") or "")
    data["mark_note"] = str(data.get("mark_note") or "")
    data["video_path"] = str(data.get("video_path") or "")
    pending = data.get("pending_delete")
    try:
        data["pending_delete"] = int(pending) if pending not in (None, "") else None
    except (TypeError, ValueError):
        data["pending_delete"] = None
    data["active"] = None
    return data


def _button_updates(step: int, max_reached: int):
    updates = []
    for number in (1, 2, 3, 4):
        if number == step:
            updates.append(gr.update(interactive=True, variant="primary"))
        elif number <= max_reached:
            updates.append(gr.update(interactive=True, variant="secondary"))
        else:
            updates.append(gr.update(interactive=False, variant="secondary"))
    return updates


def _panels(step: int):
    return tuple(gr.update(visible=(number == step)) for number in (1, 2, 3, 4))


def view(state: dict, extra: str = "", content: dict | None = None):
    """顶栏、四个面板的显隐，以及可选的结果区更新。"""
    step = int(state.get("wizard_step") or 1)
    max_reached = int(state.get("max_reached") or 1)
    content = content or {}

    def pick(key):
        if key in content:
            return content[key]
        return gr.update()

    return (
        *_button_updates(step, max_reached),
        wizard_caption(step, extra),
        *_panels(step),
        pick("rail"),
        pick("run_status"),
        pick("result_md"),
        pick("overview"),
        pick("table"),
        pick("segment"),
        pick("revised"),
        pick("original"),
        pick("meta"),
        pick("preview"),
        pick("html_file"),
        pick("fit_file"),
        pick("report_file"),
        pick("step1_note"),
        dict(state),
    )


def _result_content(result, lines, *, status: str | None = None, segment_id: str | None = None, phase: str = "done", failed: bool = False, caption: str = ""):
    ids = segment_ids(result.report)
    chosen = segment_id if segment_id in ids else (ids[0] if ids else None)
    revised, original, meta = segment_fields(result.state(), chosen)
    if status is None:
        status = result_status(result.report, lines, source=result.source)
    return {
        "rail": steps_html(phase, segment_id=segment_id or "", failed=failed, caption=caption),
        "run_status": "已结束。",
        "result_md": status,
        "overview": overview_html(result.report, result.source),
        "table": table_rows(result.report),
        "segment": gr.update(choices=ids, value=chosen),
        "revised": revised,
        "original": original,
        "meta": meta,
        "preview": diff_preview(result.html_preview),
        "html_file": result.html_path,
        "fit_file": result.fit_path,
        "report_file": result.report_path,
    }


def _empty_result_content(status: str, *, phase: str, failed: bool, caption: str):
    return {
        "rail": steps_html(phase, failed=failed, caption=caption),
        "run_status": "没有对照。",
        "result_md": status,
        "overview": EMPTY_OVERVIEW,
        "table": [],
        "segment": gr.update(choices=[], value=None),
        "revised": "",
        "original": "",
        "meta": "没有分段。",
        "preview": EMPTY_DIFF,
        "html_file": None,
        "fit_file": None,
        "report_file": None,
    }


def _remember(state: dict, result) -> dict:
    data = result.state()
    data["wizard_step"] = state["wizard_step"]
    data["max_reached"] = state["max_reached"]
    data["segments"] = state.get("segments") or []
    data["marks"] = state.get("marks") or []
    data["duration"] = state.get("duration")
    data["phase"] = state.get("phase") or "mark"
    data["notice"] = state.get("notice") or ""
    data["mark_note"] = state.get("mark_note") or ""
    data["pending_delete"] = state.get("pending_delete")
    data["video_path"] = state.get("video_path") or ""
    data["active"] = state.get("active")
    data["title"] = state.get("title") or ""
    return data


_UNSET = object()


def _video_path(video: Any) -> str | None:
    if not video:
        return None
    if isinstance(video, str):
        return video if os.path.isfile(video) else None
    if isinstance(video, dict):
        for key in ("path", "name", "video"):
            found = _video_path(video.get(key))
            if found:
                return found
    name = getattr(video, "name", None)
    if isinstance(name, str) and os.path.isfile(name):
        return name
    return None


def probe_duration(path: str) -> float | None:
    try:
        output = subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                path,
            ],
            stderr=subprocess.DEVNULL,
            timeout=8,
            text=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_seconds(output.strip())


def _duration_html(state: dict) -> str:
    duration = state.get("duration")
    if not duration:
        base = '<p class="nf-hint">上传视频后，这里会显示视频长度。结尾用视频自己的结束时间。</p>'
    else:
        base = (
            f'<p class="nf-hint">视频长度 {html.escape(format_clock(duration))}。'
            "每个点都是从这里切开，结尾不用再点。</p>"
        )
    note = str(state.get("mark_note") or "").strip()
    if note and state.get("phase") != "write":
        base += f'<p class="nf-mark-note">{html.escape(note)}</p>'
    return base


def _raised_marks(marks: list[float], duration: float) -> list[bool]:
    """靠得很近的时间上下错开，避免叠在一起。"""
    raised = [False] * len(marks)
    if duration <= 0:
        return raised
    gap = max(float(duration) * 0.08, 0.4)
    for index in range(1, len(marks)):
        if float(marks[index]) - float(marks[index - 1]) < gap:
            raised[index] = not raised[index - 1]
    return raised


def _timeline_html(duration: float | None, marks: list[float]) -> str:
    if not duration:
        return '<div class="nf-mark-bar is-wait" id="nf-mark-bar"><span>先上传视频，等读到长度</span></div>'
    flags = _raised_marks(marks, float(duration))
    ticks = []
    for index, mark in enumerate(marks):
        percent = max(0.0, min(100.0, 100.0 * float(mark) / float(duration)))
        clock = html.escape(format_clock(mark))
        raised = " is-raised" if flags[index] else ""
        ticks.append(
            f'<button type="button" class="nf-mark{raised}" style="left:{percent:.4f}%" '
            f'data-index="{index}" aria-label="去掉 {clock}">'
            f'<span class="nf-mark-time">{clock}</span>'
            f'<span class="nf-mark-tick"></span></button>'
        )
    return (
        f'<div class="nf-mark-bar" id="nf-mark-bar" data-duration="{float(duration):.4f}" '
        'role="presentation" aria-label="时间轴。点空白处添加标记，点已有标记去掉它。">'
        + "".join(ticks)
        + "</div>"
    )


def _block_html(index: int, row: dict) -> str:
    start = format_seconds(row["start_s"])
    end = format_seconds(row["end_s"])
    return (
        f'<div class="nf-time-block" data-start="{float(row["start_s"])}">'
        f'<span class="nf-time-index">第 {index + 1} 段</span>'
        f'<strong class="nf-time-range">{html.escape(start)} 秒 → {html.escape(end)} 秒</strong>'
        "</div>"
    )


def _notice_html(notice: str) -> str:
    if not notice:
        return ""
    return f'<div class="nf-keep-note">{html.escape(notice)}</div>'


def _next_update(state: dict):
    ready = (
        state.get("phase") == "write"
        and bool(state.get("segments"))
        and state.get("pending_delete") is None
    )
    return gr.update(interactive=bool(ready))


def materials_updates(state: dict):
    writing = state.get("phase") == "write"
    segments = list(state.get("segments") or []) if writing else []
    pending = state.get("pending_delete") if writing else None
    if pending is not None and (pending < 0 or pending >= len(state.get("segments") or [])):
        pending = None
    notice = _notice_html(state.get("notice") or "") if writing else ""
    confirm_copy = f"确定删掉第 {pending + 1} 段？这段文案会一起去掉。" if pending is not None else ""
    updates = [
        gr.update(value=_timeline_html(state.get("duration"), state.get("marks") or []), visible=not writing),
        gr.update(value=_duration_html(state), visible=not writing),
        gr.update(visible=not writing),
        gr.update(visible=writing),
        gr.update(value=notice, visible=bool(notice)),
        gr.update(visible=pending is not None),
        gr.update(value=confirm_copy, visible=pending is not None),
        gr.update(visible=pending is not None),
        gr.update(visible=pending is not None),
    ]
    for index in range(MAX_SEGMENTS):
        if index < len(segments):
            row = segments[index]
            updates.extend(
                [
                    gr.update(visible=True),
                    gr.update(value=_block_html(index, row)),
                    gr.update(value=row.get("narration") or ""),
                    gr.update(value=row.get("visual") or ""),
                    gr.update(visible=True),
                ]
            )
        else:
            updates.extend(
                [
                    gr.update(visible=False),
                    gr.update(value=""),
                    gr.update(value=""),
                    gr.update(value=""),
                    gr.update(visible=False),
                ]
            )
    updates.append(_next_update(state))
    return tuple(updates)


_AXIS_NOTE_PREFIXES = (
    "已在",
    "已去掉",
    "开头",
    "结尾",
    "这个点",
    "时间点",
    "还没读到",
    "点太多",
    "可以改点",
)


def full_step1(state: dict, note: str = ""):
    """打点结果写在时间轴下面。分段之后的状态仍写在这一步最底下。"""
    on_axis = state.get("phase") != "write" and note.startswith(_AXIS_NOTE_PREFIXES)
    if on_axis:
        state["mark_note"] = note
        status = ""
    else:
        if state.get("phase") == "write":
            state["mark_note"] = ""
        status = "" if note.startswith("视频长度") else note
    return (*materials_updates(state), *view(state, content={"step1_note": status}))


def _noop_full():
    return tuple(gr.update() for _ in full_step1(_fresh_state({}), ""))


def _apply_slots(state: dict, slots: tuple) -> dict:
    if not slots or state.get("phase") != "write":
        return state
    if len(slots) < MAX_SEGMENTS:
        return state
    narrations = list(slots[:MAX_SEGMENTS])
    visuals = list(slots[MAX_SEGMENTS : MAX_SEGMENTS * 2])
    state["segments"] = apply_slot_text(state["segments"], narrations, visuals)
    return state


def _titled(state: dict, title: Any) -> dict:
    state["title"] = (title or "").strip()
    return state


def go_step(target: int, state, title=_UNSET, *slots):
    state = _fresh_state(state)
    if title is not _UNSET:
        _titled(state, title)
    _apply_slots(state, slots)
    dest = clamp_wizard_target(target, state["max_reached"])
    extra = ""
    if dest is None:
        extra = "还没解锁。"
    else:
        state["wizard_step"] = dest
    return view(state, extra=extra)


def go_back(state):
    state = _fresh_state(state)
    state["wizard_step"] = 1
    return view(state)


def go_next(state, title, *slots):
    state = _titled(_fresh_state(state), title)
    state["pending_delete"] = None
    _apply_slots(state, slots)
    if state.get("phase") != "write" or not state["segments"]:
        state["wizard_step"] = 1
        return full_step1(state, "还没有分段。")
    if not segments_ready(state["segments"]):
        state["wizard_step"] = 1
        return full_step1(state, readiness_note(state["segments"]))
    state["wizard_step"] = 2
    state["max_reached"] = max(state["max_reached"], 2)
    return full_step1(state, "口播已记下。")


def load_demo(state):
    title, segments, strategy, cps, must_keep, ratio = example_materials()
    state = _fresh_state(state)
    state["wizard_step"] = 1
    state["max_reached"] = 1
    state["segments"] = segments
    state["phase"] = "write"
    state["title"] = title
    state["duration"] = float(segments[-1]["end_s"]) if segments else None
    state["marks"] = marks_from_segments(segments, state["duration"])
    state["notice"] = ""
    state["pending_delete"] = None
    state["video_path"] = ""
    note = "示例已填好，4 段口播。"
    return (
        gr.update(value=None),
        None,
        title,
        strategy,
        cps,
        must_keep,
        ratio,
        *full_step1(state, note),
    )


def run_job(
    state,
    title,
    strategy,
    chars_per_sec,
    must_keep,
    expand_short_ratio,
):
    state = _fresh_state(state)
    state["title"] = (title or "").strip()
    lines: list[str] = []
    phase = "align"
    segment_id = ""
    if not segments_ready(state["segments"]):
        state["wizard_step"] = 1
        yield view(
            state,
            content={"step1_note": readiness_note(state["segments"])},
        )
        return
    timeline, draft = build_job_inputs(state["title"], state["segments"])

    state["wizard_step"] = 3
    state["max_reached"] = 3
    lines.append("开始改稿。")
    yield view(
        state,
        content={
            "rail": steps_html("align", caption="进行中"),
            "run_status": status_block(
                title="正在处理",
                lead="",
                lines=lines,
            ),
        },
    )

    try:
        for event in stream_pipeline(
            timeline_text=timeline,
            draft_text=draft,
            strategy=strategy,
            chars_per_sec=chars_per_sec,
            must_keep_text=must_keep or "",
            expand_short_ratio=expand_short_ratio,
        ):
            if event.phase != "done":
                phase = event.phase
            if event.segment_id:
                segment_id = event.segment_id
            if event.message:
                lines.append(event.message)
            if event.result is not None:
                state["wizard_step"] = 4
                state["max_reached"] = 4
                stored = _remember(state, event.result)
                yield view(
                    stored,
                    content=_result_content(
                        event.result,
                        lines,
                        segment_id=segment_id,
                        phase="done",
                        caption="改稿结束。",
                    ),
                )
                return
            state["wizard_step"] = 3
            state["max_reached"] = 3
            yield view(
                state,
                content={
                    "rail": steps_html(phase, segment_id=segment_id, caption="进行中"),
                    "run_status": status_block(
                        title="正在处理",
                        lead="",
                        lines=lines,
                    ),
                },
            )
    except RewritesBlocked as blocked:
        info = humanize(blocked.cause)
        state["wizard_step"] = 4
        state["max_reached"] = 4
        stored = _remember(state, blocked.result)
        status = info.markdown() + "\n\n下面是**对齐之后、还没改写**的校验。字数已经由脚本算过。"
        yield view(
            stored,
            content=_result_content(
                blocked.result,
                lines,
                status=status,
                segment_id=segment_id,
                phase="rewrite",
                failed=True,
                caption="",
            ),
        )
    except Exception as exc:  # noqa: BLE001 — 页面只显示人话
        info = humanize(exc)
        state["wizard_step"] = 4
        state["max_reached"] = 4
        yield view(
            state,
            content=_empty_result_content(
                info.markdown(),
                phase=phase,
                failed=True,
                caption="这一步停住了。",
            ),
        )


def recheck(scope, state, segment_id, revised, strategy, chars_per_sec, must_keep, expand_short_ratio):
    state = _fresh_state(state)
    state["wizard_step"] = 4
    state["max_reached"] = max(state["max_reached"], 4)
    try:
        if not state.get("fit"):
            raise InputError("还没有可重验的稿。请先走完「开始改稿」。")
        result = revalidate(
            timeline=state.get("timeline") or {},
            fit=state.get("fit") or {},
            segment_id=segment_id or None,
            revised=revised,
            strategy=strategy,
            chars_per_sec=chars_per_sec,
            must_keep_text=must_keep or "",
            expand_short_ratio=expand_short_ratio,
            scope=scope,
        )
    except Exception as exc:  # noqa: BLE001
        info = humanize(exc)
        return view(state, content={"result_md": info.markdown()})
    if scope == "one":
        line = f"已重算 {segment_id}。"
    elif segment_id:
        line = f"已重算全部段落（写入了 {segment_id}）。"
    else:
        line = "已重算全部段落。"
    status = result_status(
        result.report,
        [line],
        source="recheck",
        headline="重验完成" if result.ok else "重验未通过",
    )
    stored = _remember(state, result)
    return view(
        stored,
        content=_result_content(
            result,
            [line],
            status=status,
            segment_id=segment_id or "",
            phase="done",
            caption="",
        ),
    )


def on_pick(segment_id, state):
    revised, original, meta = segment_fields(state if isinstance(state, dict) else None, segment_id)
    return revised, original, meta


MOUSE_MARK_JS = """
(moment, state) => {
  const value = window.__nfPendingMark;
  window.__nfPendingMark = null;
  return [value, state];
}
"""

REMOVE_MARK_JS = """
(index, state) => {
  const value = window.__nfPendingRemove;
  window.__nfPendingRemove = null;
  return [value, state];
}
"""

DURATION_JS = """
(value, state) => [window.__nfDuration, state]
"""

_CLOSE_MARK = 0.05


def on_add_mark(moment, state):
    state = _fresh_state(state)
    marks, message = add_mark(state.get("marks"), moment, state.get("duration"))
    state["marks"] = marks
    return full_step1(state, message)


def on_remove_mark(choice, state):
    state = _fresh_state(state)
    marks, message = remove_mark_at(state.get("marks"), choice)
    state["marks"] = marks
    return full_step1(state, message)


def on_confirm(state, title):
    state = _titled(_fresh_state(state), title)
    state["pending_delete"] = None
    if not state.get("duration"):
        return full_step1(state, "还没读到视频长度。请先上传视频，等画面出来再确定。")
    segments, notice = confirm_segments(state.get("marks"), state["duration"], state.get("segments"))
    if len(segments) > MAX_SEGMENTS:
        return full_step1(state, f"一次最多 {MAX_SEGMENTS} 段。先去掉几个点。")
    state["segments"] = segments
    state["notice"] = notice
    state["phase"] = "write"
    if not state.get("marks"):
        note = (
            f"没有切开。这一整段是 0 秒 → {format_seconds(state['duration'])} 秒。"
            "在右边写口播。"
        )
    else:
        note = f"已分成 {len(segments)} 段。左边是时间，右边写口播。"
    if notice:
        note += "被并掉的字还留在上面，没有删掉。"
    return full_step1(state, note)


def on_back_to_marks(state, title, *slots):
    state = _titled(_fresh_state(state), title)
    _apply_slots(state, slots)
    state["phase"] = "mark"
    state["pending_delete"] = None
    return full_step1(state, "可以改点。改完再按一次「确定分段」。已经写的字会跟着原来的段。")


def on_ask_delete(index, state, title, *slots):
    state = _titled(_fresh_state(state), title)
    _apply_slots(state, slots)
    if state.get("phase") != "write" or index < 0 or index >= len(state["segments"]):
        state["pending_delete"] = None
        return full_step1(state, "先选定要删的一段。")
    state["pending_delete"] = index
    return full_step1(state, f"确定删掉第 {index + 1} 段？这段文案会一起去掉。")


def on_cancel_delete(state):
    state = _fresh_state(state)
    state["pending_delete"] = None
    return full_step1(state, "没有删。")


def on_do_delete(state, title, *slots):
    state = _titled(_fresh_state(state), title)
    _apply_slots(state, slots)
    index = state.get("pending_delete")
    state["pending_delete"] = None
    segments, message = remove_segment(state.get("segments"), index)
    state["segments"] = segments
    if not segments:
        state["phase"] = "mark"
        state["notice"] = ""
    return full_step1(state, message)


def on_video(video, state):
    path = _video_path(video)
    if not path:
        return _noop_full()
    state = _fresh_state(state)
    if path != state.get("video_path"):
        state["video_path"] = path
        state["segments"] = []
        state["marks"] = []
        state["notice"] = ""
        state["phase"] = "mark"
        state["pending_delete"] = None
        state["wizard_step"] = 1
        state["max_reached"] = 1
        state["duration"] = None
    duration = probe_duration(path)
    if duration:
        state["duration"] = duration
        state["marks"] = [mark for mark in state["marks"] if _CLOSE_MARK < mark < duration - _CLOSE_MARK]
        note = f"视频长度 {format_clock(duration)}。可以打点，也可以直接确定分段。"
    else:
        note = "视频已上传。等读到长度后就可以打点。"
    return full_step1(state, note)


def on_browser_duration(value, state):
    state = _fresh_state(state)
    duration = parse_seconds(value)
    if duration is None or duration <= 0:
        return _noop_full()
    old = state.get("duration")
    if old is not None and abs(float(old) - duration) < 0.2:
        return _noop_full()
    state["duration"] = duration
    state["marks"] = [mark for mark in state["marks"] if _CLOSE_MARK < mark < duration - _CLOSE_MARK]
    if old is not None and state.get("phase") == "write":
        state["phase"] = "mark"
        note = "视频长度变了。请重新确定分段。已经写过的字还在。"
    else:
        note = f"视频长度 {format_clock(duration)}。可以打点，也可以直接确定分段。"
    return full_step1(state, note)


def on_table_select(evt: gr.SelectData, state):
    if not isinstance(state, dict):
        return gr.update(), gr.update(), gr.update(), gr.update()
    ids = segment_ids(state.get("report"))
    index = evt.index[0] if isinstance(evt.index, (list, tuple)) else evt.index
    try:
        row = int(index)
    except (TypeError, ValueError):
        return gr.update(), gr.update(), gr.update(), gr.update()
    if row < 0 or row >= len(ids):
        return gr.update(), gr.update(), gr.update(), gr.update()
    revised, original, meta = segment_fields(state, ids[row])
    return ids[row], revised, original, meta


def build_theme() -> gr.Theme:
    """Gradio 主题引擎不吃 CSS 变量，这里只镜像 theme.css 里的 --ck-*。"""
    return gr.themes.Soft(
        primary_hue="purple",
        secondary_hue="purple",
        neutral_hue="slate",
        font=["PingFang SC", "Hiragino Sans GB", "Noto Sans SC", "Source Han Sans SC", "Microsoft YaHei", "Segoe UI", "sans-serif"],
    ).set(
        body_background_fill="#f7f7f9",
        body_background_fill_dark="#14131c",
        block_background_fill="#ffffff",
        block_background_fill_dark="#1e1c28",
        block_border_color="#e4e0ee",
        block_border_color_dark="#3a3550",
        block_label_text_color="#69647b",
        block_label_text_color_dark="#b9b3c9",
        block_label_background_fill="transparent",
        block_label_background_fill_dark="transparent",
        block_label_border_width="0px",
        block_label_border_width_dark="0px",
        block_title_text_color="#25233a",
        block_title_text_color_dark="#f3f1f8",
        block_title_background_fill="transparent",
        block_title_background_fill_dark="transparent",
        block_title_border_width="0px",
        block_title_border_width_dark="0px",
        body_text_color="#25233a",
        body_text_color_dark="#f3f1f8",
        body_text_color_subdued="#69647b",
        body_text_color_subdued_dark="#b9b3c9",
        background_fill_primary="#ffffff",
        background_fill_primary_dark="#1e1c28",
        background_fill_secondary="#faf9fd",
        background_fill_secondary_dark="#18171f",
        border_color_primary="#e4e0ee",
        border_color_primary_dark="#3a3550",
        button_primary_background_fill="#7656ed",
        button_primary_background_fill_dark="#7656ed",
        button_primary_background_fill_hover="#7c6cff",
        button_primary_background_fill_hover_dark="#7c6cff",
        button_primary_text_color="#ffffff",
        button_primary_text_color_dark="#ffffff",
        button_secondary_background_fill="#ffffff",
        button_secondary_background_fill_dark="#1e1c28",
        button_secondary_background_fill_hover="#f8f7ff",
        button_secondary_background_fill_hover_dark="#262333",
        button_secondary_text_color="#7656ed",
        button_secondary_text_color_dark="#c4b8ff",
        button_secondary_border_color="#d9d3f2",
        button_secondary_border_color_dark="#3a3550",
        input_background_fill="#ffffff",
        input_background_fill_dark="#1e1c28",
        input_border_color="#e4e0ee",
        input_border_color_dark="#3a3550",
        shadow_drop="0 8px 26px rgba(50, 40, 90, 0.05)",
        shadow_drop_lg="0 12px 36px rgba(69, 53, 120, 0.08)",
        block_radius="20px",
        button_large_radius="12px",
        button_small_radius="10px",
    )


def _bind_appearance(demo: gr.Blocks, theme: gr.Theme, css: str) -> None:
    """Gradio 5 在构造 Blocks 时收 theme/css，并因此报警。
    构造后再挂上，页面效果相同，且不走即将删除的参数。
    Gradio 6 则在 launch() 接收 theme/css。
    """
    demo.theme = theme
    demo.theme_css = theme._get_theme_css()
    demo.stylesheets = theme._stylesheets
    hasher = hashlib.sha256()
    hasher.update(demo.theme_css.encode("utf-8"))
    demo.theme_hash = hasher.hexdigest()
    demo.css = css


def build_ui() -> gr.Blocks:
    css = THEME_PATH.read_text(encoding="utf-8")
    demo = gr.Blocks(
        title="口播对轴改稿",
        analytics_enabled=False,
        fill_height=False,
        head=VIDEO_RELABEL_HEAD,
    )
    _bind_appearance(demo, build_theme(), css)
    with demo:
        gr.HTML(HERO_HTML, padding=False, elem_id="hero")
        with gr.Row(elem_classes=["nf-wizard"]):
            nav1 = gr.Button("1  准备材料", variant="primary", elem_id="nav-1")
            nav2 = gr.Button("2  选怎么改", variant="secondary", interactive=False, elem_id="nav-2")
            nav3 = gr.Button("3  改稿", variant="secondary", interactive=False, elem_id="nav-3")
            nav4 = gr.Button("4  对照下载", variant="secondary", interactive=False, elem_id="nav-4")
        hint = gr.Markdown(wizard_caption(1), elem_id="wizard-hint")

        with gr.Group(visible=True, elem_id="step-1", elem_classes=["nf-step-panel"]) as panel1:
            gr.HTML(
                '<div class="nf-step-head"><p class="nf-step-index">STEP 01</p><h2 class="nf-section">准备材料</h2></div>',
                padding=False,
            )
            title_box = gr.Textbox(label="这条口播叫什么", placeholder="例如：馒头为什么会胀起来")
            clip = gr.Video(
                label="视频",
                sources=["upload"],
                interactive=True,
                height=320,
                elem_id="clip-video",
            )
            timeline_html = gr.HTML(
                _timeline_html(None, []),
                padding=False,
                elem_id="nf-timeline",
            )
            duration_md = gr.HTML(
                _duration_html(_fresh_state({})),
                padding=False,
                elem_id="nf-duration",
            )
            with gr.Group(visible=True, elem_classes=["nf-zone", "nf-mark-zone"]) as mark_zone:
                with gr.Row(elem_classes=["nf-mark-add"]):
                    with gr.Row(elem_classes=["nf-seconds"]):
                        mark_time = gr.Number(
                            value=None,
                            label="时间点",
                            show_label=False,
                            elem_id="mark-time",
                            precision=2,
                            minimum=0,
                            scale=0,
                            min_width=140,
                        )
                        gr.HTML(
                            '<span class="nf-unit">秒</span>',
                            padding=False,
                            elem_classes=["nf-unit-wrap"],
                        )
                    btn_typed = gr.Button(
                        "添加标记",
                        variant="secondary",
                        elem_id="btn-add-mark",
                        scale=0,
                    )
                btn_confirm = gr.Button("确定分段", variant="primary")
            with gr.Group(visible=False, elem_classes=["nf-zone"]) as write_zone:
                gr.HTML('<h2 class="nf-section nf-subhead">分段和口播</h2>', padding=False)
                gr.HTML(
                    '<p class="nf-hint">左边是这一段从哪到哪，右边直接写要念的话。时间先锁着。要改点，按「返回改点」，改完再确定一次。点左边的时间，画面会跳到这段开头。</p>',
                    padding=False,
                )
                notice_html = gr.HTML("", padding=False, visible=False)
                with gr.Row(visible=False) as confirm_row:
                    confirm_text = gr.Markdown("", visible=False)
                    btn_delete_yes = gr.Button("确定删掉", variant="primary", visible=False)
                    btn_delete_no = gr.Button("取消", variant="secondary", visible=False)
                seg_rows = []
                seg_blocks = []
                seg_narrations = []
                seg_visuals = []
                seg_deletes = []
                for _index in range(MAX_SEGMENTS):
                    with gr.Row(visible=False, elem_classes=["nf-seg-row"]) as seg_row:
                        with gr.Column(scale=1, min_width=148):
                            seg_block = gr.HTML(padding=False)
                        with gr.Column(scale=5, min_width=220):
                            seg_narration = gr.Textbox(
                                label="这一段的口播",
                                lines=3,
                                placeholder="这一段要念的话",
                            )
                            seg_visual = gr.Textbox(
                                label="画面里有什么（可选）",
                                lines=1,
                                placeholder="不写也能继续",
                            )
                        seg_delete = gr.Button("删掉这一段", variant="secondary", scale=0)
                    seg_rows.append(seg_row)
                    seg_blocks.append(seg_block)
                    seg_narrations.append(seg_narration)
                    seg_visuals.append(seg_visual)
                    seg_deletes.append(seg_delete)
                btn_back_marks = gr.Button("返回改点", variant="secondary")
            gr.HTML(
                '<p class="nf-how">先上传视频。在时间轴空处用鼠标打点，或填秒数后按「添加标记」。每个点都是从这里切开，结尾用视频自己的结束时间。然后按「确定分段」。</p>',
                padding=False,
            )
            with gr.Row(elem_classes=["nf-actions"]):
                btn_next = gr.Button("下一步", variant="primary", interactive=False)
            step1_note = gr.Markdown("还没有分段。")
            duration_box = gr.Number(value=None, elem_id="video-duration", precision=2)
            remove_index = gr.Number(value=None, elem_id="mark-remove-index", precision=0)
            btn_mouse = gr.Button("鼠标标记", elem_id="btn-mark-mouse")
            btn_remove = gr.Button("去掉标记", elem_id="btn-mark-remove")
            btn_read_duration = gr.Button("读取长度", elem_id="btn-read-duration")

        with gr.Group(visible=False, elem_id="step-2", elem_classes=["nf-step-panel"]) as panel2:
            gr.HTML(
                '<div class="nf-step-head"><p class="nf-step-index">STEP 02</p><h2 class="nf-section">选怎么改</h2></div>',
                padding=False,
            )
            with gr.Group(elem_classes=["nf-zone"]):
                strategy = gr.Radio(
                    choices=["trim", "keep_faster", "expand"],
                    value="trim",
                    label="策略",
                )
                chars_per_sec = gr.Number(
                    value=4.7,
                    label="语速（字／秒）",
                    minimum=0.1,
                    maximum=6.0,
                    step=0.1,
                )
                must_keep = gr.Textbox(
                    label="必留句",
                    lines=3,
                    placeholder="每行一句，可选",
                )
                expand_short_ratio = gr.Number(
                    value=0.7,
                    label="expand 偏短阈值",
                    minimum=0.1,
                    maximum=1.0,
                    step=0.05,
                )
            with gr.Row(elem_classes=["nf-actions"]):
                btn_back = gr.Button("上一步", variant="secondary")
                btn_run = gr.Button("开始改稿", variant="primary")

        with gr.Group(visible=False, elem_id="step-3", elem_classes=["nf-step-panel"]) as panel3:
            gr.HTML(
                '<div class="nf-step-head"><p class="nf-step-index">STEP 03</p><h2 class="nf-section">改稿</h2></div>',
                padding=False,
            )
            rail = gr.HTML(steps_html("idle", caption=""), padding=False, elem_id="steps")
            run_status = gr.Markdown("", elem_id="run-status")

        with gr.Group(visible=False, elem_id="step-4", elem_classes=["nf-step-panel"]) as panel4:
            gr.HTML(
                '<div class="nf-step-head"><p class="nf-step-index">STEP 04</p><h2 class="nf-section">对照下载</h2></div>',
                padding=False,
            )
            result_md = gr.Markdown("")
            overview = gr.HTML(EMPTY_OVERVIEW, padding=False, elem_id="overview")
            table = gr.Dataframe(
                value=[],
                headers=TABLE_HEADERS,
                datatype=["str", "str", "str", "number", "number", "number", "str", "str"],
                interactive=False,
                wrap=True,
                show_label=False,
                max_height=280,
                elem_id="segment-table",
            )
            with gr.Group(elem_classes=["nf-zone", "nf-editor"]):
                gr.HTML('<h2 class="nf-section nf-subhead">改一段，立刻重验</h2>', padding=False)
                segment = gr.Dropdown(choices=[], label="选择段落", interactive=True)
                meta = gr.Markdown("选一段。")
                with gr.Row():
                    original = gr.Textbox(label="原文", lines=5, interactive=False)
                    revised = gr.Textbox(label="改后", lines=5)
                with gr.Row():
                    btn_one = gr.Button("重验此段", variant="primary")
                    btn_all = gr.Button("重验全部", variant="secondary")
            gr.HTML('<h2 class="nf-section nf-subhead">对照预览</h2>', padding=False)
            preview = gr.HTML(EMPTY_DIFF, padding=False, elem_id="diff-preview")
            with gr.Row():
                out_html = gr.File(label="下载 diff.html", interactive=False)
                out_fit = gr.File(label="下载 fit.json", interactive=False)
                out_report = gr.File(label="下载 validation-report.md", interactive=False)
            with gr.Row():
                btn_again_materials = gr.Button("再改一次：改材料", variant="secondary")
                btn_again_strategy = gr.Button("再改一次：选怎么改", variant="primary")

        session = gr.State(
            {
                "wizard_step": 1,
                "max_reached": 1,
                "segments": [],
                "marks": [],
                "duration": None,
                "phase": "mark",
                "notice": "",
                "mark_note": "",
                "pending_delete": None,
                "video_path": "",
                "active": None,
                "title": "",
            }
        )
        gr.HTML(FOOTER_HTML, padding=False)

        outputs = [
            nav1,
            nav2,
            nav3,
            nav4,
            hint,
            panel1,
            panel2,
            panel3,
            panel4,
            rail,
            run_status,
            result_md,
            overview,
            table,
            segment,
            revised,
            original,
            meta,
            preview,
            out_html,
            out_fit,
            out_report,
            step1_note,
            session,
        ]
        settings_inputs = [strategy, chars_per_sec, must_keep, expand_short_ratio]
        material_outputs = [
            timeline_html,
            duration_md,
            mark_zone,
            write_zone,
            notice_html,
            confirm_row,
            confirm_text,
            btn_delete_yes,
            btn_delete_no,
        ]
        for index in range(MAX_SEGMENTS):
            material_outputs.extend(
                [seg_rows[index], seg_blocks[index], seg_narrations[index], seg_visuals[index], seg_deletes[index]]
            )
        material_outputs.append(btn_next)
        slot_inputs = [*seg_narrations, *seg_visuals]
        step_inputs = [session, title_box, *slot_inputs]
        full_outputs = [*material_outputs, *outputs]

        def _nav(target):
            def _go(state, title, *slots):
                return go_step(target, state, title, *slots)

            return _go

        nav1.click(_nav(1), inputs=step_inputs, outputs=outputs, show_progress="hidden")
        nav2.click(_nav(2), inputs=step_inputs, outputs=outputs, show_progress="hidden")
        nav3.click(_nav(3), inputs=step_inputs, outputs=outputs, show_progress="hidden")
        nav4.click(_nav(4), inputs=step_inputs, outputs=outputs, show_progress="hidden")
        btn_back.click(go_back, inputs=[session], outputs=outputs, show_progress="hidden")
        btn_next.click(go_next, inputs=step_inputs, outputs=full_outputs, show_progress="hidden")
        btn_again_materials.click(_nav(1), inputs=step_inputs, outputs=outputs, show_progress="hidden")
        btn_again_strategy.click(_nav(2), inputs=step_inputs, outputs=outputs, show_progress="hidden")

        btn_typed.click(on_add_mark, inputs=[mark_time, session], outputs=full_outputs, show_progress="hidden")
        btn_mouse.click(
            on_add_mark,
            inputs=[mark_time, session],
            outputs=full_outputs,
            js=MOUSE_MARK_JS,
            show_progress="hidden",
        )
        btn_remove.click(
            on_remove_mark,
            inputs=[remove_index, session],
            outputs=full_outputs,
            js=REMOVE_MARK_JS,
            show_progress="hidden",
        )
        btn_confirm.click(on_confirm, inputs=[session, title_box], outputs=full_outputs, show_progress="hidden")
        btn_back_marks.click(on_back_to_marks, inputs=step_inputs, outputs=full_outputs, show_progress="hidden")
        btn_delete_yes.click(on_do_delete, inputs=step_inputs, outputs=full_outputs, show_progress="hidden")
        btn_delete_no.click(on_cancel_delete, inputs=[session], outputs=full_outputs, show_progress="hidden")
        for index, button in enumerate(seg_deletes):
            def _ask(state, title, *slots, chosen=index):
                return on_ask_delete(chosen, state, title, *slots)

            button.click(_ask, inputs=step_inputs, outputs=full_outputs, show_progress="hidden")
        clip.change(on_video, inputs=[clip, session], outputs=full_outputs, show_progress="hidden")
        btn_read_duration.click(
            on_browser_duration,
            inputs=[duration_box, session],
            outputs=full_outputs,
            js=DURATION_JS,
            show_progress="hidden",
        )

        btn_run.click(
            run_job,
            inputs=[session, title_box, *settings_inputs],
            outputs=outputs,
            show_progress="hidden",
            concurrency_limit=1,
        )
        btn_one.click(
            lambda *args: recheck("one", *args),
            inputs=[session, segment, revised, *settings_inputs],
            outputs=outputs,
            show_progress="hidden",
        )
        btn_all.click(
            lambda *args: recheck("all", *args),
            inputs=[session, segment, revised, *settings_inputs],
            outputs=outputs,
            show_progress="hidden",
        )
        segment.change(on_pick, inputs=[segment, session], outputs=[revised, original, meta], show_progress="hidden")
        table.select(on_table_select, inputs=[session], outputs=[segment, revised, original, meta], show_progress="hidden")
    return demo


def main() -> None:
    demo = build_ui()
    demo.queue()
    launch_kwargs: dict[str, Any] = {
        "server_name": "0.0.0.0",
        "server_port": 7860,
        "share": False,
        "show_error": False,
        "inbrowser": False,
        "quiet": False,
    }
    params = inspect.signature(demo.launch).parameters
    if "theme" in params and "css" in params:
        launch_kwargs["theme"] = demo.theme
        launch_kwargs["css"] = demo.css
    if "footer_links" in params:
        # 等价于旧的 show_api=False：留 Gradio 与设置，不展示 API 文档。
        launch_kwargs["footer_links"] = ["gradio", "settings"]
    else:
        launch_kwargs["show_api"] = False
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            message=r"The 'show_api' parameter in launch\(\) will be removed",
            category=DeprecationWarning,
        )
        demo.launch(**launch_kwargs)


if __name__ == "__main__":
    main()
