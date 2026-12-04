import json
import os
import re
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

os.environ.setdefault("TESTING", "1")
os.environ.setdefault("SECRET_KEY", "test-secret-key-not-default")
os.environ.setdefault("ADMIN_PASS", "test-admin-pass-not-default")

import app as app_module
import db
import jobs
import pipeline
from routes_editor import _run_editor_render, estimate_render_duration


class Phase2ArchitectureTests(unittest.TestCase):
    def test_sqlite_jobs_migration_from_json_and_save_job(self):
        with tempfile.TemporaryDirectory() as tmp:
            json_path = os.path.join(tmp, "jobs.json")
            db_path = os.path.join(tmp, "jobs.db")
            with open(json_path, "w", encoding="utf-8") as f:
                json.dump({
                    "J1": {"status": "completed", "name": "clip1"},
                    "J2": {"status": "running", "render_status": "rendering"},
                }, f)

            loaded = jobs.load_jobs(db_path=db_path, json_path=json_path)
            self.assertEqual(set(loaded.keys()), {"J1", "J2"})
            self.assertTrue(jobs.mark_interrupted_jobs(loaded))
            self.assertEqual(loaded["J2"]["status"], "interrupted")
            self.assertEqual(loaded["J2"]["render_status"], "interrupted")

            with patch.dict(jobs.active_jobs, {"J1": loaded["J1"]}, clear=False), \
                 patch.dict(jobs._job_fingerprints, {}, clear=False):
                jobs.save_job("J1", db_path=db_path)
                conn = sqlite3.connect(db_path)
                row = conn.execute("SELECT data FROM jobs WHERE id = 'J1'").fetchone()
                conn.close()
                self.assertIsNotNone(row)
                self.assertEqual(json.loads(row[0])["name"], "clip1")

    def test_cache_distinguishes_subtitle_method_and_language_and_migrates_old_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_db = os.path.join(tmp, "cache.db")
            # Simulate legacy cache schema without subtitle_method / language
            conn = sqlite3.connect(cache_db)
            conn.execute('''
                CREATE TABLE cache (
                    url TEXT, start TEXT, end TEXT, video TEXT, srt TEXT,
                    skip_unsilence INTEGER DEFAULT 0,
                    skip_cropping INTEGER DEFAULT 0,
                    skip_subtitles INTEGER DEFAULT 0,
                    UNIQUE(url, start, end, skip_unsilence, skip_cropping, skip_subtitles)
                )
            ''')
            conn.execute(
                "INSERT INTO cache VALUES ('https://yt/1', '0', '10', 'legacy.mp4', 'legacy.srt', 0, 0, 0)"
            )
            conn.commit()
            conn.close()

            db.init_cache(db_path=cache_db)
            self.assertEqual(
                db.find_cache('https://yt/1', '0', '10', subtitle_method='auto', language='ro', db_path=cache_db),
                ('legacy.mp4', 'legacy.srt'),
            )
            self.assertIsNone(
                db.find_cache('https://yt/1', '0', '10', subtitle_method='whisper', language='ro', db_path=cache_db)
            )
            db.store_cache(
                'https://yt/1', '0', '10', 'whisper.mp4', 'whisper.srt',
                subtitle_method='whisper', language='en', db_path=cache_db,
            )
            self.assertEqual(
                db.find_cache('https://yt/1', '0', '10', subtitle_method='whisper', language='en', db_path=cache_db),
                ('whisper.mp4', 'whisper.srt'),
            )
            # skip_subtitles=True with srt=None should still cache the video
            db.store_cache(
                'https://yt/2', '0', '15', 'nosub.mp4', None,
                skip_subtitles=True, subtitle_method='google', db_path=cache_db,
            )
            self.assertEqual(
                db.find_cache('https://yt/2', '0', '15', skip_subtitles=True, subtitle_method='whisper', db_path=cache_db),
                ('nosub.mp4', None),
            )

    def test_cleanup_intermediate_files_keeps_final_outputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            cut_p = os.path.join(tmp, "job_cut.mp4")
            unsil_p = os.path.join(tmp, "job_unsilenced.mp4")
            final_p = os.path.join(tmp, "job_processed.mp4")
            for p in (cut_p, unsil_p, final_p):
                with open(p, "wb") as f:
                    f.write(b"data")

            pipeline.cleanup_intermediate_files([cut_p, unsil_p, final_p], keep_paths=[final_p])
            self.assertFalse(os.path.exists(cut_p))
            self.assertFalse(os.path.exists(unsil_p))
            self.assertTrue(os.path.exists(final_p))

    def test_estimate_render_duration_accounts_for_trims_and_speed(self):
        dur = estimate_render_duration(
            orig_duration=60.0,
            trim_start_sec=10.0,
            trim_end_sec=50.0,
            trim_in_start_sec=5.0,
            trim_in_end_sec=15.0,
            speed_val=1.5,
        )
        # (50 - 10) - (15 - 5) = 30s / 1.5 = 20s
        self.assertAlmostEqual(dur, 20.0)

    def test_background_editor_render_streams_progress_and_cleans_temp_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            temp_fc = os.path.join(tmp, "fc.txt")
            with open(temp_fc, "w") as f:
                f.write("[0:v]null[vout]")

            job_id = "JTEST_RENDER"
            out_name = "job_JTEST_RENDER_final.mp4"
            out_path = os.path.join(app_module.DOWNLOADS_DIR, out_name)
            with open(out_path, "wb") as f:
                f.write(b"x" * 2048)

            fake_proc = MagicMock()
            fake_proc.stdout = iter([
                "out_time_us=5000000\n",
                "out_time_us=10000000\n",
                "progress=end\n",
            ])
            fake_proc.stderr = iter([])
            fake_proc.poll.return_value = 0
            fake_proc.wait.return_value = 0

            with jobs.jobs_lock:
                jobs.active_jobs[job_id] = {"status": "completed", "video": "orig.mp4", "log": []}

            try:
                with patch("routes_editor.subprocess.Popen", return_value=fake_proc):
                    _run_editor_render(
                        job_id=job_id,
                        cmd=["ffmpeg", "-i", "orig.mp4", out_name],
                        new_video_name=out_name,
                        expected_duration=10.0,
                        preview_mode=False,
                        temp_files=[temp_fc],
                    )
                with jobs.jobs_lock:
                    j = dict(jobs.active_jobs[job_id])
                self.assertEqual(j["render_status"], "completed")
                self.assertEqual(j["render_progress"], 100)
                self.assertEqual(j["video"], out_name)
                self.assertFalse(os.path.exists(temp_fc))
            finally:
                with jobs.jobs_lock:
                    jobs.active_jobs.pop(job_id, None)
                    jobs.save_job(job_id)
                if os.path.exists(out_path):
                    os.remove(out_path)

    def test_editor_status_and_cancel_endpoints(self):
        client = app_module.app.test_client()
        get_login = client.get("/login")
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', get_login.get_data(as_text=True)).group(1)
        client.post("/login", data={
            "csrf_token": csrf,
            "username": os.environ.get("ADMIN_USER", "admin"),
            "password": os.environ["ADMIN_PASS"],
        })

        job_id = "JTEST_STATUS"
        with jobs.jobs_lock:
            jobs.active_jobs[job_id] = {
                "status": "completed",
                "video": "clip.mp4",
                "render_status": "rendering",
                "render_progress": 42,
                "log": [],
            }
        try:
            r = client.get(f"/editor/{job_id}/status")
            self.assertEqual(r.status_code, 200)
            payload = r.get_json()
            self.assertEqual(payload["render_status"], "rendering")
            self.assertEqual(payload["render_progress"], 42)

            # Cancel requires CSRF token
            r_no_csrf = client.post(f"/editor/{job_id}/cancel")
            self.assertEqual(r_no_csrf.status_code, 400)

            get_cut = client.get("/video-cut")
            csrf2 = re.search(r'name="csrf_token" value="([^"]+)"', get_cut.get_data(as_text=True)).group(1)
            r_cancel = client.post(f"/editor/{job_id}/cancel", headers={"X-CSRFToken": csrf2})
            self.assertEqual(r_cancel.status_code, 200)
            with jobs.jobs_lock:
                self.assertEqual(jobs.active_jobs[job_id]["render_status"], "cancelled")
        finally:
            with jobs.jobs_lock:
                jobs.active_jobs.pop(job_id, None)
                jobs.save_job(job_id)

    def test_validate_times_rejects_invalid_ranges(self):
        pipeline.validate_times("0", "10")
        pipeline.validate_times("1:00", "1:30.5")
        with self.assertRaises(ValueError):
            pipeline.validate_times("-1", "10")
        with self.assertRaises(ValueError):
            pipeline.validate_times("20", "10")
        with self.assertRaises(ValueError):
            pipeline.validate_times("abc", "10")


if __name__ == "__main__":
    unittest.main()
