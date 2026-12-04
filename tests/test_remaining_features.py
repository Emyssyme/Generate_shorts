import os
import re
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import numpy as np

os.environ.setdefault("TESTING", "1")
os.environ.setdefault("SECRET_KEY", "test-secret-key-not-default")
os.environ.setdefault("ADMIN_PASS", "test-admin-pass-not-default")

import _crop_face_vertical
import _generate_subtitles
import app as app_module
import jobs
from ass_utils import patch_ass_for_render


class RemainingFeaturesTests(unittest.TestCase):
    def test_subtitle_style_presets_pop_in_speaker_colors_and_emoji(self):
        ass_in = (
            "[Script Info]\nPlayResX: 1080\nPlayResY: 1920\n\n[Events]\n"
            "Dialogue: 0,0:00:00.00,0:00:01.00,Default,,0,0,0,,{\\3c&H##HLBG##&\\3a&H##HLALPHA##&\\bord##BORD##\\1c&H##HLFG##&}- Salut{\\r} lume\n"
            "Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,{\\3c&H##HLBG##&\\3a&H##HLALPHA##&\\bord##BORD##\\1c&H##HLFG##&}- Rugăciune{\\r} zilnică\n"
        )
        pop = patch_ass_for_render(
            ass_in, hl_hex="00FFFF", hl_fg="000000", hl_alpha="00", border_px="16",
            style_preset="pop_in",
        )
        self.assertIn("\\fscx85\\fscy85\\t(0,80,\\fscx105\\fscy105)", pop)

        spk = patch_ass_for_render(
            ass_in, hl_hex="00FFFF", hl_fg="000000", hl_alpha="00", border_px="16",
            style_preset="speaker_colors",
        )
        self.assertIn("\\3c&HFF99FF&", spk)

        emo = patch_ass_for_render(
            ass_in, hl_hex="00FFFF", hl_fg="000000", hl_alpha="00", border_px="16",
            style_preset="emoji",
        )
        self.assertIn("🙏", emo)

    def test_translate_srt_and_optional_aligner_fallback(self):
        srt = "1\n00:00:00,000 --> 00:00:01,500\nSalut lume\n"
        with patch("_generate_subtitles._call_gemini_text", return_value="```srt\n1\n00:00:00,000 --> 00:00:01,500\nHello world\n```"):
            out = _generate_subtitles.translate_srt(srt, target_language="en", api_key="k")
        self.assertEqual(out, "1\n00:00:00,000 --> 00:00:01,500\nHello world")

        segs = [{"start": 0.0, "end": 1.0, "text": "hi", "words": []}]
        with patch.dict(os.environ, {"SUBTITLE_ALIGNER": "none"}):
            self.assertEqual(_generate_subtitles.refine_word_timestamps_with_aligner("a.wav", segs), segs)

    def test_split_screen_frame_and_yunet_detector(self):
        frame = np.zeros((720, 1280, 3), dtype=np.uint8)
        out = _crop_face_vertical.render_split_screen_frame(frame, (300, 300), (950, 300), 1280, 720)
        self.assertEqual(out.shape, (1920, 1080, 3))

        fake_yunet = MagicMock()
        fake_yunet.detect.return_value = (1, np.array([[100.0, 50.0, 120.0, 120.0, 0.95]]))
        boxes = _crop_face_vertical._detect_raw_faces(frame, net=None, conf_threshold=0.7, yunet_detector=fake_yunet)
        self.assertEqual(boxes, [(100, 50, 220, 170)])

    def test_editor_translate_endpoint(self):
        client = app_module.app.test_client()
        r_login = client.get("/login")
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', r_login.get_data(as_text=True)).group(1)
        client.post("/login", data={
            "csrf_token": csrf,
            "username": os.environ.get("ADMIN_USER", "admin"),
            "password": os.environ["ADMIN_PASS"],
        })

        job_id = "JTRANS_TEST"
        srt_name = "JTRANS_TEST.srt"
        srt_path = os.path.join(app_module.DOWNLOADS_DIR, srt_name)
        ass_path = os.path.join(app_module.DOWNLOADS_DIR, "JTRANS_TEST.ass")
        with open(srt_path, "w", encoding="utf-8") as f:
            f.write("1\n00:00:00,000 --> 00:00:01,000\nSalut\n")
        with jobs.jobs_lock:
            jobs.active_jobs[job_id] = {"status": "completed", "video": "v.mp4", "srt": srt_name, "log": []}

        try:
            page = client.get("/video-cut")
            csrf2 = re.search(r'name="csrf_token" value="([^"]+)"', page.get_data(as_text=True)).group(1)
            with patch("_generate_subtitles.translate_srt", return_value="1\n00:00:00,000 --> 00:00:01,000\nHello"):
                res = client.post(
                    f"/editor/{job_id}/translate",
                    headers={"X-CSRFToken": csrf2},
                    json={"target_language": "en", "save": True},
                )
            self.assertEqual(res.status_code, 200)
            self.assertIn("Hello", res.get_json()["srt_text"])
            self.assertTrue(os.path.exists(ass_path))
        finally:
            with jobs.jobs_lock:
                jobs.active_jobs.pop(job_id, None)
                jobs.save_job(job_id)
            for p in (srt_path, ass_path):
                if os.path.exists(p):
                    os.remove(p)

    def test_publish_stage_and_clickable_project_name(self):
        client = app_module.app.test_client()
        r_login = client.get("/login")
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', r_login.get_data(as_text=True)).group(1)
        client.post("/login", data={
            "csrf_token": csrf,
            "username": os.environ.get("ADMIN_USER", "admin"),
            "password": os.environ["ADMIN_PASS"],
        })

        job_id = "JSTAGE_TEST"
        with jobs.jobs_lock:
            jobs.active_jobs[job_id] = {
                "status": "completed",
                "name": "My_Cool_Clip_2026-12-04",
                "video": "v.mp4",
                "log": [],
            }
            jobs.save_job(job_id)

        try:
            page = client.get("/projects")
            html = page.get_data(as_text=True)
            self.assertIn(f'/editor/{job_id}', html)
            self.assertIn("My Cool Clip 2026-12-04", html)

            csrf2 = re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)
            r_stg = client.post(
                f"/projects/{job_id}/stage",
                headers={"X-CSRFToken": csrf2},
                json={"stage": "ready_to_publish"},
            )
            self.assertEqual(r_stg.status_code, 200)
            self.assertEqual(r_stg.get_json()["publish_stage"], "ready_to_publish")

            r_bad = client.post(
                f"/projects/{job_id}/stage",
                headers={"X-CSRFToken": csrf2},
                json={"stage": "invalid_stage"},
            )
            self.assertEqual(r_bad.status_code, 400)

            filtered = client.get("/projects?stage=ready_to_publish").get_data(as_text=True)
            self.assertIn("My Cool Clip 2026-12-04", filtered)
            filtered_other = client.get("/projects?stage=in_review").get_data(as_text=True)
            self.assertNotIn("My Cool Clip 2026-12-04", filtered_other)
        finally:
            with jobs.jobs_lock:
                jobs.active_jobs.pop(job_id, None)
                jobs.save_job(job_id)


if __name__ == "__main__":
    unittest.main()
