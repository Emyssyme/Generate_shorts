"""The subtitle / overlay editor route and background render worker."""
import os
import re
import subprocess
import threading
import time

from flask import flash, jsonify, redirect, render_template, request, url_for
from flask_login import login_required

import font_manager
from ass_utils import html_to_ass_color, patch_ass_for_render, srt_to_ass, title_to_ass
from config import DOWNLOADS_DIR, FONTS_DIR
from db import get_all_templates, resolve_overlay_path
from ffmpeg_utils import ffmpeg_env, get_video_duration, get_video_size, has_audio_stream
from font_manager import allowed_font_file, download_font_by_name, is_variable_font, refresh_font_map
from gpu import GPU_ENCODER_QUALITY, VIDEO_QUALITY, _probe_encoder_works, ffmpeg_supports_encoder, ffmpeg_supports_filter_complex_script, select_auto_gpu_encoder
from jobs import _active_subprocesses, active_jobs, job_cancel_events, jobs_lock, request_cancel, save_job, update_job
from pipeline import _time_to_seconds, send_webhook


def build_editor_ffmpeg_cmd(
    *,
    orig_video: str,
    new_video_name: str,
    overlay_path: str | None,
    overlay_x: str | int,
    overlay_y: str | int,
    overlay_w: str | int,
    overlay_h: str | int,
    vf_parts: list[str],
    n_video_filters: int,
    audio_filters: list[str],
    render_quality: list[str],
    fc_script_name: str,
    fc_script_path: str,
    trim_start_sec: float | None,
    trim_end_sec: float | None,
    trim_in_start_sec: float | None,
    trim_in_end_sec: float | None,
    video_has_audio: bool,
    use_fc_script: bool,
) -> tuple[list[str], str | None]:
    """Build the ffmpeg CLI command and optional filter_complex string for editor rendering."""
    has_overlay = bool(overlay_path)
    has_mid_cut = (
        trim_in_start_sec is not None
        and trim_in_end_sec is not None
        and trim_in_end_sec > trim_in_start_sec
    )

    mid_cut_video_prefix = ""
    mid_cut_audio_prefix = ""
    if has_mid_cut:
        its = trim_in_start_sec
        ite = trim_in_end_sec
        if its <= 0:
            mid_cut_video_prefix = f"[0:v]trim=start={ite:.3f},setpts=PTS-STARTPTS"
            mid_cut_audio_prefix = f"[0:a]atrim=start={ite:.3f},asetpts=PTS-STARTPTS"
        else:
            mid_cut_video_prefix = (
                f"[0:v]trim=0:{its:.3f},setpts=PTS-STARTPTS[vca];"
                f"[0:v]trim={ite:.3f},setpts=PTS-STARTPTS[vcb];"
                f"[vca][vcb]concat=n=2:v=1:a=0"
            )
            mid_cut_audio_prefix = (
                f"[0:a]atrim=0:{its:.3f},asetpts=PTS-STARTPTS[aca];"
                f"[0:a]atrim={ite:.3f},asetpts=PTS-STARTPTS[acb];"
                f"[aca][acb]concat=n=2:v=0:a=1"
            )

    cmd = ['ffmpeg', '-nostdin', '-y']
    if trim_start_sec is not None:
        cmd.extend(['-ss', f'{trim_start_sec:.3f}'])
    cmd.extend(['-i', orig_video])
    if has_overlay:
        cmd.extend(['-i', overlay_path])

    fc = None
    use_af_flag = bool(audio_filters)
    if has_overlay:
        ov_scale = f"[1:v]scale={overlay_w}:{overlay_h}[ov]"
        video_filters = vf_parts[:n_video_filters]
        post_filters = vf_parts[n_video_filters:]
        pre_chain = ','.join(video_filters) if video_filters else 'null'
        post_chain = ','.join(post_filters) if post_filters else 'null'
        src_pad = '[vcut]' if has_mid_cut else '[0:v]'
        prefix = f"{mid_cut_video_prefix}[vcut];" if has_mid_cut else ""
        fc = (
            f"{prefix}"
            f"{src_pad}{pre_chain}[vpre];"
            f"{ov_scale};"
            f"[vpre][ov]overlay={overlay_x}:{overlay_y}[ovout];"
            f"[ovout]{post_chain}[final]"
        )
        out_label = '[final]'
    elif vf_parts or audio_filters or has_mid_cut:
        if vf_parts:
            vf_chain = ','.join(vf_parts)
            if has_mid_cut:
                fc = f"{mid_cut_video_prefix}[vcut];[vcut]{vf_chain}[vout]"
            else:
                fc = f"[0:v]{vf_chain}[vout]"
        elif has_mid_cut:
            fc = f"{mid_cut_video_prefix}[vout]"
        else:
            fc = "[0:v]null[vout]"
        out_label = '[vout]'

    if fc is not None:
        if has_mid_cut and video_has_audio:
            if audio_filters:
                fc += f";{mid_cut_audio_prefix}[acut];[acut]{','.join(audio_filters)}[afinal]"
                audio_map = '[afinal]'
            else:
                fc += f";{mid_cut_audio_prefix}[acut]"
                audio_map = '[acut]'
            use_af_flag = False
        else:
            audio_map = '0:a?'

        with open(fc_script_path, 'w', encoding='utf-8') as _fc:
            _fc.write(fc)
        if use_fc_script:
            cmd.extend(['-filter_complex_script', fc_script_name])
        else:
            cmd.extend(['-filter_complex', fc])
        cmd.extend(['-map', out_label, '-map', audio_map])

    if not has_mid_cut:
        if trim_end_sec is not None and trim_start_sec is not None:
            dur = trim_end_sec - trim_start_sec
            if dur > 0:
                cmd.extend(['-t', f'{dur:.3f}'])
        elif trim_end_sec is not None:
            cmd.extend(['-to', f'{trim_end_sec:.3f}'])

    if use_af_flag and audio_filters:
        cmd.extend(['-af', ','.join(audio_filters)])
    cmd.extend(render_quality)
    cmd.extend(['-c:a', 'aac', '-b:a', '192k', new_video_name])
    return cmd, fc


def estimate_render_duration(
    orig_duration: float,
    trim_start_sec: float | None,
    trim_end_sec: float | None,
    trim_in_start_sec: float | None,
    trim_in_end_sec: float | None,
    speed_val: float = 1.0,
) -> float:
    """Estimate rendered clip duration in seconds for ffmpeg progress percentage."""
    if orig_duration <= 0:
        return 0.0
    start = max(0.0, trim_start_sec or 0.0)
    if trim_end_sec is not None and trim_end_sec > start:
        dur = min(orig_duration, trim_end_sec) - start
    else:
        dur = max(0.0, orig_duration - start)
    if (
        trim_in_start_sec is not None
        and trim_in_end_sec is not None
        and trim_in_end_sec > trim_in_start_sec
    ):
        dur = max(0.0, dur - (trim_in_end_sec - trim_in_start_sec))
    safe_speed = speed_val if speed_val and speed_val > 0 else 1.0
    return max(0.0, dur / safe_speed)


def _cleanup_files(paths: list[str]) -> None:
    for path in paths:
        if not path:
            continue
        try:
            if os.path.isfile(path):
                os.remove(path)
        except Exception:
            pass


