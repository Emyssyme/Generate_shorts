import os
import re
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("TESTING", "1")
os.environ.setdefault("SECRET_KEY", "test-secret-key-not-default")
os.environ.setdefault("ADMIN_PASS", "test-admin-pass-not-default")
os.environ.setdefault("API_TOKEN", "test-api-token")

import _crop_face_vertical
import _generate_subtitles
import _unsilence_files
import api_v1
import app as app_module
import ass_utils
import db
import jobs


class Sections3To5Tests(unittest.TestCase):
    def _login_client(self):
        client = app_module.app.test_client()
        r = client.get("/login")
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', r.get_data(as_text=True)).group(1)
        client.post("/login", data={
            "csrf_token": csrf,
            "username": os.environ.get("ADMIN_USER", "admin"),
            "password": os.environ["ADMIN_PASS"],
        })
        return client

    def test_ass_utils_colors_and_title_to_ass(self):
        self.assertEqual(ass_utils.html_to_ass_color("#ff8000"), "&H000080FF")
        self.assertEqual(ass_utils.html_to_ass_color("bad"), "&H00FFFFFF")
        self.assertEqual(ass_utils.html_to_drawtext_color("#12ab34"), "0x12AB34")
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "title.ass")
            ass_utils.title_to_ass(
                "Line 1\nLine 2", p, "Inter", 48, "#ffffff", "#000000", 2, True, 1.5,
                title_x=20, title_y=100, line_spacing=10, video_width=1080, video_height=1920,
            )
            txt = open(p, encoding="utf-8").read()
            self.assertIn("PlayResX: 1080", txt)
            self.assertIn("{\\an7}{\\pos(20,100)}Line 1", txt)
            # lh = 48 * 1.2 + 10 = 67.6 -> y = 167
            self.assertIn("{\\an7}{\\pos(20,167)}Line 2", txt)

    def test_real_word_timings_and_filler_removal(self):
        segs = [{
            "start": 0.0,
            "end": 2.0,
            "text": "ăă salut uh lume",
            "words": [
                {"word": "ăă", "start": 0.0, "end": 0.3},
                {"word": "salut", "start": 0.4, "end": 0.9},
                {"word": "uh", "start": 1.0, "end": 1.2},
                {"word": "lume", "start": 1.3, "end": 1.9},
            ],
        }]
        cleaned = _generate_subtitles.filter_filler_words(segs)
        self.assertEqual(len(cleaned), 1)
        self.assertEqual(cleaned[0]["text"], "salut lume")
        self.assertEqual(len(cleaned[0]["words"]), 2)

        timings = _generate_subtitles._resolve_word_timings(
            ["salut", "lume"], cleaned[0]["start"], cleaned[0]["end"], cleaned[0]["words"]
        )
        self.assertAlmostEqual(timings[0][0], 0.4)
        self.assertAlmostEqual(timings[0][1], 0.9)
        self.assertAlmostEqual(timings[1][0], 1.3)
        self.assertAlmostEqual(timings[1][1], 1.9)

    def test_unsilence_compute_kept_intervals(self):
        kept = _unsilence_files.compute_kept_intervals(10.0, [(2.0, 4.0), (7.0, 8.0)], padding=0.15)
        self.assertEqual(len(kept), 3)
        self.assertAlmostEqual(kept[0][0], 0.0)
        self.assertAlmostEqual(kept[0][1], 2.15)
        self.assertAlmostEqual(kept[1][0], 3.85)
        self.assertAlmostEqual(kept[1][1], 7.15)
        self.assertAlmostEqual(kept[2][0], 7.85)
        self.assertAlmostEqual(kept[2][1], 10.0)

    def test_smooth_centers_resets_at_scene_cuts(self):
        # Scene 1 at x=100, Scene 2 jumps to x=900 at frame 10
        centers = [(100, 500)] * 10 + [(900, 500)] * 10
        smoothed = _crop_face_vertical.smooth_centers_by_scene(centers, [10], window_size=5)
        # Because smoothing resets at cut=10, frame 9 stays 100 and frame 10 stays 900
        self.assertEqual(smoothed[9][0], 100)
        self.assertEqual(smoothed[10][0], 900)

    def test_health_and_api_v1_preset_and_render(self):
        client = app_module.app.test_client()
        h = client.get("/health")
        self.assertEqual(h.status_code, 200)
        h_api = client.get("/api/v1/health")
        self.assertEqual(h_api.status_code, 200)
        self.assertEqual(h_api.get_json()["status"], "healthy")

        job_id = "JAPI_TEST"
        with jobs.jobs_lock:
            jobs.active_jobs[job_id] = {"status": "completed", "video": "clip.mp4", "log": []}

        try:
            with patch.object(api_v1, "API_TOKEN", "test-api-token"), \
                 patch.object(api_v1, "get_template", return_value={"title_font": "Inter", "sub_size": "24"}), \
                 patch.object(api_v1, "trigger_render_from_job", return_value=(True, "rendering")):
                r_unauth = client.post(f"/api/v1/projects/{job_id}/preset", json={"preset": "Demo"})
                self.assertEqual(r_unauth.status_code, 401)

                headers = {"Authorization": "Bearer test-api-token"}
                r_preset = client.post(f"/api/v1/projects/{job_id}/preset", headers=headers, json={"preset": "Demo"})
                self.assertEqual(r_preset.status_code, 200)
                with jobs.jobs_lock:
                    self.assertEqual(jobs.active_jobs[job_id]["sub_size"], "24")

                r_render = client.post(f"/api/v1/projects/{job_id}/render", headers=headers, json={"preview": True})
                self.assertEqual(r_render.status_code, 202)
                self.assertEqual(r_render.get_json()["preview"], True)
        finally:
            with jobs.jobs_lock:
                jobs.active_jobs.pop(job_id, None)
                jobs.save_job(job_id)

    def test_projects_rename_duplicate_and_bulk_delete(self):
        client = self._login_client()
        page = client.get("/projects")
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.get_data(as_text=True)).group(1)

        with jobs.jobs_lock:
            jobs.active_jobs["JP1"] = {"status": "completed", "name": "Alpha", "log": []}
            jobs.save_job("JP1")

        try:
            r_search = client.get("/projects?q=Alpha&status=completed")
            self.assertEqual(r_search.status_code, 200)
            self.assertIn("Alpha", r_search.get_data(as_text=True))

            r_ren = client.post("/rename_project/JP1", data={"csrf_token": csrf, "name": "Beta"})
            self.assertEqual(r_ren.status_code, 302)
            with jobs.jobs_lock:
                self.assertEqual(jobs.active_jobs["JP1"]["name"], "Beta")

            r_dup = client.post("/duplicate_project/JP1", data={"csrf_token": csrf})
            self.assertEqual(r_dup.status_code, 302)
            with jobs.jobs_lock:
                dup_ids = [jid for jid, j in jobs.active_jobs.items() if j.get("name") == "Beta_copy"]
            self.assertEqual(len(dup_ids), 1)

            r_bulk = client.post("/projects/bulk-delete", data={
                "csrf_token": csrf,
                "job_ids": ["JP1", dup_ids[0]],
            })
            self.assertEqual(r_bulk.status_code, 302)
            with jobs.jobs_lock:
                self.assertNotIn("JP1", jobs.active_jobs)
                self.assertNotIn(dup_ids[0], jobs.active_jobs)
        finally:
            for jid in list(jobs.active_jobs):
                if jobs.active_jobs[jid].get("name") in ("Alpha", "Beta", "Beta_copy"):
                    jobs.remove_job(jid)


if __name__ == "__main__":
    unittest.main()
