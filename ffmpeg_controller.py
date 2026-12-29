"""
FFmpegController — backend playback berbasis FFmpeg + RTMP publisher.

Dijalankan saat DASHBOARD_PLAYER=ffmpeg. Interface-nya identik dengan
MPVController dan MockMPVController sehingga app.py tidak perlu diubah.

Desain utama
============
- Satu child process FFmpeg aktif pada satu waktu (dijaga oleh _lock).
- FFmpeg tidak bisa di-pause native → pause disimulasikan dengan menyimpan
  posisi terakhir, mematikan proses, lalu restart dari posisi itu saat play.
- Playlist sequential (M5): watcher thread deteksi FFmpeg selesai → auto next.
- Precision mode (M7): load_file_and_seek() dipanggil oleh PrecisionScheduler.
- Retry RTMP (M9): max 3 percobaan, interval 5 detik.
- Thread safety: threading.Lock() melingkupi semua akses ke state dan proses.

Environment variables yang dibaca
==================================
  DASHBOARD_RTMP_URL   URL tujuan publish, wajib jika DASHBOARD_PLAYER=ffmpeg.
  DASHBOARD_ENCODER    Codec video (default: libx264).
  DASHBOARD_FPS        Frame rate output (default: 25).
  DASHBOARD_VIDEO_ROOT Root folder video (dipakai untuk validasi path).
"""
import os
import select
import subprocess
import threading
import time
from datetime import datetime
from logger import ffmpeg_logger
from logger import ffmpeg_stats_srcdebug as src_debug
from logger import ffmpeg_stats_pubdebug as pub_debug
# ---------------------------------------------------------------------------
# Konstanta / env
# ---------------------------------------------------------------------------

RTMP_URL     = os.environ.get("RTMP_TARGET", "")
ENCODER      = os.environ.get("ENCODER", "libx264")
FPS          = os.environ.get("FPS", "25")
WIDTH        = os.environ.get("VIDEO_WIDTH", "1920")
HEIGHT       = os.environ.get("VIDEO_HEIGHT", "1080")
BITRATE      = os.environ.get("VIDEO_BITRATE", "8500k")
AUDIO_SAMPLE = os.environ.get("AUDIO_SAMPLE_RATE", "48000")
AUDIO_BITRATE= os.environ.get("AUDIO_BITRATE", "128k")
VIDEO_ROOT = os.environ.get("VIDEO_ROOT", "/mnt/videoserver")
UPLOAD_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "uploads")
UPLOAD_PREFIX = "uploads"
ALLOWED_EXT = (".mp4", ".mkv", ".avi", ".mov", ".ts", ".m4v")


def ensure_upload_root():
    os.makedirs(UPLOAD_ROOT, mode=0o777, exist_ok=True)
    os.chmod(UPLOAD_ROOT, 0o777)


def video_roots():
    roots = [("", VIDEO_ROOT)]
    if os.path.realpath(UPLOAD_ROOT) != os.path.realpath(VIDEO_ROOT):
        roots.append((UPLOAD_PREFIX, UPLOAD_ROOT))
    return roots


def safe_path(rel_path):
    rel_path = (rel_path or "").replace("\\", "/").lstrip("/")
    prefix, separator, remainder = rel_path.partition("/")
    root = UPLOAD_ROOT if prefix == UPLOAD_PREFIX else VIDEO_ROOT
    relative_path = remainder if prefix == UPLOAD_PREFIX and separator else ("" if prefix == UPLOAD_PREFIX else rel_path)
    full_path = os.path.realpath(os.path.join(root, relative_path))
    root = os.path.realpath(root)
    if full_path != root and not full_path.startswith(root + os.sep):
        raise ValueError("path escapes video root")
    return full_path


def relative_video_path(full_path):
    full_path = os.path.realpath(full_path)
    for prefix, root in video_roots():
        root = os.path.realpath(root)
        if full_path == root or full_path.startswith(root + os.sep):
            relative_path = os.path.relpath(full_path, root).replace(os.sep, "/")
            if prefix:
                return prefix if relative_path == "." else f"{prefix}/{relative_path}"
            return "" if relative_path == "." else relative_path
    raise ValueError("path is outside configured video roots")