def _run_editor_render(
    *,
    job_id: str,
    cmd: list[str],
    new_video_name: str,
    expected_duration: float,
    preview_mode: bool,
    temp_files: list[str],
    webhook_url: str | None = None,
) -> None:
    """Execute ffmpeg render in the background, streaming -progress pipe:1 updates."""
    cancel_key = f"render:{job_id}"
    cancel_evt = job_cancel_events.get(cancel_key)
    if cancel_evt is None:
        cancel_evt = threading.Event()
        job_cancel_events[cancel_key] = cancel_evt

    progress_cmd = [cmd[0], '-progress', 'pipe:1', '-nostats', *cmd[1:]]
    proc = None
    stderr_chunks: list[str] = []
    timed_out = False

    try:
        proc = subprocess.Popen(
            progress_cmd,
            cwd=DOWNLOADS_DIR,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding='utf-8',
            errors='replace',
            env=ffmpeg_env(),
        )
        _active_subprocesses[cancel_key] = proc

        def _drain_stderr():
            try:
                for line in proc.stderr:
                    stderr_chunks.append(line)
                    if len(stderr_chunks) > 200:
                        del stderr_chunks[:100]
            except Exception:
                pass

        stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
        stderr_thread.start()

        start_wall = time.monotonic()
        last_emit_t = 0.0
        last_pct = -1

        def _watch_limits():
            nonlocal timed_out
            while proc.poll() is None:
                if cancel_evt.is_set():
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    return
                if time.monotonic() - start_wall > 1800:
                    timed_out = True
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    return
                time.sleep(0.25)

        threading.Thread(target=_watch_limits, daemon=True).start()

        if proc.stdout:
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line or '=' not in line:
                    continue
                key, val = line.split('=', 1)
                if key == 'out_time_us' and expected_duration > 0:
                    try:
                        out_sec = int(val) / 1_000_000.0
                        pct = min(99, max(0, int((out_sec / expected_duration) * 100)))
                    except (ValueError, ZeroDivisionError):
                        continue
                    now = time.monotonic()
                    if pct >= last_pct + 2 or (now - last_emit_t) >= 0.5:
                        last_pct = pct
                        last_emit_t = now
                        update_job(job_id, render_status='rendering', render_progress=pct)
                elif key == 'progress' and val == 'end':
                    update_job(job_id, render_status='rendering', render_progress=99)

        rc = proc.wait()
        stderr_thread.join(timeout=2)

        if cancel_evt.is_set():
            update_job(
                job_id,
                render_status='cancelled',
                render_progress=0,
                render_error='Render cancelled by user',
                log='render cancelled by user',
            )
            return

        if timed_out:
            update_job(
                job_id,
                render_status='error',
                render_error='Render timed out after 30 minutes',
                log='Render timed out after 30 minutes',
            )
            send_webhook(webhook_url, {'event': 'render.error', 'job_id': job_id, 'error': 'timeout'})
            return

        if rc != 0:
            stderr_tail = ''.join(stderr_chunks)[-800:]
            update_job(
                job_id,
                render_status='error',
                render_error='Render failed — check server logs for details.',
                log=f"ffmpeg stderr: {stderr_tail}",
            )
            send_webhook(webhook_url, {'event': 'render.error', 'job_id': job_id, 'error': 'ffmpeg failed'})
            return

        out_path = os.path.join(DOWNLOADS_DIR, new_video_name)
        if not os.path.exists(out_path) or os.path.getsize(out_path) < 1000:
            update_job(
                job_id,
                render_status='error',
                render_error='Render produced invalid output — check server logs.',
                log='output file missing or too small, ffmpeg may have succeeded with warnings',
            )
            send_webhook(webhook_url, {'event': 'render.error', 'job_id': job_id, 'error': 'invalid output'})
            return

        update_job(
            job_id,
            video=new_video_name,
            render_status='completed',
            render_progress=100,
            render_error='',
            render_preview=preview_mode,
            log='render complete',
        )
        send_webhook(webhook_url, {
            'event': 'render.completed',
            'job_id': job_id,
            'video': new_video_name,
            'preview': preview_mode,
        })
    except Exception as exc:
        if cancel_evt.is_set():
            update_job(
                job_id,
                render_status='cancelled',
                render_error='Render cancelled by user',
                log='render cancelled by user',
            )
        else:
            update_job(
                job_id,
                render_status='error',
                render_error=f'Render crashed: {exc}',
                log=f'Render crashed: {exc}',
            )
    finally:
        _active_subprocesses.pop(cancel_key, None)
        job_cancel_events.pop(cancel_key, None)
        _cleanup_files(temp_files)


def _is_ajax_request() -> bool:
    return (
        request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        or 'application/json' in request.headers.get('Accept', '')
    )


