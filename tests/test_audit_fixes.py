import os
import re
import tempfile
import unittest
from unittest.mock import MagicMock, patch

os.environ.setdefault("TESTING", "1")
os.environ.setdefault("SECRET_KEY", "test-secret-key-not-default")
os.environ.setdefault("ADMIN_PASS", "test-admin-pass-not-default")

import _generate_subtitles
import _unsilence_files
import app as app_module
import auth
import config
from ass_utils import patch_ass_for_render, srt_to_ass
from jobs import mark_interrupted_jobs
from routes_editor import build_editor_ffmpeg_cmd


class AuditSection1Tests(unittest.TestCase):
    def setUp(self):
        auth._login_attempts.clear()

    def test_mid_cut_includes_audio_in_filter_complex_with_and_without_overlay(self):
        with tempfile.TemporaryDirectory() as tmp:
            fc_path = os.path.join(tmp, "fc.txt")
            for overlay in (None, "/tmp/logo.png"):
                cmd, fc = build_editor_ffmpeg_cmd(
                    orig_video="in.mp4",
                    new_video_name="out.mp4",
                    overlay_path=overlay,
                    overlay_x=10,
                    overlay_y=20,
                    overlay_w=100,
                    overlay_h=50,
                    vf_parts=["scale=1080:1920", "subtitles='sub.ass'"],
                    n_video_filters=1,
                    audio_filters=["volume=3.0dB"],
                    render_quality=["-c:v", "libx264"],
                    fc_script_name="fc.txt",
                    fc_script_path=fc_path,
                    trim_start_sec=None,
                    trim_end_sec=None,
                    trim_in_start_sec=5.0,
                    trim_in_end_sec=10.0,
                    video_has_audio=True,
                    use_fc_script=True,
                )
                self.assertIn("[0:a]atrim=0:5.000", fc)
                self.assertIn("atrim=10.000", fc)
                self.assertIn("[acut]volume=3.0dB[afinal]", fc)
                self.assertIn("[afinal]", cmd)
                self.assertNotIn("-af", cmd)
                self.assertNotIn("-fontsdir", cmd)

    def test_mid_cut_skips_audio_graph_when_video_has_no_audio(self):
        with tempfile.TemporaryDirectory() as tmp:
            fc_path = os.path.join(tmp, "fc.txt")
            cmd, fc = build_editor_ffmpeg_cmd(
                orig_video="silent.mp4",
                new_video_name="out.mp4",
                overlay_path=None,
                overlay_x=0,
                overlay_y=0,
                overlay_w=0,
                overlay_h=0,
                vf_parts=[],
                n_video_filters=0,
                audio_filters=[],
                render_quality=["-c:v", "libx264"],
                fc_script_name="fc.txt",
                fc_script_path=fc_path,
                trim_start_sec=None,
                trim_end_sec=None,
                trim_in_start_sec=2.0,
                trim_in_end_sec=4.0,
                video_has_audio=False,
                use_fc_script=False,
            )
            self.assertNotIn("[0:a]", fc)
            self.assertIn("0:a?", cmd)

    def test_preview_scale_runs_after_overlay_and_subtitles(self):
        with tempfile.TemporaryDirectory() as tmp:
            fc_path = os.path.join(tmp, "fc.txt")
            vf_parts = ["scale=1080:1920", "subtitles='sub.ass'", "scale=540:-2"]
            _, fc = build_editor_ffmpeg_cmd(
                orig_video="in.mp4",
                new_video_name="out.mp4",
                overlay_path="ov.png",
                overlay_x=10,
                overlay_y=20,
                overlay_w=150,
                overlay_h=150,
                vf_parts=vf_parts,
                n_video_filters=1,
                audio_filters=[],
                render_quality=["-c:v", "libx264"],
                fc_script_name="fc.txt",
                fc_script_path=fc_path,
                trim_start_sec=None,
                trim_end_sec=None,
                trim_in_start_sec=None,
                trim_in_end_sec=None,
                video_has_audio=True,
                use_fc_script=True,
            )
            self.assertIn("[0:v]scale=1080:1920[vpre]", fc)
            self.assertIn("[ovout]subtitles='sub.ass',scale=540:-2[final]", fc)

    def test_no_global_fontsdir_in_ffmpeg_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            fc_path = os.path.join(tmp, "fc.txt")
            cmd, _ = build_editor_ffmpeg_cmd(
                orig_video="in.mp4",
                new_video_name="out.mp4",
                overlay_path=None,
                overlay_x=0,
                overlay_y=0,
                overlay_w=0,
                overlay_h=0,
                vf_parts=["subtitles='sub.ass':fontsdir='/tmp/fonts'"],
                n_video_filters=0,
                audio_filters=[],
                render_quality=["-c:v", "libx264"],
                fc_script_name="fc.txt",
                fc_script_path=fc_path,
                trim_start_sec=None,
                trim_end_sec=None,
                trim_in_start_sec=None,
                trim_in_end_sec=None,
                video_has_audio=True,
                use_fc_script=True,
            )
            self.assertNotIn("-fontsdir", cmd)

    def test_srt_to_ass_and_patch_ass_apply_opacity_word_and_line_spacing(self):
        srt = "1\n00:00:00,000 --> 00:00:02,000\nFirst line\nSecond line\n"
        with tempfile.TemporaryDirectory() as tmp:
            ass_path = os.path.join(tmp, "out.ass")
            srt_to_ass(srt, ass_path)
            with open(ass_path, encoding="utf-8") as f:
                raw_ass = f.read()

        self.assertIn("\\N", raw_ass)
        self.assertIn("##HLALPHA##", raw_ass)

        patched = patch_ass_for_render(
            raw_ass,
            hl_hex="00FFFF",
            hl_fg="000000",
            hl_alpha="80",
            border_px="16",
            word_spacing=12.0,
            letter_spacing=1.0,
            line_spacing=14,
            font_size=50,
            margin_v=40,
            video_width=1080,
            video_height=1920,
        )
        self.assertIn("\\3a&H80&", patched)
        self.assertIn("{\\fsp13} {\\fsp1}", patched)
        # Line height = 50 * 1.2 + 14 = 74; bottom line y = 1920 - 40 = 1880, top = 1806
        self.assertIn("{\\an2\\pos(540,1806)}", patched)
        self.assertIn("{\\an2\\pos(540,1880)}", patched)

    def test_security_config_rejects_missing_or_default_credentials(self):
        with patch.object(config, "SECRET_KEY", "dev_key"), patch.object(config, "ADMIN_PASS", "strong"):
            with self.assertRaises(RuntimeError):
                config.validate_security_config()
        with patch.object(config, "SECRET_KEY", "strong"), patch.object(config, "ADMIN_PASS", ""):
            with self.assertRaises(RuntimeError):
                config.validate_security_config()
        with patch.object(config, "SECRET_KEY", ""), patch.object(config, "ADMIN_PASS", ""):
            with self.assertRaises(RuntimeError):
                config.validate_security_config()
        with patch.object(config, "SECRET_KEY", "s3cr3t"), patch.object(config, "ADMIN_PASS", "p@ss"):
            config.validate_security_config()

    def test_csrf_and_login_rate_limiting(self):
        client = app_module.app.test_client()
        # POST without CSRF token should be rejected with 400
        resp = client.post("/login", data={"username": "admin", "password": "wrong"})
        self.assertEqual(resp.status_code, 400)

        # Fetch login page to obtain CSRF token
        get_resp = client.get("/login")
        self.assertEqual(get_resp.status_code, 200)
        m = re.search(r'name="csrf_token" value="([^"]+)"', get_resp.get_data(as_text=True))
        self.assertIsNotNone(m)
        token = m.group(1)

        # 5 failed logins succeed with 200 (invalid creds), 6th hits 429 rate limit
        for _ in range(5):
            r = client.post("/login", data={
                "csrf_token": token,
                "username": "admin",
                "password": "wrong",
            })
            self.assertEqual(r.status_code, 200)
        r6 = client.post("/login", data={
            "csrf_token": token,
            "username": "admin",
            "password": "wrong",
        })
        self.assertEqual(r6.status_code, 429)

    def test_unsilence_does_not_use_shell_true(self):
        fake_proc = MagicMock(stderr="mean_volume: -20.0 dB")
        with patch("_unsilence_files.subprocess.run", return_value=fake_proc) as mock_run:
            lvl = _unsilence_files.get_dynamic_silence_level("my clip; rm -rf.mp4")
        self.assertEqual(lvl, "-32")
        kwargs = mock_run.call_args.kwargs
        self.assertFalse(kwargs.get("shell", False))
        self.assertIsInstance(mock_run.call_args.args[0], list)

    def test_gemini_uses_header_not_url_query_and_no_hardcoded_keys(self):
        self.assertFalse(hasattr(_generate_subtitles, "_HARDCODED_GEMINI_KEY_1"))
        self.assertFalse(hasattr(_generate_subtitles, "_HARDCODED_GEMINI_KEY_2"))
        fake_resp = MagicMock(status_code=200)
        fake_resp.json.return_value = {"candidates": [{"content": {"parts": [{"text": "[]"}]}}]}
        with tempfile.NamedTemporaryFile(suffix=".wav") as tmp:
            tmp.write(b"RIFFdata")
            tmp.flush()
            with patch.dict(os.environ, {"GOOGLE_API_KEY_1": "secret-key-123"}, clear=False), \
                 patch("_generate_subtitles.requests.post", return_value=fake_resp) as mock_post:
                _generate_subtitles._transcribe_gemini(tmp.name)
        called_url = mock_post.call_args.args[0]
        called_headers = mock_post.call_args.kwargs["headers"]
        self.assertNotIn("key=", called_url)
        self.assertEqual(called_headers.get("x-goog-api-key"), "secret-key-123")

    def test_mark_interrupted_jobs_updates_only_non_terminal(self):
        sample = {
            "j1": {"status": "running", "log": []},
            "j2": {"status": "subtitling", "log": ["step"]},
            "j3": {"status": "completed", "log": ["done"]},
        }
        changed = mark_interrupted_jobs(sample)
        self.assertTrue(changed)
        self.assertEqual(sample["j1"]["status"], "interrupted")
        self.assertEqual(sample["j2"]["status"], "interrupted")
        self.assertEqual(sample["j3"]["status"], "completed")
        self.assertIn("interrupted", sample["j1"]["log"][-1])


if __name__ == "__main__":
    unittest.main()
