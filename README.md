# Raspi Playlist Dashboard (JITV Playout System)

Web dashboard otomatis berbasis **Mode Jadwal Presisi (Precision Playout)** untuk penyiaran video di Raspberry Pi maupun server streaming. Sistem ini dirancang untuk operasional 24/7: memutar program video sesuai timecode harian (WIB), menangani pergantian jadwal secara mandiri, mendukung video pengganti (*fallback*) untuk slot jeda atau Live CCTV, serta berjalan pada backend **FFmpeg headless** (streaming langsung ke server RTMP/RTSP tanpa display atau hardware encoder eksternal).

---

## Kondisi & fitur saat ini

- **PrecisionScheduler** menjalankan rundown `.playlist`, `.ply`, `.txt`, atau `.zip` mengikuti waktu WIB. Saat restart di tengah jadwal, playback langsung seek ke posisi yang sesuai waktu dinding.
- **FFmpeg headless** memakai proses source dan publisher terpisah, dihubungkan melalui MPEG-TS pipe.
- **Fallback videos** diputar round-robin pada gap, file missing, atau slot live yang tidak diteruskan sebagai stream.
- Dashboard menyediakan rundown per tanggal, status current/upcoming, upload video ke root terpisah, dan pengaturan output streaming runtime (URL RTMP/RTSP atau YouTube).
- Output baru diterapkan saat boundary source berikutnya; URL/stream key aktif disimpan di `settings.json`, dengan `RTMP_TARGET` sebagai fallback.

---

## 1. Fitur Utama & Cara Kerja

- **Playout Otomatis Berbasis Jadwal Presisi (`PrecisionScheduler`)**:
  Penayangan berjalan otomatis mengikuti rundown harian. Jam tayang dicocokkan dengan jam dinding WIB. Setelah restart, player seek ke detik jadwal yang seharusnya berjalan.
- **FFmpeg Headless**: backend produksi mengirim source melalui MPEG-TS pipe ke publisher. `MEDIA_PLAYER=ffmpeg`.
- **Fallback Videos**: fallback round-robin menjaga output tetap berisi saat gap atau file missing.
- **Rundown Interaktif**: tabel jam tayang, judul, durasi, dan status file/live.
- **Output Streaming Runtime**: operator dapat menyimpan target RTMP/RTSP atau YouTube lewat dashboard.
- **Upload Video**: video diunggah ke folder `UPLOAD_ROOT` terpisah dari library utama.

## 1. Fitur Utama & Cara Kerja

- **Playout Otomatis Berbasis Jadwal Presisi (`PrecisionScheduler`)**:
  Penayangan berjalan otomatis mengikuti rundown harian yang diimpor dari file `.playlist`, `.ply`, `.txt`, atau arsip `.zip`. Jam tayang dicocokkan langsung dengan jam dinding (WIB). Jika sistem baru dinyalakan atau direstart di tengah jadwal, player otomatis langsung melompat (*seek*) ke detik penayangan yang seharusnya berjalan, bukan mulai dari awal (`0:00`).
- **Dukungan Dual Backend Player (`make_controller`)**:
  - **MPV (`DASHBOARD_PLAYER=mpv`)**: Mengendalikan instance MPV persisten via IPC socket (`/tmp/mpvsocket`). Digunakan pada Raspberry Pi yang terhubung via kabel HDMI ke hardware encoder eksternal. Di Windows (lingkungan dev lokal), sistem otomatis memakai *mock controller* bila MPV tidak dipasang.
  - **FFmpeg (`DASHBOARD_PLAYER=ffmpeg`)**: Menjalankan child process FFmpeg sebagai transcoder dan publisher RTMP langsung ke server target (`DASHBOARD_RTMP_URL`). Mode ini berjalan secara *headless* (tanpa display, tanpa kabel HDMI, dan tanpa hardware encoder eksternal terpisah).
- **Fitur Video Pengganti (*Fallback Videos*)**:
  Saat jadwal menemui slot **Live CCTV** (yang belum ada relay aktif), file video yang hilang (*missing*), atau jeda (*gap*) antar acara, sistem otomatis memutar daftar video pengganti secara bergantian (*round-robin*) agar layar siaran tidak gelap/blank.
