import os
import sys
import threading
import types
import unittest
import select
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.dirname(__file__))

logger_stub = types.ModuleType("logger")
for logger_name in ("ffmpeg_logger", "ffmpeg_stats_srcdebug", "ffmpeg_stats_pubdebug", "mpv_logger"):
    setattr(logger_stub, logger_name, Mock())
sys.modules["logger"] = logger_stub

with patch("os.chmod"):
    import ffmpeg_controller
    from ffmpeg_controller import FFmpegController, _build_publisher_cmd, _build_source_cmd


class BridgeCheck(unittest.TestCase):
    def test_source_and_publisher_commands_preserve_stream_settings(self):
        source_cmd = _build_source_cmd("sample.mp4", 0, "libx264", "25")
        publisher_cmd = _build_publisher_cmd("rtmps://youtube.example/live/key")

        self.assertIn("-stats", source_cmd)
        video_filter = source_cmd[source_cmd.index("-vf") + 1]
        self.assertIn(ffmpeg_controller.WIDTH, video_filter)
        self.assertIn(str(ffmpeg_controller.FPS), video_filter)
        self.assertEqual(source_cmd[source_cmd.index("-b:a") + 1], ffmpeg_controller.AUDIO_BITRATE)
        self.assertEqual(source_cmd[source_cmd.index("-preset") + 1], "ultrafast")
        self.assertIn("+genpts+igndts+discardcorrupt", publisher_cmd)
        self.assertEqual(publisher_cmd[publisher_cmd.index("-flush_packets") + 1], "1")

    def test_bridge_forwards_available_bytes_without_changing_them(self):
        payload = b"\x47" * 188 * 3
        forwarded = []

        read_count = 0
        read_fd = 101

        class SourcePipe:
            def fileno(self):
                return read_fd

        def read_pipe(fd, size):
            nonlocal read_count
            self.assertEqual(fd, read_fd)
            read_count += 1
            return payload if read_count == 1 else b""

        def is_ready(readers, writers, errors, timeout):
            return (readers, [], [])

        class PublisherPipe:
            def write(self, data):
                forwarded.append(data)
                controller._stop_bridge = True
                return len(data)

        source = Mock()
        source.poll.return_value = None
        source.stdout = SourcePipe()
        publisher = Mock()
        publisher.poll.return_value = None
        publisher.stdin = PublisherPipe()

        controller = object.__new__(FFmpegController)
        controller._lock = threading.RLock()
        controller._cutover_lock = threading.Lock()
        controller._stop_bridge = False
        controller._cutover_pause_until = 0.0
        controller._cutover_in_progress = False
        controller._source_proc = source
        controller._publisher_proc = publisher

        with patch("ffmpeg_controller.select.select", side_effect=is_ready), patch(
            "ffmpeg_controller.os.read", side_effect=read_pipe
        ):
            controller._bridge_loop()

        self.assertEqual(forwarded, [payload])


if __name__ == "__main__":
    unittest.main()