@login_required
def editor(job_id):
    with jobs_lock:
        raw_job = active_jobs.get(job_id)
        if not raw_job or 'video' not in raw_job:
            raw_job = None
        else:
            if 'base_video' not in raw_job:
                raw_job['base_video'] = raw_job['video']
            raw_job.setdefault('title_font', 'Inter')
            raw_job.setdefault('sub_font', 'Inter')
            raw_job.setdefault('gpu_mode', 'auto')
            raw_job.setdefault('title_bold', False)
            raw_job.setdefault('sub_bold', False)
            raw_job.setdefault('sub_highlight_opacity', '100')
            raw_job.setdefault('title_outline_w', '2')
            raw_job.setdefault('title_bg_enabled', False)
            raw_job.setdefault('title_bg_color', '#000000')
            raw_job.setdefault('title_bg_opacity', '60')
            raw_job.setdefault('sub_word_spacing', '0')
            raw_job.setdefault('video_scale', '1.0')
            raw_job.setdefault('video_pan_x', '0')
            raw_job.setdefault('video_pan_y', '0')
            raw_job.setdefault('trim_in_start', '')
            raw_job.setdefault('trim_in_end', '')
            raw_job.setdefault('project_res', 'source')
            raw_job.setdefault('project_w', '')
            raw_job.setdefault('project_h', '')
            save_job(job_id)
            job = dict(raw_job)

    if not raw_job:
        if _is_ajax_request():
            return jsonify({'ok': False, 'error': 'Job not found or not completed yet'}), 404
        flash('Job not found or not completed yet', 'danger')
        return redirect(url_for('video_cut'))

    base_video = job['base_video']

    srt_path = os.path.join(DOWNLOADS_DIR, job.get('srt') or '')
    srt_text = ''
    if job.get('srt') and os.path.isfile(srt_path):
        with open(srt_path, encoding='utf-8') as f:
            # normalize line endings and collapse excessive blank lines
            raw = f.read()
        srt_text = re.sub(r"\r\n?|\n", "\n", raw).strip()
        srt_text = re.sub(r"\n{3,}", "\n\n", srt_text)

    if request.method == 'POST':
        save_only = request.form.get('save') == '1'
        upload_font_only = request.form.get('upload_font') == '1'

        # ── handle font upload (may be standalone action) ───────────
        font_file = request.files.get('font_file')
        if font_file and font_file.filename:
            safe_name = os.path.basename(font_file.filename)
            if allowed_font_file(safe_name):
                dest_path = os.path.join(FONTS_DIR, safe_name)
                font_file.save(dest_path)
                refresh_font_map()
                flash(f"Font uploaded: {safe_name}", 'success')
                if upload_font_only:
                    save_jobs()
                    return redirect(url_for('editor', job_id=job_id))
            else:
                flash('Font upload failed: only .ttf and .otf files are allowed.', 'danger')
                if upload_font_only:
                    return redirect(url_for('editor', job_id=job_id))

        # ── Import SRT/ASS file ──────────────────────────────────────────
        subtitle_file = request.files.get('subtitle_file')
        subtitle_imported = False  # flag to skip SRT-save/ASS-rebuild below
        if subtitle_file and subtitle_file.filename:
            safe_name = os.path.basename(subtitle_file.filename)
            ext = os.path.splitext(safe_name)[1].lower()
            if ext in ('.srt', '.ass'):
                dest_path = os.path.join(DOWNLOADS_DIR, safe_name)
                subtitle_file.save(dest_path)
                # set job's srt/ass to the imported file
                job['srt'] = safe_name
                srt_path = dest_path
                if ext == '.ass':
                    job['ass'] = safe_name
                else:
                    # generate ASS from imported SRT
                    ass_name = os.path.splitext(safe_name)[0] + '.ass'
                    try:
                        with open(dest_path, encoding='utf-8') as f:
                            imported_srt = f.read()
                        srt_to_ass(imported_srt, os.path.join(DOWNLOADS_DIR, ass_name))
                        job['ass'] = ass_name
                    except Exception as e:
                        update_job(job_id, log=f"warning: could not build ASS from imported SRT: {e}")
                # Reload srt_text from the newly imported file so the
                # textarea shows the new content instead of stale old text.
                if ext == '.srt':
                    with open(dest_path, encoding='utf-8') as f:
                        raw = f.read()
                    srt_text = re.sub(r"\r\n?|\n", "\n", raw).strip()
                    srt_text = re.sub(r"\n{3,}", "\n\n", srt_text)
                subtitle_imported = True
                flash(f'Subtitles imported: {safe_name}', 'success')
            else:
                flash('Only .srt and .ass files are supported for subtitle import.', 'warning')

        # ── save SRT edits ────────────────────────────────────────────────
        # Skip this block when a new subtitle file was just imported –
        # the textarea still holds the *old* subtitle text and would
        # overwrite the freshly imported file.
        if not subtitle_imported:
            # strip accumulated leading/trailing whitespace so every save is clean
            new_srt = request.form.get('srt_text', '').strip()
            # normalize before saving to keep file tidy
            new_srt = re.sub(r"\r\n?|\n", "\n", new_srt)
            new_srt = re.sub(r"\n{3,}", "\n\n", new_srt)
            if os.path.isfile(srt_path):
                with open(srt_path, 'w', encoding='utf-8', newline='\n') as f:
                    f.write(new_srt)
            srt_text = new_srt

            # ── regenerate ASS from edited SRT ───────────────────────────
            # The original ASS had per-word karaoke timestamps from Whisper.
            # After the user edits the SRT those timestamps no longer match,
            # so we rebuild a clean ASS directly from the SRT content.
            # The new ASS has one Dialogue event per SRT entry (no karaoke)
            # but inherits all styling via force_style at render time.
            if new_srt:
                new_ass_name = os.path.splitext(job.get('srt') or '')[0] + '.ass'
                try:
                    srt_to_ass(new_srt, os.path.join(DOWNLOADS_DIR, new_ass_name))
                    job['ass'] = new_ass_name
                except Exception as e:
                    update_job(job_id, log=f"warning: could not rebuild ASS from SRT: {e}")
                    job.pop('ass', None)

        # ── collect all styling fields ────────────────────────────────────
        def parse_int_field(value, default):
            try:
                iv = int(float(value))
                return str(max(1, iv))
            except Exception:
                return str(default)

        title_text   = request.form.get('title_text', '').strip()
        title_font   = request.form.get('title_font', 'Inter')
        title_bold   = request.form.get('title_bold') == '1'
        title_color  = request.form.get('title_color', '#ffffff')
        title_stroke = request.form.get('title_stroke_color', '#000000')
        title_size   = parse_int_field(request.form.get('title_size', '48'), 48)
        title_x      = parse_int_field(request.form.get('title_x', '10'), 10)
        title_y      = parse_int_field(request.form.get('title_y', '80'), 80)
        title_outline_w = parse_int_field(request.form.get('title_outline_w', '2'), 2)
        title_bg_enabled = request.form.get('title_bg_enabled') == '1'
        title_bg_color = request.form.get('title_bg_color', '#000000')
        title_bg_opacity = parse_int_field(request.form.get('title_bg_opacity', '60'), 60)
        sub_font     = request.form.get('sub_font', 'Inter')
        sub_bold     = request.form.get('sub_bold') == '1'
        gpu_mode     = request.form.get('gpu_mode', 'auto')
        sub_color    = request.form.get('sub_color', '#ffffff')
        sub_highlight_color = request.form.get('sub_highlight_color', '#ffff00')
        sub_highlight_text_color = request.form.get('sub_highlight_text_color', '#000000')
        try:
            sub_highlight_opacity = str(max(0, min(100, int(float(request.form.get('sub_highlight_opacity', '100'))))))
        except Exception:
            sub_highlight_opacity = '100'
        sub_stroke   = request.form.get('sub_stroke_color', '#000000')
        sub_size     = parse_int_field(request.form.get('sub_size', '18'), 18)
        sub_y        = parse_int_field(request.form.get('sub_y', job.get('sub_y', '30')), 30)
        sub_outline_w = parse_int_field(request.form.get('sub_outline_w', '2'), 2)
        sub_hl_box    = parse_int_field(request.form.get('sub_hl_box', '16'), 16)
        sub_bg_enabled = request.form.get('sub_bg_enabled') == '1'
        sub_bg_color = request.form.get('sub_bg_color', '#000000')
        sub_bg_opacity = parse_int_field(request.form.get('sub_bg_opacity', '60'), 60)
        overlay_x    = parse_int_field(request.form.get('overlay_x', job.get('overlay_x', '10')), 10)
        overlay_y    = parse_int_field(request.form.get('overlay_y', job.get('overlay_y', '10')), 10)
        overlay_w    = parse_int_field(request.form.get('overlay_w', job.get('overlay_w', '150')), 150)
        overlay_h    = parse_int_field(request.form.get('overlay_h', job.get('overlay_h', '150')), 150)
        # preview dimensions used for scaling
        prev_w       = float(request.form.get('preview_w') or 0)
        prev_h       = float(request.form.get('preview_h') or 0)
        # ── spacing controls (allow 0 and negative, unlike parse_int_field) ──
        try:    title_line_sp = str(int(float(request.form.get('title_line_spacing', '0'))))
        except: title_line_sp = '0'
        try:    title_letter_sp = str(float(request.form.get('title_letter_spacing', '0')))
        except: title_letter_sp = '0'
        try:    sub_line_sp = str(int(float(request.form.get('sub_line_spacing', '0'))))
        except: sub_line_sp = '0'
        try:    sub_letter_sp = str(float(request.form.get('sub_letter_spacing', '0')))
        except: sub_letter_sp = '0'
        # ── project resolution & export controls ──────────────────────────
        project_res     = request.form.get('project_res', 'source').strip()
        project_w       = request.form.get('project_w', '').strip()
        project_h       = request.form.get('project_h', '').strip()
        export_fps      = request.form.get('export_fps', '').strip()
        export_bitrate  = request.form.get('export_bitrate', '').strip()
        # ── trim / crop / speed / audio controls ─────────────────────────
        trim_start      = request.form.get('trim_start', '').strip()
        trim_end        = request.form.get('trim_end', '').strip()
        trim_in_start   = request.form.get('trim_in_start', '').strip()
        trim_in_end     = request.form.get('trim_in_end', '').strip()
        crop_x          = request.form.get('crop_x', '').strip()
        crop_y          = request.form.get('crop_y', '').strip()
        crop_w          = request.form.get('crop_w', '').strip()
        crop_h          = request.form.get('crop_h', '').strip()
        video_speed     = request.form.get('video_speed', '1.0').strip()
        video_scale     = request.form.get('video_scale', '1.0').strip()
        video_pan_x     = request.form.get('video_pan_x', '0').strip()
        video_pan_y     = request.form.get('video_pan_y', '0').strip()
        audio_boost_db  = request.form.get('audio_boost', '0').strip()
        audio_loudnorm  = request.form.get('audio_loudnorm') == '1'
        audio_denoise   = request.form.get('audio_denoise') == '1'
        sub_style_preset = request.form.get('sub_style_preset', 'default').strip() or 'default'
        sub_word_spacing = request.form.get('sub_word_spacing', '0').strip()
        preview_mode    = request.form.get('preview_mode') == '1'

        with jobs_lock:
            active_jobs[job_id].update(updates := {
                'title_text': title_text,   'title_font': title_font,
                'title_bold': title_bold,   'title_color': title_color,
                'title_stroke_color': title_stroke,
                'title_size': title_size,   'title_x': title_x, 'title_y': title_y,
                'title_outline_w': title_outline_w,
                'title_bg_enabled': title_bg_enabled,
                'title_bg_color': title_bg_color,
                'title_bg_opacity': title_bg_opacity,
                'sub_font': sub_font,       'sub_bold': sub_bold,
                'gpu_mode': gpu_mode,
                'sub_color': sub_color,
                'sub_highlight_color': sub_highlight_color,
                'sub_highlight_text_color': sub_highlight_text_color,
                'sub_highlight_opacity': sub_highlight_opacity,
                'sub_stroke_color': sub_stroke, 'sub_size': sub_size, 'sub_y': sub_y,
                'sub_outline_w': sub_outline_w,
                'sub_hl_box': sub_hl_box,
                'sub_bg_enabled': sub_bg_enabled,
                'sub_bg_color': sub_bg_color,
                'sub_bg_opacity': sub_bg_opacity,
                'overlay_x': overlay_x,    'overlay_y': overlay_y,
                'overlay_w': overlay_w,    'overlay_h': overlay_h,
                'preview_w': prev_w, 'preview_h': prev_h,
                'title_line_spacing': title_line_sp,
                'title_letter_spacing': title_letter_sp,
                'sub_line_spacing': sub_line_sp,
                'sub_letter_spacing': sub_letter_sp,
                'project_res': project_res,
                'project_w': project_w,
                'project_h': project_h,
                'export_fps': export_fps,
                'export_bitrate': export_bitrate,
                'trim_start': trim_start,
                'trim_end': trim_end,
                'trim_in_start': trim_in_start,
                'trim_in_end': trim_in_end,
                'crop_x': crop_x, 'crop_y': crop_y,
                'crop_w': crop_w, 'crop_h': crop_h,
                'video_speed': video_speed,
                'video_scale': video_scale,
                'video_pan_x': video_pan_x,
                'video_pan_y': video_pan_y,
                'audio_boost_db': audio_boost_db,
                'audio_loudnorm': audio_loudnorm,
                'audio_denoise': audio_denoise,
                'sub_style_preset': sub_style_preset,
                'sub_word_spacing': sub_word_spacing,
            })
            if 'srt' in job:
                active_jobs[job_id]['srt'] = job['srt']
            if 'ass' in job:
                active_jobs[job_id]['ass'] = job['ass']
            elif 'ass' not in job and 'ass' in active_jobs[job_id]:
                active_jobs[job_id].pop('ass', None)
        job.update(updates)

        # ── download a font from the library (via form POST) ──────────
        download_font_name = request.form.get('download_font_name', '').strip()
        if download_font_name:
            if download_font_by_name(download_font_name):
                refresh_font_map()
                with jobs_lock:
                    save_job(job_id)
                flash(f'Font "{download_font_name}" downloaded successfully.', 'success')
            else:
                flash(f'Font "{download_font_name}" not found in library.', 'warning')
            return redirect(url_for('editor', job_id=job_id))

        # ── handle overlay upload ─────────────────────────────────────────
        overlay_file = request.files.get('overlay')
        overlay_clear = request.form.get('overlay_clear') == '1'
        if overlay_clear:
            old_overlay = job.get('overlay')
            if old_overlay:
                old_path = os.path.join(DOWNLOADS_DIR, old_overlay)
                try:
                    if os.path.exists(old_path):
                        os.remove(old_path)
                except Exception:
                    pass
            job.pop('overlay', None)
        elif overlay_file and overlay_file.filename:
            safe_name = os.path.basename(overlay_file.filename)
            old_overlay = job.get('overlay')
            if old_overlay and old_overlay != safe_name:
                old_path = os.path.join(DOWNLOADS_DIR, old_overlay)
                try:
                    if os.path.exists(old_path):
                        os.remove(old_path)
                except Exception:
                    pass
            overlay_file.save(os.path.join(DOWNLOADS_DIR, safe_name))
            job['overlay'] = safe_name
        else:
            ov_from_field = request.form.get('current_overlay_file', '').strip()
            if ov_from_field:
                overlay_path = resolve_overlay_path(ov_from_field)
                if overlay_path:
                    job['overlay'] = os.path.basename(ov_from_field)
                else:
                    job.pop('overlay', None)
            else:
                job.pop('overlay', None)
        overlay_filename = job.get('overlay')

        with jobs_lock:
            if overlay_filename:
                active_jobs[job_id]['overlay'] = overlay_filename
            else:
                active_jobs[job_id].pop('overlay', None)
            save_job(job_id)

        # if the request only wanted to save settings, abort before rendering
        if save_only:
            if _is_ajax_request():
                return jsonify({'ok': True, 'saved': True})
            flash('Project settings saved', 'success')
            return redirect(url_for('editor', job_id=job_id))

        with jobs_lock:
            already_rendering = active_jobs[job_id].get('render_status') == 'rendering'
        if already_rendering:
            if _is_ajax_request():
                return jsonify({'ok': False, 'error': 'Render is already in progress'}), 409
            flash('A render is already in progress for this project.', 'warning')
            return redirect(url_for('editor', job_id=job_id))

        # ── build ffmpeg command ──────────────────────────────────────────
        orig_video     = os.path.basename(base_video)
        new_video_name = f"job_{job_id}_final.mp4"

        has_srt     = os.path.exists(srt_path) and os.path.getsize(srt_path) > 0
        overlay_path = resolve_overlay_path(overlay_filename)
        has_overlay = bool(overlay_path)
        has_title   = bool(title_text)

        # Canvas preview dimensions are set to the target resolution by JS.
        # Overlay/title/subtitle positions are in target-space coordinates.
        # The ffmpeg filter chain applies overlay after the video transform,
        # so these coordinates match without any scaling.  We still fetch the
        # source video size for the transform calculations below.
        vid_w, vid_h = get_video_size(os.path.join(DOWNLOADS_DIR, orig_video))

        # ── trim / crop / speed / audio pre-filters ─────────────────────
        pre_filters = []
        audio_filters = []

        # Validate and parse trim times (in seconds or HH:MM:SS)
        trim_start_sec = None
        trim_end_sec = None
        trim_in_start_sec = None
        trim_in_end_sec = None
        try:
            if trim_start:
                trim_start_sec = _time_to_seconds(trim_start)
        except (ValueError, TypeError):
            update_job(job_id, log=f"warning: invalid trim_start '{trim_start}', ignoring")
        try:
            if trim_end:
                trim_end_sec = _time_to_seconds(trim_end)
        except (ValueError, TypeError):
            update_job(job_id, log=f"warning: invalid trim_end '{trim_end}', ignoring")
        try:
            if trim_in_start:
                trim_in_start_sec = _time_to_seconds(trim_in_start)
        except (ValueError, TypeError):
            update_job(job_id, log=f"warning: invalid trim_in_start '{trim_in_start}', ignoring")
        try:
            if trim_in_end:
                trim_in_end_sec = _time_to_seconds(trim_in_end)
        except (ValueError, TypeError):
            update_job(job_id, log=f"warning: invalid trim_in_end '{trim_in_end}', ignoring")

        # ── Video transform (scale + pan) for landscape/portrait adjustment ─
        RESOLUTION_PRESETS = {
            'source': None,
            '1080x1920': (1080, 1920),
            '1920x1080': (1920, 1080),
            '1080x1080': (1080, 1080),
            '1280x720':  (1280, 720),
            '720x1280':  (720, 1280),
        }

        # Determine target resolution
        target_w, target_h = vid_w, vid_h  # default: keep source resolution
        try:
            pw = int(float(project_w)) if project_w else 0
            ph = int(float(project_h)) if project_h else 0
            if project_res == 'custom' and pw > 0 and ph > 0:
                target_w, target_h = pw, ph
            elif project_res in RESOLUTION_PRESETS and RESOLUTION_PRESETS[project_res] is not None:
                target_w, target_h = RESOLUTION_PRESETS[project_res]
        except (ValueError, TypeError):
            pass

        # If target differs from source, build a cover-scale → zoom → pan → crop chain
        if (target_w, target_h) != (vid_w, vid_h):
            try:
                vs = max(0.1, min(10.0, float(video_scale)))
                vpx = float(video_pan_x)
                vpy = float(video_pan_y)
            except (ValueError, TypeError):
                vs, vpx, vpy = 1.0, 0, 0

            # Cover-scale: scale source so it fully covers the target frame
            fill_w = target_w / vid_w
            fill_h = target_h / vid_h
            base_scale = max(fill_w, fill_h)  # cover behavior – use the larger dimension
            total_scale = base_scale * vs

            scaled_w = vid_w * total_scale
            scaled_h = vid_h * total_scale

            # Center crop offset (default: center the source in the target frame)
            center_x = (scaled_w - target_w) / 2
            center_y = (scaled_h - target_h) / 2
            crop_x_val = max(0, center_x + vpx)
            crop_y_val = max(0, center_y + vpy)

            pre_filters.append(
                f"scale=iw*{total_scale:.4f}:ih*{total_scale:.4f}:flags=lanczos,"
                f"crop={target_w}:{target_h}:{crop_x_val:.1f}:{crop_y_val:.1f}"
            )
            update_job(job_id,
                log=f"project: {vid_w}x{vid_h}→{target_w}x{target_h} "
                    f"(cover×{base_scale:.2f}, zoom×{vs:.2f}, pan=({vpx:.0f},{vpy:.0f}))")

            # Update resolution for all subsequent filters (ASS, drawtext, etc.)
            vid_w, vid_h = target_w, target_h
        else:
            # Same resolution – zoom/pan still work but crop to source dims
            try:
                vs = max(0.1, min(10.0, float(video_scale)))
                vpx = float(video_pan_x)
                vpy = float(video_pan_y)
                if vs != 1.0 or vpx != 0 or vpy != 0:
                    pre_filters.append(
                        f"scale=iw*{vs:.4f}:ih*{vs:.4f}:flags=lanczos,"
                        f"crop={vid_w}:{vid_h}:({vs:.4f}*iw-{vid_w})/2+{vpx:.1f}:({vs:.4f}*ih-{vid_h})/2+{vpy:.1f}"
                    )
                    update_job(job_id, log=f"video transform: scale={vs:.2f} pan=({vpx:.0f},{vpy:.0f})")
            except (ValueError, TypeError):
                pass

        # Crop filter (x:y:w:h)
        if all(v for v in [crop_x, crop_y, crop_w, crop_h]):
            try:
                cx, cy, cw, ch = int(crop_x), int(crop_y), int(crop_w), int(crop_h)
                if cw > 0 and ch > 0:
                    pre_filters.append(f"crop={cw}:{ch}:{cx}:{cy}")
                    update_job(job_id, log=f"crop filter: {cw}x{ch}+{cx}+{cy}")
            except (ValueError, TypeError):
                update_job(job_id, log="warning: invalid crop values, ignoring")

        # Speed filter (setpts for video, atempo for audio)
        try:
            speed_val = float(video_speed)
            if speed_val <= 0:
                speed_val = 1.0
            if speed_val != 1.0:
                # setpts adjusts video speed: setpts=PTS/SPEED
                pre_filters.append(f"setpts={1.0/speed_val:.4f}*PTS")
                # atempo adjusts audio speed; atempo range is [0.5, 2.0], chain for extreme values
                remaining = speed_val
                atempo_parts = []
                while remaining > 2.0:
                    atempo_parts.append("atempo=2.0")
                    remaining /= 2.0
                while remaining < 0.5:
                    atempo_parts.append("atempo=0.5")
                    remaining /= 0.5
                atempo_parts.append(f"atempo={remaining:.4f}")
                audio_filters.append(",".join(atempo_parts))
                update_job(job_id, log=f"speed: {speed_val}x (video+audio)")
        except (ValueError, TypeError):
            pass

        # Audio denoise, volume boost & loudness normalization (-14 LUFS)
        if job.get('audio_denoise'):
            rnnoise_model = os.getenv('RNNOISE_MODEL', '').strip()
            if rnnoise_model and os.path.isfile(rnnoise_model):
                rn_esc = rnnoise_model.replace('\\', '/').replace(':', '\\:')
                audio_filters.append(f"highpass=f=80,arnndn=m='{rn_esc}'")
            else:
                audio_filters.append("highpass=f=80,afftdn=nf=-25")
            update_job(job_id, log="audio denoise enabled")
        try:
            boost_db = float(audio_boost_db)
            if boost_db != 0:
                audio_filters.append(f"volume={boost_db}dB")
                update_job(job_id, log=f"audio boost: {boost_db}dB")
        except (ValueError, TypeError):
            pass
        if job.get('audio_loudnorm'):
            audio_filters.append("loudnorm=I=-14:TP=-1.5:LRA=11")
            update_job(job_id, log="audio loudnorm: -14 LUFS")

        # filters: video transforms first, then subtitles/titles after overlay
        patched_ass = None
        title_ass_path = None
        vf_parts = list(pre_filters)  # pre_filters go first
        n_video_filters = len(vf_parts)  # split-point: overlay goes between these and subtitle/title
        fonts_dir_esc = FONTS_DIR.replace('\\', '/').replace(':', '\\:')

        # Use base font family + Bold=1 flag.  fontconfig resolves bold by weight.
        # (The canvas @font-face uses "FontName Bold" — that's a separate browser convention.)
        effective_sub_font = sub_font
        sub_bold_flag = 'Bold=1' if sub_bold else ''

        if has_srt:
            # Use ASS file for word-level background-highlight when available
            ass_name = job.get('ass', '')
            ass_path = os.path.join(DOWNLOADS_DIR, ass_name) if ass_name else ''
            use_karaoke = bool(ass_name) and os.path.isfile(ass_path)

            if use_karaoke:
                sub_highlight = job.get('sub_highlight_color', '#ffff00')
                sub_highlight_text = job.get('sub_highlight_text_color', '#000000')
                # Convert HTML colours to ASS BBGGRR format for \\3c/\\1c tags.
                # html_to_ass_color returns &H00BBGGRR — we strip the &H00 prefix
                # and trailing & to get the 6-char BBGGRR used in override tags.
                ass_hl_full = html_to_ass_color(sub_highlight)
                hl_hex = ass_hl_full[4:10]  # BBGGRR for highlight background
                # Text on highlight background – user-chosen colour
                ass_hl_text_full = html_to_ass_color(sub_highlight_text)
                hl_fg = ass_hl_text_full[4:10]
                # Use user-controlled highlight box thickness instead of computed
                border_px = sub_hl_box

                with open(ass_path, 'r', encoding='utf-8') as _af:
                    ass_content = _af.read()
                sub_highlight_op = int(job.get('sub_highlight_opacity', '100') or 100)
                hl_alpha = format(int(255 * (1 - max(0, min(100, sub_highlight_op)) / 100)), '02X')
                sub_word_sp = float(job.get('sub_word_spacing', 0) or 0)
                sub_letter_sp = float(job.get('sub_letter_spacing', 0) or 0)
                sub_line_sp = int(float(job.get('sub_line_spacing', 0) or 0))
                ass_content = patch_ass_for_render(
                    ass_content,
                    hl_hex=hl_hex,
                    hl_fg=hl_fg,
                    hl_alpha=hl_alpha,
                    border_px=border_px,
                    word_spacing=sub_word_sp,
                    letter_spacing=sub_letter_sp,
                    line_spacing=sub_line_sp,
                    font_size=int(sub_size),
                    margin_v=int(sub_y),
                    video_width=vid_w,
                    video_height=vid_h,
                    style_preset=job.get('sub_style_preset', 'default'),
                )
                patched_ass = os.path.join(DOWNLOADS_DIR, f"job_{job_id}_patched.ass")
                with open(patched_ass, 'w', encoding='utf-8', newline='\n') as _af:
                    _af.write(ass_content)
                ass_abs = patched_ass.replace('\\', '/').replace(':', '\\:')

                # Build ASS style: BorderStyle=3 gives an opaque background box;
                # BorderStyle=1 is the default outline-only mode.
                if sub_bg_enabled:
                    # Convert CSS opacity (0-100) to ASS alpha (00=opaque, FF=transparent)
                    ass_alpha = format(int(255 * (1 - int(sub_bg_opacity) / 100)), '02X')
                    bg_ass = f"&H{ass_alpha}" + html_to_ass_color(sub_bg_color)[3:]  # strip &H00, prepend alpha
                    sub_style = (
                        f"FontName={effective_sub_font},FontSize={sub_size},"
                        f"PrimaryColour={html_to_ass_color(sub_color)},"
                        f"OutlineColour={html_to_ass_color(sub_stroke)},"
                        f"BackColour={bg_ass},"
                        f"BorderStyle=3,Outline={sub_outline_w},Shadow=1,"
                        f"Alignment=2,MarginL=0,MarginR=0,MarginV={sub_y}"
                    )
                    if sub_bold_flag:
                        sub_style += f",{sub_bold_flag}"
                    sub_letter_sp = float(job.get('sub_letter_spacing', 0) or 0)
                    if sub_letter_sp:
                        sub_style += f",Spacing={sub_letter_sp}"
                else:
                    sub_style = (
                        f"FontName={effective_sub_font},FontSize={sub_size},"
                        f"PrimaryColour={html_to_ass_color(sub_color)},"
                        f"OutlineColour={html_to_ass_color(sub_stroke)},"
                        f"Outline={sub_outline_w},Alignment=2,MarginL=0,MarginR=0,MarginV={sub_y}"
                    )
                    if sub_bold_flag:
                        sub_style += f",{sub_bold_flag}"
                    sub_letter_sp = float(job.get('sub_letter_spacing', 0) or 0)
                    if sub_letter_sp:
                        sub_style += f",Spacing={sub_letter_sp}"
                vf_parts.append(f"subtitles='{ass_abs}':fontsdir='{fonts_dir_esc}':force_style='{sub_style}'")
            else:
                # Fall back to plain SRT when no ASS file exists
                srt_abs = srt_path.replace('\\', '/').replace(':', '\\:')
                if sub_bg_enabled:
                    ass_alpha = format(int(255 * (1 - int(sub_bg_opacity) / 100)), '02X')
                    bg_ass = f"&H{ass_alpha}" + html_to_ass_color(sub_bg_color)[3:]
                    sub_style = (
                        f"FontName={effective_sub_font},FontSize={sub_size},"
                        f"PrimaryColour={html_to_ass_color(sub_color)},"
                        f"OutlineColour={html_to_ass_color(sub_stroke)},"
                        f"BackColour={bg_ass},"
                        f"BorderStyle=3,Outline={sub_outline_w},Shadow=1,"
                        f"Alignment=2,MarginL=0,MarginR=0,MarginV={sub_y}"
                    )
                    if sub_bold_flag:
                        sub_style += f",{sub_bold_flag}"
                else:
                    sub_style = (
                        f"FontName={effective_sub_font},FontSize={sub_size},"
                        f"PrimaryColour={html_to_ass_color(sub_color)},"
                        f"OutlineColour={html_to_ass_color(sub_stroke)},"
                        f"Outline={sub_outline_w},Alignment=2,MarginL=0,MarginR=0,MarginV={sub_y}"
                    )
                    if sub_bold_flag:
                        sub_style += f",{sub_bold_flag}"
                sub_letter_sp = float(job.get('sub_letter_spacing', 0) or 0)
                if sub_letter_sp:
                    sub_style += f",Spacing={sub_letter_sp}"
                vf_parts.append(f"subtitles='{srt_abs}':fontsdir='{fonts_dir_esc}':force_style='{sub_style}'")

        if has_title:
            # ── Title via ASS (same pipeline as subtitles) ──────────────
            # Letter-spacing (ASS Spacing) and line-height are reliable in
            # libass, unlike drawtext's letter_spacing which many FFmpeg
            # builds do not support.  Each line gets its own Dialogue
            # event with \\pos for pixel-precise canvas-style placement.
            title_ass_name = f"job_{job_id}_title.ass"
            title_ass_path = os.path.join(DOWNLOADS_DIR, title_ass_name)
            title_letter_sp = float(job.get('title_letter_spacing', 0) or 0)
            title_line_sp   = int(float(job.get('title_line_spacing', 0) or 0))
            title_outline_w = int(job.get('title_outline_w', '2') or 2)
            title_bg_enabled = job.get('title_bg_enabled', False)
            title_bg_color = job.get('title_bg_color', '#000000')
            title_bg_opacity = int(job.get('title_bg_opacity', '60') or 60)
            # Clamp title position so it never goes out of frame
            safe_title_x = max(0, min(vid_w - 10, int(title_x)))
            safe_title_y = max(0, min(vid_h - 10, int(title_y)))
            title_to_ass(
                title_text=title_text,
                ass_path=title_ass_path,
                font_name=title_font,
                font_size=int(title_size),
                color=title_color,
                stroke_color=title_stroke,
                stroke_width=title_outline_w,
                bold=title_bold,
                letter_spacing=title_letter_sp,
                title_x=safe_title_x,
                title_y=safe_title_y,
                line_spacing=title_line_sp,
                video_width=vid_w,
                video_height=vid_h,
            )
            title_ass_abs = title_ass_path.replace('\\', '/').replace(':', '\\:')
            # force_style must match the ASS Style line: base font name + Bold flag
            # Explicit MarginL/MarginR/MarginV=0 to prevent any hidden renderer defaults
            if title_bg_enabled:
                ass_alpha = format(int(255 * (1 - title_bg_opacity / 100)), '02X')
                bg_ass = f"&H{ass_alpha}" + html_to_ass_color(title_bg_color)[3:]
                title_style = (
                    f"FontName={title_font},FontSize={title_size},"
                    f"PrimaryColour={html_to_ass_color(title_color)},"
                    f"OutlineColour={html_to_ass_color(title_stroke)},"
                    f"BackColour={bg_ass},"
                    f"BorderStyle=3,Outline={title_outline_w},Shadow=1,"
                    f"Alignment=7,Bold={1 if title_bold else 0},"
                    f"MarginL=0,MarginR=0,MarginV=0"
                )
            else:
                title_style = (
                    f"FontName={title_font},FontSize={title_size},"
                    f"PrimaryColour={html_to_ass_color(title_color)},"
                    f"OutlineColour={html_to_ass_color(title_stroke)},"
                    f"Outline={title_outline_w},"
                    f"Alignment=7,Bold={1 if title_bold else 0},"
                    f"MarginL=0,MarginR=0,MarginV=0"
                )
            if title_letter_sp:
                title_style += f",Spacing={title_letter_sp}"
            vf_parts.append(f"subtitles='{title_ass_abs}':fontsdir='{fonts_dir_esc}':force_style='{title_style}'")

        # Always write the filter graph to a script file and use
        # -filter_complex_script so Windows never interprets special characters
        # (&H colours, Unicode text, semicolons, single-quotes) on the command line.
        fc_script_name = f"job_{job_id}_fc.txt"
        fc_script_path = os.path.join(DOWNLOADS_DIR, fc_script_name)

        render_quality = list(VIDEO_QUALITY)
        if gpu_mode == 'auto':
            selected_gpu = select_auto_gpu_encoder()
            if selected_gpu:
                render_quality = list(GPU_ENCODER_QUALITY[selected_gpu])
                update_job(job_id, log=f"auto GPU mode selected {selected_gpu}")
            else:
                update_job(job_id, log="auto GPU mode selected but no supported encoder found, using CPU")
                flash('No supported GPU encoder found; using CPU encoder instead.', 'warning')
        elif gpu_mode in GPU_ENCODER_QUALITY:
            if ffmpeg_supports_encoder(gpu_mode) and _probe_encoder_works(gpu_mode):
                render_quality = list(GPU_ENCODER_QUALITY[gpu_mode])
                update_job(job_id, log=f"using GPU encoder {gpu_mode}")
            else:
                update_job(job_id, log=f"GPU encoder {gpu_mode} unavailable, falling back to CPU")
                flash(f'GPU encoder {gpu_mode} unavailable; using CPU encoder instead.', 'warning')
        # ── preview mode: use ultrafast preset & lower quality ──────────
        if preview_mode:
            # Override with fast preview settings
            render_quality = [
                '-c:v', 'libx264', '-crf', '28', '-preset', 'ultrafast',
                '-g', '30', '-keyint_min', '30', '-sc_threshold', '0',
                '-pix_fmt', 'yuv420p', '-movflags', '+faststart'
            ]
            # Scale AFTER overlay/subtitles/title so n_video_filters and coordinates stay accurate
            vf_parts.append('scale=540:-2')
            update_job(job_id, log="preview mode: fast render with lower quality")
        # ── apply user export overrides ──────────────────────────────────
        export_fps = job.get('export_fps', '').strip()
        export_bitrate = job.get('export_bitrate', '').strip()
        if export_fps:
            render_quality.insert(0, '-r'); render_quality.insert(1, export_fps)
        if export_bitrate:
            render_quality.insert(0, '-b:v'); render_quality.insert(1, export_bitrate)

        orig_video_path = os.path.join(DOWNLOADS_DIR, orig_video)
        video_has_audio = has_audio_stream(orig_video_path)
        orig_duration = get_video_duration(orig_video_path)
        try:
            speed_for_est = float(video_speed)
        except (ValueError, TypeError):
            speed_for_est = 1.0
        expected_duration = estimate_render_duration(
            orig_duration,
            trim_start_sec,
            trim_end_sec,
            trim_in_start_sec,
            trim_in_end_sec,
            speed_val=speed_for_est,
        )

        cmd, fc_generated = build_editor_ffmpeg_cmd(
            orig_video=orig_video,
            new_video_name=new_video_name,
            overlay_path=overlay_path if has_overlay else None,
            overlay_x=overlay_x,
            overlay_y=overlay_y,
            overlay_w=overlay_w,
            overlay_h=overlay_h,
            vf_parts=vf_parts,
            n_video_filters=n_video_filters,
            audio_filters=audio_filters,
            render_quality=render_quality,
            fc_script_name=fc_script_name,
            fc_script_path=fc_script_path,
            trim_start_sec=trim_start_sec,
            trim_end_sec=trim_end_sec,
            trim_in_start_sec=trim_in_start_sec,
            trim_in_end_sec=trim_in_end_sec,
            video_has_audio=video_has_audio,
            use_fc_script=ffmpeg_supports_filter_complex_script(),
        )
        if trim_in_start_sec is not None and trim_in_end_sec is not None and trim_in_end_sec > trim_in_start_sec:
            update_job(job_id, log=f"mid-video cut: remove {trim_in_start_sec:.1f}s–{trim_in_end_sec:.1f}s")
        if fc_generated:
            label = "overlay after transform" if has_overlay else "no overlay"
            update_job(job_id, log=f"filter_complex ({label}): {fc_generated}")

        temp_files = [p for p in (patched_ass, title_ass_path, fc_script_path if fc_generated else None) if p]
        update_job(
            job_id,
            render_status='rendering',
            render_progress=0,
            render_error='',
            render_preview=preview_mode,
            log=f"ffmpeg: {' '.join(cmd)}",
        )
        job_cancel_events[f"render:{job_id}"] = threading.Event()
        threading.Thread(
            target=_run_editor_render,
            kwargs=dict(
                job_id=job_id,
                cmd=cmd,
                new_video_name=new_video_name,
                expected_duration=expected_duration,
                preview_mode=preview_mode,
                temp_files=temp_files,
            ),
            daemon=True,
        ).start()

        if _is_ajax_request():
            return jsonify({
                'ok': True,
                'status': 'rendering',
                'job_id': job_id,
                'preview': preview_mode,
            }), 202
        flash('Render started in background…', 'info')
        return redirect(url_for('editor', job_id=job_id))

    sorted_fonts = sorted(
        font_manager.FONT_MAP.keys(),
        key=lambda name: (0 if name == 'Inter' else 1 if name == 'Inter Bold' else 2, name)
    )
    font_faces = []
    fonts_dir_abs = os.path.abspath(FONTS_DIR)
    _var_cache = {}  # cache is_variable_font results per path
    for font_name, font_path in font_manager.FONT_MAP.items():
        abs_path = os.path.abspath(font_path)
        if not abs_path.startswith(fonts_dir_abs):
            continue
        font_file = os.path.basename(abs_path)
        if not font_file:
            continue
        ext = os.path.splitext(font_file)[1].lower()
        font_fmt = 'opentype' if ext == '.otf' else 'truetype'

        # Detect variable vs static so the browser handles weight correctly
        if abs_path not in _var_cache:
            _var_cache[abs_path] = is_variable_font(abs_path)
        is_var = _var_cache[abs_path]

        face = {
            'name': font_name,
            'url': url_for('serve_font', filename=font_file),
            'format': font_fmt,
            'variable': is_var,
        }
        font_faces.append(face)
    return render_template('editor.html', job=job, srt_content=srt_text,
                           job_key=job_id, font_list=sorted_fonts,
                           font_faces=font_faces,
                           templates=get_all_templates())


