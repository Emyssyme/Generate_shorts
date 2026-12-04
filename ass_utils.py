"""Colour helpers and SRT/title -> ASS conversion."""
import re


def html_to_ass_color(html_color: str) -> str:
    """Convert #RRGGBB HTML colour to ASS &H00BBGGRR format."""
    h = html_color.lstrip('#')
    try:
        r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    except (ValueError, IndexError):
        return '&H00FFFFFF'
    return f'&H00{b:02X}{g:02X}{r:02X}'


def html_to_drawtext_color(html_color: str) -> str:
    """Convert #RRGGBB to ffmpeg drawtext colour 0xRRGGBB."""
    return '0x' + html_color.lstrip('#').upper()


def srt_to_ass(srt_content: str, ass_path: str):
    """Convert SRT content to an ASS file with per-word karaoke highlighting.

    Word timing is computed **proportionally** within each SRT entry so
    the rendered video matches the canvas preview exactly.  Each entry
    is split into words, and each word gets its own Dialogue event with
    ``##HLBG##`` / ``##HLFG##`` / ``##BORD##`` placeholders that are
    replaced at render time with the user's chosen colours.

    This function is called whenever the user edits the SRT by hand.
    """
    header = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,48,&H0000FFFF,&H00FFFFFF,&H00000000,&H00000000,1,0,0,0,100,100,0,0,1,2,0,2,10,10,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    def _to_sec(ts):
        """Convert HH:MM:SS.mmm or HH:MM:SS,mmm to seconds."""
        ts = ts.replace(',', '.')
        h, m, s = ts.split(':')
        return int(h) * 3600 + int(m) * 60 + float(s)

    def _ass_ts(sec):
        """Convert seconds to ASS timestamp H:MM:SS.cc."""
        total = int(sec)
        h, rem = divmod(total, 3600)
        m, s = divmod(rem, 60)
        cs = int((sec - total) * 100)
        return f"{h}:{m:02d}:{s:02d}.{cs:02d}"

    blocks = re.split(r"\n\s*\n", srt_content.strip())
    lines_out = [header]

    for block in blocks:
        block = block.strip()
        if not block:
            continue
        parts = block.split("\n")
        if len(parts) < 3:
            continue
        ts_match = re.match(
            r"(\d{2}:\d{2}:\d{2}[,.]\d{3})\s*-->\s*(\d{2}:\d{2}:\d{2}[,.]\d{3})",
            parts[1])
        if not ts_match:
            continue
        seg_start = _to_sec(ts_match.group(1))
        seg_end = _to_sec(ts_match.group(2))
        seg_duration = seg_end - seg_start
        if seg_duration <= 0:
            continue

        # Preserve explicit line breaks within each SRT entry
        raw_lines = [re.sub(r"\s+", " ", ln).strip() for ln in parts[2:] if ln.strip()]
        if not raw_lines:
            continue
        line_words = [ln.split() for ln in raw_lines]
        line_words = [lw for lw in line_words if lw]
        if not line_words:
            continue
        word_count = sum(len(lw) for lw in line_words)
        word_duration = seg_duration / word_count

        # Generate one Dialogue event per word with proportional timing
        for wi in range(word_count):
            ev_start = seg_start + wi * word_duration
            ev_end = seg_start + (wi + 1) * word_duration
            if ev_end - ev_start < 0.02:
                continue

            # Build multi-line text with highlight on the current word
            rendered_lines = []
            global_idx = 0
            for lw in line_words:
                word_parts = []
                for w_text in lw:
                    if global_idx == wi:
                        word_parts.append(
                            f"{{\\3c&H##HLBG##&\\3a&H##HLALPHA##&\\bord##BORD##\\1c&H##HLFG##&}}"
                            f"{w_text}"
                            f"{{\\r}}"
                        )
                    else:
                        word_parts.append(w_text)
                    global_idx += 1
                rendered_lines.append(" ".join(word_parts))

            line_text = "\\N".join(rendered_lines)
            lines_out.append(
                f"Dialogue: 0,{_ass_ts(ev_start)},{_ass_ts(ev_end)},"
                f"Default,,0,0,0,,{line_text}")

    content = "\n".join(lines_out) + "\n"
    with open(ass_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)


