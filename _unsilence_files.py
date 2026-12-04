import os
import re
import shutil
import subprocess
import sys
import tempfile

# ensure stdout uses utf-8 to avoid CP1250 errors on Windows consoles
if hasattr(sys.stdout, 'reconfigure'):
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass


def get_dynamic_silence_level(video_file, offset=-12):
    cmd = ['ffmpeg', '-i', video_file, '-af', 'volumedetect', '-f', 'null', '-']
    result = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='replace')
    mean_volume_match = re.search(r"mean_volume: ([\-\d\.]+) dB", result.stderr)
    return str(round(float(mean_volume_match.group(1)) + offset)) if mean_volume_match else "-30"


def _probe_duration_and_audio(video_file):
    dur = 0.0
    has_audio = False
    try:
        r = subprocess.run(
            ['ffprobe', '-v', 'error', '-show_entries', 'format=duration',
             '-of', 'default=noprint_wrappers=1:nokey=1', video_file],
            capture_output=True, text=True, encoding='utf-8', errors='replace',
        )
        if r.returncode == 0 and r.stdout.strip():
            dur = float(r.stdout.strip())
    except Exception:
        pass
    try:
        r = subprocess.run(
            ['ffprobe', '-v', 'error', '-select_streams', 'a',
             '-show_entries', 'stream=index', '-of', 'csv=p=0', video_file],
            capture_output=True, text=True, encoding='utf-8', errors='replace',
        )
        has_audio = bool(r.stdout.strip())
    except Exception:
        pass
    return dur, has_audio


def compute_kept_intervals(duration, silence_timestamps, padding=0.15):
    """Return list of ``(start, end)`` non-silent intervals to keep."""
    if duration <= 0:
        return []
    kept = []
    last_ts = 0.0
    for start, end in silence_timestamps:
        end_point = min(start + padding, duration)
        if end_point - last_ts > 0.05:
            kept.append((last_ts, end_point))
        last_ts = max(0.0, end - padding)
    if duration - last_ts > 0.05:
        kept.append((last_ts, duration))
    return kept


def remove_silence(input_video, export_video, silence_timestamps, padding=0.15):
    """Remove silent segments using a single-pass FFmpeg filter_complex."""
    duration, has_audio = _probe_duration_and_audio(input_video)
    kept = compute_kept_intervals(duration, silence_timestamps, padding=padding)

    if not kept or (len(kept) == 1 and kept[0][0] <= 0.05 and abs(kept[0][1] - duration) <= 0.1):
        print(f"Nicio tăietură necesară pentru {input_video}")
        if os.path.abspath(input_video) != os.path.abspath(export_video):
            shutil.copy2(input_video, export_video)
        return

    fc_lines = []
    v_pads = []
    a_pads = []
    for idx, (s, e) in enumerate(kept):
        seg_dur = max(0.05, e - s)
        fc_lines.append(f"[0:v]trim=start={s:.3f}:end={e:.3f},setpts=PTS-STARTPTS[v{idx}]")
        v_pads.append(f"[v{idx}]")
        if has_audio:
            fade_out_st = max(0.0, seg_dur - 0.05)
            fc_lines.append(
                f"[0:a]atrim=start={s:.3f}:end={e:.3f},asetpts=PTS-STARTPTS,"
                f"afade=t=in:st=0:d=0.05,afade=t=out:st={fade_out_st:.3f}:d=0.05[a{idx}]"
            )
            a_pads.append(f"[a{idx}]")

    n = len(kept)
    fc_lines.append(f"{''.join(v_pads)}concat=n={n}:v=1:a=0[vout]")
    if has_audio:
        fc_lines.append(f"{''.join(a_pads)}concat=n={n}:v=0:a=1,loudnorm=I=-14:TP=-1.5:LRA=11[aout]")

    fc_text = ";\n".join(fc_lines)
    with tempfile.NamedTemporaryFile("w", suffix=".txt", encoding="utf-8", delete=False) as tf:
        tf.write(fc_text)
        fc_path = tf.name

    try:
        cmd = [
            'ffmpeg', '-nostdin', '-y', '-i', input_video,
            '-filter_complex_script', fc_path,
            '-map', '[vout]',
        ]
        if has_audio:
            cmd.extend(['-map', '[aout]', '-c:a', 'aac', '-b:a', '192k'])
        cmd.extend([
            '-c:v', 'libx264', '-crf', '18', '-preset', 'fast',
            '-pix_fmt', 'yuv420p', '-movflags', '+faststart',
            export_video,
        ])
        res = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='replace')
        if res.returncode != 0:
            raise RuntimeError(f"ffmpeg unsilence failed: {res.stderr[-600:]}")
    finally:
        try:
            os.remove(fc_path)
        except Exception:
            pass


def get_video_files(folder_path):
    video_extensions = [".mp4", ".avi", ".mkv", ".mov", ".wmv"]
    video_files = []
    for root, _, files in os.walk(folder_path):
        for file in files:
            if any(file.lower().endswith(ext) for ext in video_extensions) and "_Altered" not in file:
                video_files.append(os.path.join(root, file))
    return video_files


def process_file(input_video, output_video, padding=0.15):
    """Perform silence removal on a single file and save to output_video."""
    print(f"Processing {input_video} -> {output_video}")
    silence_db = get_dynamic_silence_level(input_video)
    print(f"Nivel de liniste setat la: {silence_db}dB (adaptiv)")

    cmd = ['ffmpeg', '-i', input_video, '-af', f'silencedetect=n={silence_db}dB:d=0.4', '-f', 'null', '-']
    result = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='replace')

    starts = re.findall(r"silence_start: ([\d\.]+)", result.stderr)
    ends = re.findall(r"silence_end: ([\d\.]+)", result.stderr)
    silence_timestamps = list(zip(map(float, starts), map(float, ends)))

    remove_silence(input_video, output_video, silence_timestamps, padding=padding)


# --- Execuție CLI ---
if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Remove silence from a video file")
    parser.add_argument("input", help="input video file path")
    parser.add_argument("output", help="output video file path")
    parser.add_argument("--padding", type=float, default=0.15,
                        help="padding seconds around cuts")
    args = parser.parse_args()

    process_file(args.input, args.output, padding=args.padding)