@login_required
def editor_render_status(job_id):
    """Return current editor render status & progress for polling fallback."""
    with jobs_lock:
        job = dict(active_jobs.get(job_id) or {})
    if not job:
        return jsonify({'ok': False, 'error': 'Job not found'}), 404
    return jsonify({
        'ok': True,
        'job_id': job_id,
        'render_status': job.get('render_status', 'idle'),
        'render_progress': job.get('render_progress', 0),
        'render_error': job.get('render_error', ''),
        'render_preview': bool(job.get('render_preview')),
        'video': job.get('video'),
        'log': (job.get('log') or [])[-20:],
    })


@login_required
def editor_cancel_render(job_id):
    """Cancel an active background editor render."""
    request_cancel(job_id)
    return jsonify({'ok': True, 'job_id': job_id})


@login_required
def editor_generate_metadata(job_id):
    """Generate YouTube title/description/chapters or highlight proposals from SRT."""
    with jobs_lock:
        job = dict(active_jobs.get(job_id) or {})
    if not job:
        return jsonify({'ok': False, 'error': 'Job not found'}), 404

    srt_name = job.get('srt')
    srt_path = os.path.join(DOWNLOADS_DIR, srt_name) if srt_name else ''
    if not srt_path or not os.path.isfile(srt_path):
        return jsonify({'ok': False, 'error': 'No SRT subtitles available for this project'}), 400

    with open(srt_path, encoding='utf-8') as f:
        srt_text = f.read().strip()
    if not srt_text:
        return jsonify({'ok': False, 'error': 'SRT file is empty'}), 400

    data = request.get_json(silent=True) or {}
    mode = data.get('mode', 'metadata')
    api_key = (data.get('gemini_api_key') or '').strip() or None

    try:
        from _generate_subtitles import analyze_highlights, generate_youtube_metadata
        if mode == 'highlights':
            result = analyze_highlights(srt_text, api_key=api_key)
        else:
            result = generate_youtube_metadata(srt_text, api_key=api_key)
        return jsonify({'ok': True, 'mode': mode, 'result': result})
    except Exception as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 500