def _apply_word_spacing_to_ass_text(text: str, word_spacing: float, letter_spacing: float) -> str:
    """Replace inter-word spaces outside ASS override tags with spaced gaps."""
    if not word_spacing:
        return text
    space_tag = f"{{\\fsp{letter_spacing + word_spacing:g}}} {{\\fsp{letter_spacing:g}}}"
    out = []
    in_tag = False
    for ch in text:
        if ch == '{':
            in_tag = True
            out.append(ch)
        elif ch == '}':
            in_tag = False
            out.append(ch)
        elif ch == ' ' and not in_tag:
            out.append(space_tag)
        else:
            out.append(ch)
    return ''.join(out)


_SPEAKER_PALETTE_BBGGRR = ('00FFFF', 'FF99FF', '80FF80', 'FFFF80')

_EMOJI_KEYWORDS = (
    (('hristos', 'dumnezeu', 'domn', 'rugăciune', 'credinț', 'biblie', 'biseric', 'god', 'pray'), '🙏'),
    (('telefon', 'ecran', 'screen', 'phone', 'app'), '📱'),
    (('foc', 'putere', 'flacăra', 'fire', 'power'), '🔥'),
    (('inim', 'iubir', 'dragoste', 'love', 'heart'), '❤️'),
    (('timp', 'minut', 'ceas', 'oră', 'time', 'minute'), '⏳'),
    (('capcan', 'atenție', 'pericol', 'ispit', 'warning', 'trap'), '⚠️'),
    (('bani', 'bogat', 'cost', 'money', 'rich'), '💰'),
    (('cheie', 'secret', 'răspuns', 'key', 'truth'), '🔑'),
    (('copil', 'famili', 'casă', 'child', 'family'), '🏡'),
)


def _pick_emoji_for_text(text: str) -> str:
    low = re.sub(r'\{[^}]*\}', '', text or '').lower()
    for keywords, emoji in _EMOJI_KEYWORDS:
        if any(k in low for k in keywords):
            return emoji
    return ''