- **Rundown Siaran Interaktif**:
  Operator dapat melihat rincian rundown siaran per tanggal melalui modal tabel di dashboard: jam tayang WIB, judul program, durasi, serta status kesiapan file (🟢 Siap, 🔴 Missing, 📡 Live).
- **Auto-Refresh Player (Mitigasi Memory Leak)**:
  Driver hardware decoder Raspberry Pi (`v4l2m2m`) memiliki karakteristik penumpukan RAM jika memutar puluhan video secara terus-menerus dalam satu proses. Sistem menyediakan fitur auto-restart player setiap `N` video (default 20, dapat diatur langsung dari dashboard). Setelah di-restart, scheduler langsung mengoreksi posisi playback dari jam dinding sehingga siaran tetap sinkron.

---

## 2. Menjalankan dengan Docker Compose

Siapkan `.env` berdasarkan `.env.example`, lalu isi kredensial dan target stream. Jangan commit `.env` produksi.

```bash
docker compose up --build -d
docker logs -f playout_app
```

Dashboard tersedia di `http://<host>:8043` (port container `8043`, lihat `docker-compose.yml`). Compose memasang `VIDEO_ROOT`, `UPLOAD_ROOT`, dan folder project sebagai volume.

---

## 3. Environment Variables

| Variabel | Contoh/default | Keterangan |
|---|---|---|
| `MEDIA_PLAYER` | `ffmpeg` | Backend player produksi |
| `RTMP_TARGET` | `rtmp://host:1935/live/key` | Target publisher fallback dari `settings.json` |
| `CCTV_RTMP` | `rtmp://172.16.16.222:1935/live/livecctv` | Relay stream CCTV |
| `VIDEO_ROOT` | `/mnt/videoserver` | Root library video |
| `UPLOAD_ROOT` | `/app/uploads` | Root upload di container |
| `HOST_VIDEO_ROOT` | host path | Sumber mount untuk `VIDEO_ROOT` di Compose |
| `HOST_UPLOAD_ROOT` | `./uploads` | Sumber mount untuk `UPLOAD_ROOT` di Compose |
| `CHUNK_ALIGN` | `96256` | Buffer FFmpeg bridge |
| `ENCODER` | `libx264` | Video encoder |
| `FPS` | `25` | Output frame rate |
| `VIDEO_WIDTH` / `VIDEO_HEIGHT` | `1920` / `1080` | Resolusi output |
| `VIDEO_BITRATE` | `8500k` | Video bitrate |
| `AUDIO_SAMPLE_RATE` | `48000` | Sample rate audio |
| `AUDIO_BITRATE` | `128k` | Audio bitrate |
| `DASHBOARD_USERNAME` | `admin` | Login username |
| `DASHBOARD_PASSWORD_HASH` | generated hash | Hash password Werkzeug |
| `DASHBOARD_SECRET_KEY` | random string | Flask session signing key |

Generate nilai rahasia di environment tepercaya:

```bash
python3 -c "from werkzeug.security import generate_password_hash; print(generate_password_hash('PASSWORD_KAMU'))"
python3 -c "import secrets; print(secrets.token_hex(32))"
```

Jangan menaruh nilai rahasia atau URL stream produksi di dokumentasi maupun Git publik.

---

## 4. Operasional Dashboard

1. **Impor rundown** — pilih `.zip`, `.playlist`, `.ply`, atau `.txt`, lalu jalankan impor. File di dalam ZIP dapat memuat rundown beberapa tanggal. Format utama: `HH:MM:SS:FF<TAB>HH:MM:SS:FF<TAB>UTF8<path>`; baris `srt://...` merepresentasikan slot live.
2. **Lihat rundown** — buka tampilan Rundown untuk memeriksa jam WIB, program, durasi, serta status file.
3. **Atur fallback** — pilih video dari browser folder pada panel Video Pengganti.
4. **Ganti target output** — gunakan panel Output Streaming untuk URL custom atau YouTube. Perubahan diterapkan di boundary video berikutnya.
5. **Upload video** — pilih folder tujuan melalui browser, lalu upload. Batas request aplikasi 2 GiB; file yang diunggah disimpan di root upload terpisah.
6. **Pantau playout** — status player dan panel current/played/upcoming menampilkan keadaan jadwal.

---

## 5. Generator Playlist