def trigger_render_from_job(job_id: str, preview_mode: bool = False, webhook_url: str | None = None) -> tuple[bool, str]:
    """Start a background editor render using the project's stored settings (for API v1)."""
    with jobs_lock:
        raw_job = active_jobs.get(job_id)
        if not raw_job or 'video' not in raw_job:
            return False, 'project has no video to render'
        if raw_job.get('render_status') == 'rendering':
            return False, 'render is already in progress'
        base_video = raw_job.get('base_video') or raw_job['video']
        raw_job['base_video'] = base_video
        job = dict(raw_job)

    orig_video = os.path.basename(base_video)
    orig_video_path = os.path.join(DOWNLOADS_DIR, orig_video)
    if not os.path.exists(orig_video_path):
        return False, 'source video file missing on disk'

    new_video_name = f"job_{job_id}_final.mp4"
    fc_script_name = f"job_{job_id}_fc.txt"
    fc_script_path = os.path.join(DOWNLOADS_DIR, fc_script_name)

    srt_name = job.get('srt') or ''
    srt_path = os.path.join(DOWNLOADS_DIR, srt_name) if srt_name else ''
    has_srt = bool(srt_path and os.path.exists(srt_path) and os.path.getsize(srt_path) > 0)
    overlay_path = resolve_overlay_path(job.get('overlay'))
    has_overlay = bool(overlay_path)

    vf_parts = []
    audio_filters = []
    if job.get('audio_loudnorm'):
        audio_filters.append('loudnorm=I=-14:TP=-1.5:LRA=11')

    fonts_dir_esc = FONTS_DIR.replace('\\', '/').replace(':', '\\:')
    patched_ass = None
    if has_srt:
        ass_name = job.get('ass', '')
        ass_path = os.path.join(DOWNLOADS_DIR, ass_name) if ass_name else ''
        if ass_name and os.path.isfile(ass_path):
            with open(ass_path, 'r', encoding='utf-8') as _af:
                ass_content = _af.read()
            hl_hex = html_to_ass_color(job.get('sub_highlight_color', '#ffff00'))[4:10]
            hl_fg = html_to_ass_color(job.get('sub_highlight_text_color', '#000000'))[4:10]
            op = int(job.get('sub_highlight_opacity', '100') or 100)
            hl_alpha = format(int(255 * (1 - max(0, min(100, op)) / 100)), '02X')
            vid_w, vid_h = get_video_size(orig_video_path)
            ass_content = patch_ass_for_render(
                ass_content,
                hl_hex=hl_hex, hl_fg=hl_fg, hl_alpha=hl_alpha,
                border_px=str(job.get('sub_hl_box', '16')),
                word_spacing=float(job.get('sub_word_spacing', 0) or 0),
                letter_spacing=float(job.get('sub_letter_spacing', 0) or 0),
                line_spacing=int(float(job.get('sub_line_spacing', 0) or 0)),
                font_size=int(job.get('sub_size', '18') or 18),
                margin_v=int(job.get('sub_y', '30') or 30),
                video_width=vid_w, video_height=vid_h,
            )
            patched_ass = os.path.join(DOWNLOADS_DIR, f"job_{job_id}_patched.ass")
            with open(patched_ass, 'w', encoding='utf-8', newline='\n') as _af:
                _af.write(ass_content)
            ass_abs = patched_ass.replace('\\', '/').replace(':', '\\:')
            sub_font = job.get('sub_font', 'Inter')
            sub_size = job.get('sub_size', '18')
            sub_y = job.get('sub_y', '30')
            sub_style = (
                f"FontName={sub_font},FontSize={sub_size},"
                f"PrimaryColour={html_to_ass_color(job.get('sub_color', '#ffffff'))},"
                f"OutlineColour={html_to_ass_color(job.get('sub_stroke_color', '#000000'))},"
                f"Outline={job.get('sub_outline_w', '2')},Alignment=2,MarginL=0,MarginR=0,MarginV={sub_y}"
            )
            vf_parts.append(f"subtitles='{ass_abs}':fontsdir='{fonts_dir_esc}':force_style='{sub_style}'")

    render_quality = list(VIDEO_QUALITY)
    if preview_mode:
        render_quality = [
            '-c:v', 'libx264', '-crf', '28', '-preset', 'ultrafast',
            '-g', '30', '-keyint_min', '30', '-sc_threshold', '0',
            '-pix_fmt', 'yuv420p', '-movflags', '+faststart',
        ]
        vf_parts.append('scale=540:-2')
    else:
        gpu_enc = select_auto_gpu_encoder()
        if gpu_enc:
            render_quality = list(GPU_ENCODER_QUALITY[gpu_enc])

    cmd, fc_generated = build_editor_ffmpeg_cmd(
        orig_video=orig_video,
        new_video_name=new_video_name,
        overlay_path=overlay_path if has_overlay else None,
        overlay_x=job.get('overlay_x', '10'),
        overlay_y=job.get('overlay_y', '10'),
        overlay_w=job.get('overlay_w', '150'),
        overlay_h=job.get('overlay_h', '150'),
        vf_parts=vf_parts,
        n_video_filters=0,
        audio_filters=audio_filters,
        render_quality=render_quality,
        fc_script_name=fc_script_name,
        fc_script_path=fc_script_path,
        trim_start_sec=None, trim_end_sec=None,
        trim_in_start_sec=None, trim_in_end_sec=None,
        video_has_audio=has_audio_stream(orig_video_path),
        use_fc_script=ffmpeg_supports_filter_complex_script(),
    )

    temp_files = [p for p in (patched_ass, fc_script_path if fc_generated else None) if p]
    update_job(
        job_id,
        render_status='rendering',
        render_progress=0,
        render_error='',
        render_preview=preview_mode,
        log=f"api render started: {' '.join(cmd)}",
    )
    job_cancel_events[f"render:{job_id}"] = threading.Event()
    threading.Thread(
        target=_run_editor_render,
        kwargs=dict(
            job_id=job_id,
            cmd=cmd,
            new_video_name=new_video_name,
            expected_duration=get_video_duration(orig_video_path),
            preview_mode=preview_mode,
            temp_files=temp_files,
            webhook_url=webhook_url,
        ),
        daemon=True,
    ).start()
    return True, 'rendering'


