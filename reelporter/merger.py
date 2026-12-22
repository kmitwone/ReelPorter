"""Merge multiple downloaded videos into one MP4 using FFmpeg."""
from __future__ import annotations

import json
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from .engine import probe_media


class MergeCancelled(Exception):
    pass


def _ffmpeg() -> str:
    exe = shutil.which("ffmpeg")
    if not exe:
        raise RuntimeError("未找到 FFmpeg，请先安装并确保 ffmpeg 在 PATH 中。")
    return exe


def _run_ffmpeg(
    cmd: list[str],
    total_duration: float,
    progress_cb: Callable[[float, str], None] | None,
    cancel_event,
    stage_text: str,
) -> tuple[int, list[str]]:
    creationflags = 0
    if hasattr(subprocess, "CREATE_NO_WINDOW"):
        creationflags = subprocess.CREATE_NO_WINDOW
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="ignore",
        bufsize=1,
        creationflags=creationflags,
    )
    tail: list[str] = []
    last_emit = 0.0
    try:
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.strip()
            if not line:
                continue
            if line.startswith(("out_time_us=", "out_time_ms=")):
                try:
                    seconds = int(line.split("=", 1)[1]) / 1_000_000
                except ValueError:
                    seconds = 0
                if total_duration > 0 and seconds > 0 and progress_cb:
                    now = time.time()
                    if now - last_emit >= 0.25:
                        progress_cb(min(0.995, seconds / total_duration), stage_text)
                        last_emit = now
            elif line.startswith("progress="):
                if line.endswith("end") and progress_cb:
                    progress_cb(0.999, stage_text)
            elif not line.startswith(("frame=", "fps=", "stream_", "bitrate=", "total_size=", "out_time=", "dup_frames=", "drop_frames=", "speed=")):
                tail.append(line)
                tail = tail[-14:]
            if cancel_event is not None and cancel_event.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                raise MergeCancelled()
        proc.wait()
    except MergeCancelled:
        raise
    except Exception:
        proc.kill()
        raise
    return proc.returncode, tail


def _output_ok(path: Path, expected_duration: float) -> bool:
    if not path.exists() or path.stat().st_size < 1024:
        return False
    meta = probe_media(path)
    if meta.get("has_video") is False:
        return False
    duration = meta.get("duration")
    if expected_duration > 0 and duration and duration < expected_duration * 0.65:
        return False
    return True


def _same_streams(metas: list[dict[str, Any]]) -> bool:
    if len(metas) < 2:
        return False
    video_sigs = set()
    audio_sigs = set()
    for meta in metas:
        if not meta.get("has_video"):
            return False
        video_sigs.add(
            (
                meta.get("video_codec"),
                meta.get("width"),
                meta.get("height"),
            )
        )
        audio_sigs.add((meta.get("has_audio"), meta.get("audio_codec")))
    # We probe only the essentials; try stream-copy first and verify output before accepting it.
    return len(video_sigs) == 1 and len(audio_sigs) == 1


def _concat_copy(paths: list[Path], output: Path, work_dir: Path, total_duration: float, progress_cb, cancel_event) -> bool:
    list_path = work_dir / "concat_list.txt"
    lines = []
    for path in paths:
        quoted = path.resolve().as_posix().replace("'", "'\\''")
        lines.append(f"file '{quoted}'")
    list_path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    if output.exists():
        output.unlink(missing_ok=True)
    cmd = [
        _ffmpeg(),
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(list_path),
        "-map",
        "0:v:0",
        "-map",
        "0:a?",
        "-c",
        "copy",
        "-movflags",
        "+faststart",
        "-progress",
        "pipe:1",
        "-nostats",
        str(output),
    ]
    try:
        code, _ = _run_ffmpeg(cmd, total_duration, progress_cb, cancel_event, "无损拼接中")
    except MergeCancelled:
        raise
    except Exception:
        return False
    if code != 0 or not _output_ok(output, total_duration):
        output.unlink(missing_ok=True)
        return False
    return True