1. **Impor Jadwal Harian**:
   - Di panel **Playlist Tersimpan**, pilih file jadwal melalui tombol input.
   - Format yang didukung: file `.zip` (kumpulan jadwal beberapa hari), atau file tunggal/jamak `.playlist`, `.ply`, `.txt`.
   - Klik **Impor Playlist Harian**. Sistem akan membaca timecode siaran dan memetakan path video ke folder `DASHBOARD_VIDEO_ROOT`.
2. **Inspeksi Rundown Siaran**:
   - Klik tombol **👁 Rundown** pada daftar tanggal yang ada di panel Playlist Tersimpan.
   - Modal akan menampilkan seluruh daftar acara untuk tanggal tersebut beserta statusnya (🟢 Siap, 🔴 Missing jika file belum ada di disk, atau 📡 Live).
3. **Mengatur Video Pengganti (*Fallback Videos*)**:
   - Di panel **📺 Video Pengganti**, klik tombol **+ Tambah Video Pengganti**.
   - Telusuri folder pustaka video pada modal picker dan klik **Pilih** pada video yang diinginkan.
   - Video fallback akan otomatis diputar secara bergantian ketika jadwal berada pada slot jeda, missing file, atau live CCTV.
4. **Memantau Status Penayangan**:
   - Bagian atas dashboard menyajikan status player aktif dan judul konten. Pergantian video ditangani oleh FFmpeg tanpa restart player berdasarkan jumlah video.
   - Panel **Yang Sedang Berjalan di Player** menampilkan riwayat program yang *Sudah Diputar*, video yang *Sedang Diputar* (dilengkapi timer progress bar real-time), dan program *Berikutnya*.

---

## 5. Generator Playlist

`generate_playlist.py` membuat timecode dari durasi yang dibaca `ffprobe`:

```bash
python3 generate_playlist.py \
  --video-dir "/path/to/videos" \
  --start-time "06:00:00" \
  --date "2026-12-31" \
  --output "2026-12-31.playlist"
```

Untuk uji streaming lokal, jalankan server RTMP seperti MediaMTX dan arahkan `RTMP_TARGET` ke target lokal.

---

## 6. Deployment Server

Akses SSH server perlu diminta ke Salsa/Ipin dan mendapat izin Pak Eksan.

```bash
cd playlist-dashboard-jitv
git pull
sudo docker compose up --build -d
```

Pastikan `.env`, mount video, dan volume upload tetap tersedia saat rebuild. Periksa status/log container setelah deploy.

---

## 7. Troubleshooting

| Log | Kegunaan |
|---|---|
| `log_ffmpeg.log` | Aktivitas umum FFmpeg |
| `stats_ffmpeg_src.log` | FFmpeg source: pembacaan video ke pipe |
| `stats_ffmpeg_pub.log` | FFmpeg publisher: pengiriman ke target |

```bash
docker logs -f playout_app
docker exec -it playout_app sh
htop
```

Untuk masalah frontend, periksa DevTools **Console** dan **Network**. Untuk file missing, cek mount `VIDEO_ROOT`, path pada rundown, dan akses baca user container. Untuk stream putus, periksa log publisher dan keterjangkauan target output.

---

## 8. Struktur File

```text
playlist-dashboard-jitv/
├── app.py
├── precision_scheduler.py
├── ffmpeg_controller.py
├── mpv_controller.py
├── generate_playlist.py
├── logger.py
├── requirements.txt
├── Dockerfile
├── docker-compose.yml
├── .env.example
├── raspi-dashboard.service.example
├── precision_playlists.json
├── fallback_videos.json
├── templates/ (dashboard.html, form.html, login.html)
└── static/ (app.js, style.css)
```

---

## 9. Catatan Operasional & Keamanan

- Format video yang dikenali: `.mp4`, `.mkv`, `.avi`, `.mov`, `.ts`, `.m4v`.
- Video library dan upload menggunakan root terpisah; Compose memetakan host path melalui `HOST_VIDEO_ROOT` dan `HOST_UPLOAD_ROOT`.
- `settings.json` menyimpan pengaturan output streaming; `RTMP_TARGET` menjadi fallback awal.
- Jangan paparkan dashboard langsung ke internet tanpa kontrol akses jaringan/TLS. Aplikasi tidak menyediakan HTTPS bawaan.
- Handover server operasional: lihat `HANDOVER.md`.