def iter_video_files():
    for _prefix, root in video_roots():
        for directory, _subdirs, filenames in os.walk(root):
            for filename in filenames:
                if filename.lower().endswith(ALLOWED_EXT):
                    full_path = os.path.join(directory, filename)
                    yield full_path, relative_video_path(full_path)


def browse_video_path(rel_path):
    rel_path = (rel_path or "").replace("\\", "/").strip("/")
    if not rel_path:
        return [(root, "") for _prefix, root in video_roots()]
    prefix, separator, remainder = rel_path.partition("/")
    if prefix == UPLOAD_PREFIX:
        return [(UPLOAD_ROOT, remainder if separator else "")]
    return [(VIDEO_ROOT, rel_path)]


def safe_upload_path(rel_path):
    rel_path = (rel_path or "").replace("\\", "/").lstrip("/")
    full_path = os.path.realpath(os.path.join(UPLOAD_ROOT, rel_path))
    root = os.path.realpath(UPLOAD_ROOT)
    if full_path != root and not full_path.startswith(root + os.sep):
        raise ValueError("path escapes upload root")
    return full_path


def format_duration(seconds):
    if seconds is None:
        return "--:--"
    seconds = int(round(seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"


ensure_upload_root()

# Berapa detik tunggu sebelum retry saat FFmpeg gagal konek ke RTMP.
_RETRY_INTERVAL = 5
_MAX_RETRIES    = 3


# ---------------------------------------------------------------------------
# Helper: build FFmpeg commands
# ---------------------------------------------------------------------------

def _build_source_cmd(input_path, seek_seconds, encoder, fps, loop=False):
    """Source process: read file/stream -> normalize -> mpegts -> pipe:1."""
    is_stream = input_path.startswith(("rtmp://", "srt://", "http://", "https://"))

    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "warning", "-stats", "-y"]

    if loop and not is_stream:
        cmd += ["-stream_loop", "-1"]

    if not is_stream and seek_seconds and seek_seconds > 0:
        cmd += ["-ss", str(float(seek_seconds))]

    if is_stream:
        cmd += ["-fflags", "+genpts+discardcorrupt+nobuffer", "-flags", "low_delay"]
        cmd += ["-rw_timeout", "5000000"]
        cmd += ["-i", input_path]
    else:
        cmd += [
            "-readrate", "1.0",
            "-readrate_initial_burst", "0.5",
            "-i", input_path
            ]

    # Normalization filter: scale & pad to target resolution, fix FPS
    vf = f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease,pad={WIDTH}:{HEIGHT}:(ow-iw)/2:(oh-ih)/2,format=yuv420p,fps=fps={fps}:round=near"

    cmd += ["-vf", vf]

    # Video encode
    actual_encoder = "libx264" if encoder == "copy" else encoder

    cmd += [
        "-c:v", actual_encoder,
        "-g", str(int(fps) * 2),
        "-b:v", BITRATE,
        "-maxrate", BITRATE,
        "-bufsize", str(int(BITRATE.replace('k','')) * 2) + "k",
        "-bsf:v", "h264_mp4toannexb"
    ]
    if actual_encoder == "libx264":
        cmd += ["-preset", "ultrafast"]

    # Audio normalization
    cmd += ["-c:a", "aac", "-b:a", AUDIO_BITRATE, "-ar", AUDIO_SAMPLE, "-ac", "2",
            "-af", "pan=stereo|c0=c0|c1=c1,aresample=async=1000:min_hard_comp=0.100000:first_pts=0",
            "-avoid_negative_ts", "make_zero"]

    # Output to MPEG-TS pipe
    cmd += ["-fps_mode", "cfr", "-fflags", "+genpts+igndts", "-f", "mpegts", "pipe:1"]

    print(f"Source CMD:\n {' '.join(cmd)}", flush=True)
    return cmd


def _build_publisher_cmd(rtmp_url):
    """Publisher process: pipe:0 -> RTMP/RTMPS FLV or RTSP."""
    cmd = [
        "ffmpeg", "-hide_banner", "-y",
        "-f", "mpegts",
        "-analyzeduration", "5000000", "-probesize", "5000000",
        "-fflags", "+genpts+igndts+discardcorrupt",
        "-i", "pipe:0",
        "-c:v", "copy",
        "-bsf:v", "h264_mp4toannexb",
        "-c:a", "copy",
        "-max_interleave_delta", "0",
        "-fflags", "+genpts+igndts",
        "-flush_packets", "1",
    ]
    if rtmp_url.startswith("rtsp://"):
        cmd += ["-f", "rtsp", "-rtsp_transport", "tcp", rtmp_url]
    else:
        cmd += ["-f", "flv", rtmp_url]
    return cmd


def _read_stream_stderr(proc_ref, logger_obj, error_logger_obj, prefix="[FFmpeg]", lock=None, update_error_cb=None):
    """
    Membaca stderr FFmpeg secara real-time dengan memisahkan karakter '\r' (carriage return).
    """
    def _reader():
        last_stat_time = 0.0
        buffer = ""

        try:
            # Buka stream binary dan baca per-chunk/karakter agar tahan \r
            while True:
                chunk = proc_ref.stderr.read(1024)
                if not chunk:
                    break

                text = chunk.decode('utf-8', errors='replace')
                buffer += text

                # Pecah berdasarkan \n atau \r (karena FFmpeg stat memakai \r)
                while '\r' in buffer or '\n' in buffer:
                    # Cari pemisah mana yang muncul duluan
                    pos_r = buffer.find('\r')
                    pos_n = buffer.find('\n')

                    if pos_r != -1 and (pos_n == -1 or pos_r < pos_n):
                        line = buffer[:pos_r]
                        buffer = buffer[pos_r+1:]
                    else:
                        line = buffer[:pos_n]
                        buffer = buffer[pos_n+1:]

                    l = line.strip()
                    if not l:
                        continue

                    # Filter warning yang ingin diabaikan
                    if "Late SEI is not implemented" in l:
                        continue

                    # A. STATISTIK PERFORMA LIVE (frame= / fps=)
                    if "frame=" in l or "fps=" in l or "speed=" in l:
                        current_time = time.time()
                        if current_time - last_stat_time >= 2.0:
                            logger_obj.info(f"{prefix} {l}")
                            last_stat_time = current_time
                        continue

                    # B. HEADER INFO INISIALISASI (Disimpan langsung tanpa rate-limit)
                    if any(k in l.lower() for k in ["input #", "output #", "stream #", "duration:"]):
                        logger_obj.info(f"{prefix} {l}")
                        continue

                    # C. LOG ERROR/WARNING
                    if "error" in l.lower() or "failed" in l.lower() or "corrupt" in l.lower():
                        error_logger_obj.error(f"{prefix} Error: {l}")
                        if update_error_cb:
                            update_error_cb(f"{prefix} {l}")

        except Exception:
            pass

    thread = threading.Thread(target=_reader, daemon=True)
    thread.start()
    return thread

# ---------------------------------------------------------------------------
# FFmpegController
# ---------------------------------------------------------------------------

class FFmpegController:
    """Controller playback berbasis FFmpeg yang mempublish ke RTMP.

    Public API identik dengan MPVController dan MockMPVController.
    """

    def __init__(self, rtmp_url=None, encoder=None, fps=None):
        self.rtmp_url    = rtmp_url  or RTMP_URL
        self.encoder     = encoder   or ENCODER
        self.fps         = fps       or FPS
        # Gunakan RLock untuk menghindari deadlock saat fungsi internal saling panggil
        self._lock         = threading.RLock()
        self._publisher_proc = None        # Persistent RTMP process
        self._source_proc    = None        # Transient file/stream source
        self._bridge_thread  = None
        self._stop_bridge    = False
        self._stderr_threads = {}

        self._playlist     = []            # list full path
        self._index        = None          # index saat ini di playlist
        self._time_pos     = 0.0           # posisi saat ini (detik)
        self._paused       = False
        self._loop_file    = False
        self._last_error   = None          # string error terakhir / None
        self._current_duration_sec = None
        self._current_duration_str = "--:--"
        self._duration_finished = False
        self._watcher_started = False
        self._pending_rtmp_url = None      # New output URL to apply at next source boundary
        self._cutover_pause_until = 0.0
        self._cutover_in_progress = False
        self._cutover_lock = threading.Lock()

        self._ensure_publisher()
        self._ensure_watcher()

    # ------------------------------------------------------------------
    # Process management
    # ------------------------------------------------------------------

    def _ensure_publisher(self):
        """Pastikan proses publisher RTMP berjalan."""
        with self._lock:
            if self._publisher_proc is not None and self._publisher_proc.poll() is None:
                return

            ffmpeg_logger.info(f"Starting Publisher to {self.rtmp_url}...")
            cmd = _build_publisher_cmd(self.rtmp_url)
            try:
                self._publisher_proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    text=False,
                    bufsize=65536
                )

                # Monitor publisher stderr
                pub_ref = self._publisher_proc
                def _update_pub_error(msg):
                    with self._lock:
                         self._last_error = msg

                self._stderr_threads["publisher"] = _read_stream_stderr(
                    proc_ref=pub_ref,
                    logger_obj=pub_debug,
                    error_logger_obj=ffmpeg_logger,
                    prefix="[Pub]",
                    update_error_cb=_update_pub_error
                )

            except Exception as e:
                ffmpeg_logger.critical(f"CRITICAL: Failed to start publisher: {e}")
                self._last_error = f"Failed to start publisher: {e}"
                self._publisher_proc = None

    @staticmethod
    def _stop_process(proc):
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        else:
            proc.wait()
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe:
                try:
                    pipe.close()
                except OSError:
                    pass

    def _stop_publisher(self):
        proc = self._publisher_proc
        self._publisher_proc = None
        if proc is not None:
            self._stop_process(proc)
        reader = self._stderr_threads.pop("publisher", None)
        if reader and reader is not threading.current_thread():
            reader.join(timeout=2)

    def _apply_pending_output(self):
        with self._lock:
            output_url = self._pending_rtmp_url
            if output_url is None:
                return
            self._pending_rtmp_url = None
            self._stop_publisher()
            self.rtmp_url = output_url
            self._ensure_publisher()
            publisher = self._publisher_proc
            if publisher is None or publisher.poll() is not None:
                self._last_error = f"Publisher gagal dimulai untuk output baru: {output_url}"
                ffmpeg_logger.error(self._last_error)
                return
            ffmpeg_logger.info(f"Publisher switched to {output_url!r}")

    def change_output(self, output_url):
        """Immediately replace publisher and restart source to emit a clean H.264 stream."""
        with self._cutover_lock:
            with self._lock:
                if output_url == self.rtmp_url:
                    return
                self._pending_rtmp_url = output_url
                source = self._source_proc
                if source is None or source.poll() is not None:
                    self._apply_pending_output()
                    return

                self._cutover_in_progress = True
                position = self._time_pos
                current_path = self._playlist[self._index]
                loop = self._loop_file
                self._stop_bridge = True
                self._kill_source()
                self._source_proc = None
                self._apply_pending_output()
                self._time_pos = position
                self._start_proc(current_path, seek_seconds=position, loop=loop)
                self._cutover_in_progress = False
                self._stop_bridge = False
                self._cutover_pause_until = 0.0
                ffmpeg_logger.info("Output publisher changed; source restarted at keyframe")

    def output_change_pending(self):
        with self._lock:
            return self._pending_rtmp_url is not None and self._source_proc is not None and self._source_proc.poll() is None

    def output_change_waiting_for_boundary(self):
        with self._lock:
            return self._pending_rtmp_url is not None and (self._loop_file or self._current_source_is_live())

    def pending_output(self):
        with self._lock:
            return self._pending_rtmp_url is not None

    def pending_output_url(self):
        with self._lock:
            return self._pending_rtmp_url

    def _source_is_live(self, input_path):
        return input_path.startswith(("rtmp://", "rtmps://", "rtsp://", "srt://", "http://", "https://"))

    def _current_source_is_live(self):
        with self._lock:
            return bool(self._playlist and self._index is not None and self._source_is_live(self._playlist[self._index]))

    def _pending_at_idle(self):
        with self._lock:
            return self._pending_rtmp_url is not None and not self._loop_file and not self._current_source_is_live() and (self._source_proc is None or self._source_proc.poll() is not None)


    def _kill_source(self):
        """Hentikan proses source aktif."""
        if self._source_proc is None:
            return
        try:
            self._source_proc.terminate()
            self._source_proc.wait(timeout=1)
        except Exception:
            try:
                self._source_proc.kill()
            except Exception:
                pass
        self._source_proc = None

    def _kill_all(self):
        """Hentikan semua proses FFmpeg."""
        with self._lock:
            self._stop_bridge = True
            self._kill_source()
            if self._publisher_proc:
                try:
                    self._publisher_proc.stdin.close()
                    self._publisher_proc.terminate()
                    self._publisher_proc.wait(timeout=1)
                except Exception:
                    try: self._publisher_proc.kill()
                    except Exception: pass
                self._publisher_proc = None

    def _start_proc(self, input_path, seek_seconds=0, loop=False):
        """Mulai source baru. Publisher harus sudah ada atau akan dibuat."""
        # Note: self._lock is RLock, so calling _ensure_publisher is safe here
        self._ensure_publisher()

        with self._lock:
            self._kill_source()
            print(f"Starting Source: {input_path} (seek: {seek_seconds}s)", flush=True)
            cmd = _build_source_cmd(input_path, seek_seconds, self.encoder, self.fps, loop=loop)

            try:
                self._source_proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=False,
                    bufsize=65536
                )
            except FileNotFoundError:
                ffmpeg_logger.error("ERROR: FFmpeg command not found!")
                self._last_error = "ffmpeg not found"
                return

            # Monitor source stderr
            src_ref = self._source_proc
            def _update_src_error(msg):
                with self._lock:
                    if self._source_proc is src_ref:
                       self._last_error = msg

            self._stderr_threads["source"] = _read_stream_stderr(
                proc_ref=src_ref,
                logger_obj=src_debug,
                error_logger_obj=ffmpeg_logger,
                prefix="[Source]",
                update_error_cb=_update_src_error
            )

            # Start bridge thread if not running
            if self._bridge_thread is None or not self._bridge_thread.is_alive():
                self._stop_bridge = False
                self._bridge_thread = threading.Thread(target=self._bridge_loop, daemon=True)
                self._bridge_thread.start()

    def _bridge_loop(self):
        """Bridge source data to publisher without forcing full-chunk stalls."""
        chunk_size = int(os.environ.get("CHUNK_ALIGN", "42112"))
        last_metric_log = time.monotonic()
        bytes_forwarded = 0
        max_read_ms = 0.0
        max_write_ms = 0.0

        while not self._stop_bridge:
            with self._lock:
                source = self._source_proc
                publisher = self._publisher_proc
                pause_until = self._cutover_pause_until

            if time.monotonic() < pause_until:
                time.sleep(min(0.1, pause_until - time.monotonic()))
                continue

            if source is None or source.poll() is not None or publisher is None or publisher.poll() is not None:
                time.sleep(0.1)
                continue

            try:
                ready, _, _ = select.select([source.stdout], [], [], 0.1)
                if not ready:
                    continue
                read_start = time.monotonic()
                data = os.read(source.stdout.fileno(), chunk_size)
                read_ms = (time.monotonic() - read_start) * 1000.0
                if not data:
                    continue
                if read_ms > max_read_ms:
                    max_read_ms = read_ms

                with self._cutover_lock:
                    with self._lock:
                        if self._cutover_in_progress:
                            continue
                        if self._source_proc is not source or self._publisher_proc is not publisher:
                            continue
                        if publisher.poll() is None and publisher.stdin:
                            write_start = time.monotonic()
                            publisher.stdin.write(data)
                            write_ms = (time.monotonic() - write_start) * 1000.0
                            if write_ms > max_write_ms:
                                max_write_ms = write_ms
                            bytes_forwarded += len(data)

                now = time.monotonic()
                if now - last_metric_log >= 5.0:
                    ffmpeg_logger.info(
                        f"Bridge stats: forwarded={bytes_forwarded}B max_read={max_read_ms:.1f}ms max_write={max_write_ms:.1f}ms"
                    )
                    last_metric_log = now
                    bytes_forwarded = 0
                    max_read_ms = 0.0
                    max_write_ms = 0.0
            except (BrokenPipeError, OSError, ValueError) as error:
                ffmpeg_logger.warning(f"Bridge write failed: {error}")
                time.sleep(0.1)

    def is_running(self):
        """True jika publisher DAN source berjalan."""
        with self._lock:
            pub_ok = self._publisher_proc is not None and self._publisher_proc.poll() is None
            src_ok = self._source_proc is not None and self._source_proc.poll() is None
            return pub_ok and src_ok

    def is_idle(self):
        """Idle jika source mati atau playlist kosong."""
        with self._lock:
            src_ok = self._source_proc is not None and self._source_proc.poll() is None
            if src_ok:
                return False
            return self._index is None or not self._playlist

    def consume_duration_finished(self):
        with self._lock:
            finished = self._duration_finished
            self._duration_finished = False
            return finished

    # ------------------------------------------------------------------
    # Public playback API
    # ------------------------------------------------------------------

    def load_playlist(self, filepaths):
        """Muat daftar file dan mulai dari awal (M5)."""
        if not filepaths:
            return {"error": "empty playlist"}
        with self._lock:
            self._playlist       = list(filepaths)
            self._index          = 0
            self._time_pos       = 0.0
            self._paused         = False
            self._loop_file      = False

            self._start_proc(self._playlist[0])
        return {"error": None}

    def play(self):
        """Resume dari posisi tersimpan (jika pause) atau no-op jika sudah berjalan."""
        with self._lock:
            if self._paused and self._index is not None and self._playlist:
                # Restart FFmpeg dari posisi terakhir yang disimpan.
                self._paused = False
                self._start_proc(self._playlist[self._index],
                                  seek_seconds=self._time_pos,
                                  loop=self._loop_file)
            elif self._source_proc is None and self._index is not None and self._playlist:
                # Proses mati tapi state masih ada → restart.
                self._paused = False
                self._start_proc(self._playlist[self._index],
                                  seek_seconds=self._time_pos,
                                  loop=self._loop_file)
        return {"error": None}

    def load_file_and_seek(self, full_path, seek_seconds=0, loop=False, duration=None):
        """Muat satu file dan seek ke posisi tertentu (dipakai PrecisionScheduler, M7)."""
        with self._lock:
            self._playlist   = [full_path]
            self._index      = 0
            self._time_pos   = float(seek_seconds)
            self._paused     = False
            self._loop_file  = bool(loop)
            self._current_duration_sec = duration
            self._duration_finished = False
            if duration is not None:
                self._current_duration_str = format_duration(duration)
            self._start_proc(full_path, seek_seconds=seek_seconds, loop=loop)

    def show_blank(self):
        """Hentikan playback (gap/missing file di precision mode)."""
        with self._lock:
            self._kill_source()
            self._index    = None
            self._time_pos = 0.0
            self._paused   = False

    def get_playlist(self):
        """Kembalikan playlist dalam format yang kompatibel dengan MPVController."""
        with self._lock:
            return [
                {"filename": p, "current": (i == self._index)}
                for i, p in enumerate(self._playlist)
            ]

    # ------------------------------------------------------------------
    # Status
    # ------------------------------------------------------------------

    def status(self):
        """Kembalikan dict status kompatibel dengan consumer di app.py."""
        with self._lock:
            src_alive = self._source_proc is not None and self._source_proc.poll() is None
            pub_alive = self._publisher_proc is not None and self._publisher_proc.poll() is None

            if self._index is None:
                items = []
            else:
                items = []
                for i, p in enumerate(self._playlist):
                    if i < self._index:
                        state = "played"
                    elif i == self._index:
                        state = "playing"
                    else:
                        state = "upcoming"
                    item = {"name": os.path.basename(p), "path": p, "state": state}
                    items.append(item)

            current_file = (
                self._playlist[self._index]
                if self._index is not None and self._playlist
                else None
            )

            return {
                "running":              src_alive and pub_alive,
                "source_alive":         src_alive,
                "publisher_alive":      pub_alive,
                "paused":               self._paused,
                "current_file":         current_file,
                "playlist_index":       self._index,
                "playlist_count":       len(self._playlist),
                "current_time_pos":     self._time_pos,
                "current_time_str":     format_duration(self._time_pos),
                "current_duration_sec": self._current_duration_sec,
                "current_duration_str": self._current_duration_str,
                "playlist":             items,
                # Field tambahan khusus FFmpeg
                "encoder":              self.encoder,
                "rtmp_url":             self.rtmp_url,
                "process_id":           self._source_proc.pid if self._source_proc else None,
                "publisher_id":         self._publisher_proc.pid if self._publisher_proc else None,
                "last_error":           self._last_error,
            }

    # ------------------------------------------------------------------
    # Background watcher (auto-next, time tracking, RTMP retry)
    # ------------------------------------------------------------------

    def _ensure_watcher(self):
        if self._watcher_started:
            return
        self._watcher_started = True
        threading.Thread(target=self._watch_loop, daemon=True).start()

    def _watch_loop(self):
        """Loop background:
        1. Update _time_pos selama source berjalan.
        2. Deteksi source selesai -> auto-next.
        3. Pastikan publisher tetap hidup.
        """
        _last_tick = time.monotonic()
        _retry_count = 0

        while True:
            time.sleep(0.1)
            now = time.monotonic()
            elapsed = now - _last_tick
            _last_tick = now

            self._ensure_publisher()

            action = None
            exit_code = None

            with self._lock:
                if self._source_proc is None:
                    continue

                poll_result = self._source_proc.poll()

                if poll_result is None:
                    if not self._paused:
                        self._time_pos += elapsed
                    if (self._current_duration_sec is not None
                            and self._time_pos >= self._current_duration_sec):
                        self._kill_source()
                        self._source_proc = None
                        self._current_duration_sec = None
                        self._current_duration_str = "--:--"
                        self._index = None
                        self._time_pos = 0.0
                        self._loop_file = False
                        self._paused = False
                        self._duration_finished = True
                    else:
                        continue
                else:
                    exit_code = poll_result
                    self._source_proc = None

                    if self._index is not None:
                        self._current_duration_sec = None
                        self._current_duration_str = "--:--"
                        if (not self._loop_file and self._index + 1 < len(self._playlist)):
                            action = ("next",)
                        elif self._loop_file and self._playlist:
                            action = ("loop",)
                        else:
                            action = ("idle",)

                if action and action[0] == "idle":
                    self._index = None
                    self._time_pos = 0.0
                    self._loop_file = False
                    self._paused = False
                    if self._pending_rtmp_url is not None and not self._current_source_is_live():
                        self._apply_pending_output()
                elif action and action[0] == "next":
                    with self._lock:
                        if (self._index is not None and self._index + 1 < len(self._playlist)):
                            if self._pending_rtmp_url is not None:
                                self._apply_pending_output()
                            self._index += 1
                            self._time_pos = 0.0
                            self._start_proc(self._playlist[self._index])

                elif action and action[0] == "loop":
                    with self._lock:
                        if self._index is not None and self._playlist:
                            if self._pending_rtmp_url is not None:
                                self._apply_pending_output()
                            self._time_pos = 0.0
                            self._start_proc(self._playlist[self._index], loop=True)