@login_required
def editor_translate_srt(job_id):
    """Translate a project's SRT subtitles into a target language via Gemini."""
    with jobs_lock:
        job = dict(active_jobs.get(job_id) or {})
    if not job:
        return jsonify({'ok': False, 'error': 'Job not found'}), 404

    data = request.get_json(silent=True) or {}
    target_lang = (data.get('target_language') or 'en').strip() or 'en'
    srt_text = (data.get('srt_text') or '').strip()
    if not srt_text:
        srt_name = job.get('srt')
        srt_path = os.path.join(DOWNLOADS_DIR, srt_name) if srt_name else ''
        if srt_path and os.path.isfile(srt_path):
            with open(srt_path, encoding='utf-8') as f:
                srt_text = f.read().strip()
    if not srt_text:
        return jsonify({'ok': False, 'error': 'No SRT subtitles available'}), 400

    try:
        from _generate_subtitles import translate_srt
        translated = translate_srt(srt_text, target_language=target_lang,
                                   api_key=(data.get('gemini_api_key') or '').strip() or None)
        if data.get('save', True) and job.get('srt'):
            srt_path = os.path.join(DOWNLOADS_DIR, job['srt'])
            with open(srt_path, 'w', encoding='utf-8', newline='\n') as f:
                f.write(translated + '\n')
            ass_name = os.path.splitext(job['srt'])[0] + '.ass'
            srt_to_ass(translated, os.path.join(DOWNLOADS_DIR, ass_name))
            with jobs_lock:
                active_jobs[job_id]['ass'] = ass_name
                save_job(job_id)
        return jsonify({'ok': True, 'target_language': target_lang, 'srt_text': translated})
    except Exception as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 500


def register(app):
    """Attach the routes to ``app`` (endpoint names = function names)."""
    app.add_url_rule('/editor/<job_id>', methods=['GET', 'POST'], view_func=editor)
    app.add_url_rule('/editor/<job_id>/status', methods=['GET'], view_func=editor_render_status)
    app.add_url_rule('/editor/<job_id>/cancel', methods=['POST'], view_func=editor_cancel_render)
    app.add_url_rule('/editor/<job_id>/metadata', methods=['POST'], view_func=editor_generate_metadata)
    app.add_url_rule('/editor/<job_id>/translate', methods=['POST'], view_func=editor_translate_srt)
