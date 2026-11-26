import subprocess
import unittest
from unittest.mock import patch

from pipeline import _YOUTUBE_FORMAT_SELECTOR, _format_ytdlp_timestamp, background_pipeline


class YouTubeDownloadTests(unittest.TestCase):
    def setUp(self):
        patches = (
            patch("pipeline.update_job"),
            patch("pipeline.fetch_youtube_title", return_value="test video"),
            patch("pipeline.make_project_name", return_value="test-project"),
            patch("pipeline.store_cache"),
            patch("pipeline.subprocess.run"),
        )
        self.mocks = [item.start() for item in patches]
        for item in patches:
            self.addCleanup(item.stop)
        self.run = self.mocks[-1]

    def run_pipeline(self, start_time, end_time):
        background_pipeline(
            job_id="test-job",
            url="https://www.youtube.com/watch?v=test",
            start_time=start_time,
            end_time=end_time,
            skip_unsilence=True,
            skip_cropping=True,
            skip_subtitles=True,
        )

    def test_formats_supported_input_times_for_ytdlp(self):
        self.assertEqual(_format_ytdlp_timestamp("80"), "00:01:20.000")
        self.assertEqual(_format_ytdlp_timestamp("1:20.125"), "00:01:20.125")
        self.assertEqual(_format_ytdlp_timestamp("1:02:03.5"), "01:02:03.500")

    def test_download_requests_only_the_normalized_section(self):
        self.run_pipeline("80", "1:45.25")

        command = self.run.call_args.args[0]
        section_index = command.index("--download-sections") + 1
        self.assertEqual(command[section_index], "*00:01:20.000-00:01:45.250")
        format_selector = command[command.index("-f") + 1]
        self.assertEqual(format_selector, _YOUTUBE_FORMAT_SELECTOR)
        self.assertTrue(format_selector.startswith(
            "bestvideo[ext=mp4][protocol!=m3u8][protocol!=m3u8_native]+"
        ))
        self.assertIn("/bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
                      format_selector)

    def test_download_without_end_time_requests_the_rest_of_the_video(self):
        self.run_pipeline("0", None)

        command = self.run.call_args.args[0]
        section_index = command.index("--download-sections") + 1
        self.assertEqual(command[section_index], "*00:00:00.000-inf")

    def test_fallback_trims_requested_duration_after_full_download(self):
        self.run.side_effect = [
            subprocess.CalledProcessError(1, ["yt-dlp"]),
            None,
            None,
        ]

        self.run_pipeline("1:20", "2:00")

        section_command = self.run.call_args_list[0].args[0]
        full_download_command = self.run.call_args_list[1].args[0]
        self.assertEqual(full_download_command[full_download_command.index("-f") + 1],
                         section_command[section_command.index("-f") + 1])

        trim_command = self.run.call_args_list[2].args[0]
        self.assertEqual(trim_command[trim_command.index("-ss") + 1], "80.000")
        self.assertEqual(trim_command[trim_command.index("-t") + 1], "40.000")
        self.assertTrue(trim_command[-1].endswith("_cut.mp4"))
        self.assertIn("libx264", trim_command)
        self.assertNotIn("copy", trim_command)


if __name__ == "__main__":
    unittest.main()