def _reencode(paths: list[Path], metas: list[dict[str, Any]], output: Path, total_duration: float, progress_cb, cancel_event) -> None:
    if output.exists():
        output.unlink(missing_ok=True)
    widths = [int(m.get("width") or 0) for m in metas if m.get("width")]
    heights = [int(m.get("height") or 0) for m in metas if m.get("height")]
    target_w = max(widths) if widths else 1280
    target_h = max(heights) if heights else 720
    target_w = max(2, target_w - (target_w % 2))
    target_h = max(2, target_h - (target_h % 2))
    input_args: list[str] = []
    filters: list[str] = []
    video_labels: list[str] = []
    audio_labels: list[str] = []
    input_count = 0

    for i, (path, meta) in enumerate(zip(paths, metas)):
        vi = input_count
        input_args += ["-i", str(path)]
        input_count += 1
        duration = float(meta.get("duration") or 0) or max(total_duration / max(1, len(paths)), 1.0)
        if meta.get("has_audio"):
            audio_input = f"[{vi}:a:0]"
        else:
            audio_input = f"[{input_count}:a:0]"
            input_args += [
                "-f",
                "lavfi",
                "-t",
                f"{duration:.3f}",
                "-i",
                "anullsrc=channel_layout=stereo:sample_rate=48000",
            ]
            input_count += 1
        filters.append(
            f"[{vi}:v:0]scale={target_w}:{target_h}:force_original_aspect_ratio=decrease:force_divisible_by=2,"
            f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,fps=30,format=yuv420p,"
            f"setpts=PTS-STARTPTS[v{i}]"
        )
        filters.append(
            f"{audio_input}aresample=48000:async=1:first_pts=0,"
            f"aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo,"
            f"apad=whole_dur={duration:.3f},atrim=duration={duration:.3f},asetpts=PTS-STARTPTS[a{i}]"
        )
        video_labels.append(f"[v{i}]")
        audio_labels.append(f"[a{i}]")
    # concat expects inputs interleaved per segment: [v0][a0][v1][a1]...
    interleaved = "".join(f"{video_labels[i]}{audio_labels[i]}" for i in range(len(paths)))
    filters.append(f"{interleaved}concat=n={len(paths)}:v=1:a=1[vout][aout]")
    filter_complex = ";".join(filters)
    cmd = [
        _ffmpeg(),
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        *input_args,
        "-filter_complex",
        filter_complex,
        "-map",
        "[vout]",
        "-map",
        "[aout]",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "21",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-ar",
        "48000",
        "-ac",
        "2",
        "-max_muxing_queue_size",
        "2048",
        "-movflags",
        "+faststart",
        "-progress",
        "pipe:1",
        "-nostats",
        str(output),
    ]
    code, tail = _run_ffmpeg(cmd, total_duration, progress_cb, cancel_event, "重编码合并中")
    if code != 0 or not _output_ok(output, total_duration):
        output.unlink(missing_ok=True)
        detail = " | ".join(tail[-3:]) if tail else f"FFmpeg 退出码 {code}"
        raise RuntimeError(f"FFmpeg 合并失败：{detail}")


def merge_videos(
    paths: list[Path],
    output: Path,
    work_dir: Path,
    progress_cb: Callable[[float, str], None] | None = None,
    cancel_event=None,
) -> dict[str, Any]:
    """Merge paths in order. Uses stream copy when possible, otherwise normalizes and re-encodes."""
    if len(paths) < 2:
        raise RuntimeError("至少需要两个视频才能合并。")
    for path in paths:
        if not path.exists() or path.stat().st_size <= 0:
            raise RuntimeError(f"待合并文件不存在或为空：{path.name}")
    work_dir.mkdir(parents=True, exist_ok=True)
    output.parent.mkdir(parents=True, exist_ok=True)
    metas = [probe_media(path) for path in paths]
    if any(m.get("has_video") is False for m in metas):
        raise RuntimeError("待合并文件中至少有一个不是可识别的视频文件。")
    total_duration = sum(float(m.get("duration") or 0) for m in metas)
    if progress_cb:
        progress_cb(0.0, "正在分析视频流")
    mode = "copy"
    if _same_streams(metas):
        if _concat_copy(paths, output, work_dir, total_duration, progress_cb, cancel_event):
            return {"mode": "copy", "duration": total_duration, "width": max((m.get("width") or 0) for m in metas), "height": max((m.get("height") or 0) for m in metas)}
    mode = "reencode"
    if progress_cb:
        progress_cb(0.0, "格式不一致，正在统一画面与声音")
    _reencode(paths, metas, output, total_duration, progress_cb, cancel_event)
    final_meta = probe_media(output)
    return {
        "mode": mode,
        "duration": final_meta.get("duration") or total_duration,
        "width": final_meta.get("width"),
        "height": final_meta.get("height"),
    }