def patch_ass_for_render(
    ass_content: str,
    *,
    hl_hex: str,
    hl_fg: str,
    hl_alpha: str,
    border_px: str,
    word_spacing: float = 0.0,
    letter_spacing: float = 0.0,
    line_spacing: int = 0,
    font_size: int = 48,
    margin_v: int = 30,
    video_width: int = 1080,
    video_height: int = 1920,
    style_preset: str = 'default',
) -> str:
    """Patch ASS placeholders and apply opacity, spacing, and optional style presets."""
    has_alpha_placeholder = '##HLALPHA##' in ass_content
    patched = (
        ass_content
        .replace('##HLBG##', hl_hex)
        .replace('##HLFG##', hl_fg)
        .replace('##BORD##', str(border_px))
    )
    if has_alpha_placeholder:
        patched = patched.replace('##HLALPHA##', hl_alpha)
    else:
        patched = patched.replace(
            f'\\3c&H{hl_hex}&',
            f'\\3c&H{hl_hex}&\\3a&H{hl_alpha}&',
        )

    patched = re.sub(r'^PlayResX:\s*\d+', f'PlayResX: {int(video_width)}', patched, flags=re.MULTILINE)
    patched = re.sub(r'^PlayResY:\s*\d+', f'PlayResY: {int(video_height)}', patched, flags=re.MULTILINE)

    preset = (style_preset or 'default').strip().lower()
    if not word_spacing and not line_spacing and preset == 'default':
        return patched

    out_lines = []
    lh = font_size * 1.2 + line_spacing
    cx = int(video_width) // 2
    speaker_idx = 0
    prev_plain = None

    for line in patched.splitlines():
        if line.startswith('Dialogue:'):
            parts = line.split(',', 9)
            if len(parts) == 10:
                prefix = ','.join(parts[:9]) + ','
                text = parts[9]
                plain_text = re.sub(r'\{[^}]*\}', '', text).strip()

                if preset == 'speaker_colors':
                    if prev_plain is not None and plain_text != prev_plain:
                        if re.match(r'^(-|\[\w+\]|Speaker\s*\d+:)', plain_text, re.I):
                            speaker_idx = (speaker_idx + 1) % len(_SPEAKER_PALETTE_BBGGRR)
                    prev_plain = plain_text
                    spk_hex = _SPEAKER_PALETTE_BBGGRR[speaker_idx]
                    text = text.replace(f'\\3c&H{hl_hex}&', f'\\3c&H{spk_hex}&')

                if preset == 'emoji':
                    emoji = _pick_emoji_for_text(plain_text)
                    if emoji and emoji not in text:
                        text = f"{text} {emoji}"

                pop_tag = '{\\fscx85\\fscy85\\t(0,80,\\fscx105\\fscy105)\\t(80,150,\\fscx100\\fscy100)}' if preset == 'pop_in' else ''

                if line_spacing and '\\N' in text:
                    sub_lines = text.split('\\N')
                    for li, sub_line in enumerate(sub_lines):
                        y = int(round(video_height - margin_v - (len(sub_lines) - 1 - li) * lh))
                        styled = _apply_word_spacing_to_ass_text(sub_line, word_spacing, letter_spacing)
                        out_lines.append(f"{prefix}{pop_tag}{{\\an2\\pos({cx},{y})}}{styled}")
                    continue
                styled = _apply_word_spacing_to_ass_text(text, word_spacing, letter_spacing)
                out_lines.append(f"{prefix}{pop_tag}{styled}")
                continue
        out_lines.append(line)

    trailing = '\n' if patched.endswith('\n') else ''
    return '\n'.join(out_lines) + trailing


def title_to_ass(title_text, ass_path, font_name, font_size, color, stroke_color,
                 stroke_width, bold, letter_spacing, title_x=10, title_y=80,
                 line_spacing=0, video_width=1080, video_height=1920):
    """Generate an ASS file for a static title with adjustable line-spacing.

    Each non-empty line gets its **own** Dialogue event with an explicit
    ``\\pos`` tag — no ``\\N`` newlines, no invisible spacer characters.
    Line height = font_size × 1.2 + line_spacing, matching the canvas preview.
    """
    non_empty = [l for l in title_text.split('\n') if l]
    if not non_empty:
        with open(ass_path, 'w', encoding='utf-8', newline='\n') as f:
            f.write('')
        return

    ass_color = html_to_ass_color(color)
    ass_stroke = html_to_ass_color(stroke_color)
    ass_bold_flag = 1 if bold else 0

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {video_width}
PlayResY: {video_height}
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: TitleStyle,{font_name},{font_size},{ass_color},&H00FFFFFF,{ass_stroke},&H00000000,{ass_bold_flag},0,0,0,100,100,{letter_spacing},0,1,{stroke_width},0,7,0,0,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    # One Dialogue per line — no invisible characters, no \N, just pure \pos
    lh = font_size * 1.2 + line_spacing
    dialogues = []
    for i, line in enumerate(non_empty):
        y = int(title_y + i * lh)
        dialogues.append(
            f"Dialogue: 0,0:00:00.00,99:59:59.99,TitleStyle,,0,0,0,,"
            f"{{\\an7}}{{\\pos({title_x},{y})}}{line}"
        )

    content = header + "\n".join(dialogues) + "\n"
    with open(ass_path, 'w', encoding='utf-8', newline='\n') as f:
        f.write(content)
