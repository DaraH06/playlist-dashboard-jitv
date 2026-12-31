# Handover — JITV Playout System (Playlist Dashboard)

> **Status per 31 Des 2026** — Sistem berjalan di Raspberry Pi (IP statis `172.16.100.150`) dengan backend **FFmpeg headless** sebagai default produksi. MPV + HDMI encoder disimpan hanya sebagai fallback darurat.

---

## 1. Ringkasan Cepat

| Item | Nilai |
|------|-------|
| **Port dashboard** | `8043` |
| **Default player** | `MEDIA_PLAYER=ffmpeg` |
| **URL target** | Url tujuan disimpan dalam `settings.json` dengan `.env` sebagai fallback, dapat memuat tujuan ke youtube maupun url rtmp/rtsp |
| **Video root** | `/mnt/videoserver` (Samba mount `//10.200.253.14/data_jitv1`) |
| **Upload root** | `./uploads` (container: `/app/uploads`) |
| **Schedule engine** | `PrecisionScheduler` (WIB, auto-detect anchor, fallback round-robin, live relay) |
| **Auth** | Flask session, default `admin` / hash di `DASHBOARD_PASSWORD_HASH` |

---

## 2. Arsitektur Runtime

```text
┌─────────────────────────────────────────────────────────────┐
│  Flask (gunicorn 1 worker × 4 threads, port 8043 in Docker) │
│  ├─ /              → dashboard.html (UI presisi)
│  ├─ /login         → login.html
│  ├─ /create-playlist → form.html (builder jadwal manual)
│  ├─ /api/status           → MPV/FFmpeg status + precision_timeline
│  ├─ /api/precision/status → scheduler status (today, current, upcoming)
│  ├─ /api/browse           → tree folder video (sandboxed)
│  ├─ /api/upload-video     → upload ke UPLOAD_ROOT
│  ├─ /api/video-duration   → ffprobe single file
│  ├─ /api/import-zip-playlists → bulk import .zip/.playlist/.ply/.txt
│  ├─ /api/fallback-videos  → CRUD daftar video pengganti
│  ├─ /api/stream-output    → ganti RTMP/YouTube target runtime
│  └─ /api/named-playlists  → CRUD playlist terstruktur per tanggal
│
│  Background thread: PrecisionScheduler (tick 1 detik)
│    ├─ load_file_and_seek(ffmpeg, seek=elapsed, duration=slot)
│    ├─ fallback round-robin saat gap/missing/live
│    └─ relay CCTV_RTMP untuk entry type=live
└─────────────────────────────────────────────────────────────┘
```

**Dual backend** :
- `ffmpeg` → `FFmpegController` (dual ffmpeg, ffmpeg source mengirim data video ke ffmpeg publisher yang kemudian diteruskan ke url tujuan)

---

## 3. Environment Variables (Produksi)

| Var | Contoh / Default | Wajib? | Catatan |
|-----|------------------|--------|---------|
| `MEDIA_PLAYER` | `ffmpeg` | Ya | `ffmpeg` atau `mpv` (Disarankan ffmpeg, tidak perlu diganti) |
| `RTMP_TARGET` | `rtmp://host:1935/live/key` | Ya (kalau ffmpeg) | Target publish utama |
| `CCTV_RTMP` | `rtmp://172.16.16.222:1935/live/livecctv` | Tidak | Relay live CCTV |
| `VIDEO_ROOT` | `/mnt/videoserver` | Ya | Root video library (Samba mount) |
| `UPLOAD_ROOT` | `/app/uploads` | Ya | Folder upload terpisah |
| `CHUNK_ALIGN` | `96256` | Tidak | Buffer size FFmpeg bridge |
| `ENCODER` | `libx264` / `h264_v4l2m2m` | Tidak | Video encoder FFmpeg |
| `FPS` | `25` | Tidak | Output frame rate |
| `DASHBOARD_USERNAME` | `admin` | Tidak | Username login |
| `DASHBOARD_PASSWORD_HASH` | `scrypt:...` | **Ya** | Generate: `python -c "from werkzeug.security import generate_password_hash; print(generate_password_hash('pwd'))"` |
| `DASHBOARD_SECRET_KEY` | `hex32` | **Ya** | `python -c "import secrets; print(secrets.token_hex(32))"` |

> **Penting**: Jangan commit `.env` produksi. Gunakan `systemd` drop-in override:
> `sudo systemctl edit raspi-dashboard` → tambahkan `Environment=VAR=value`.

---

## 4. Alur Operasional Harian

1. **Impor jadwal harian**
   - Buka dashboard → panel **Playlist Tersimpan** → pilih file `.zip` (banyak tanggal) atau `.playlist`/`.ply`/`.txt` (satu tanggal).
   - Klik **Impor Playlist Harian**. Nama file (`2026-12-31.playlist`) jadi kunci tanggal.
   - Format baris: `HH:MM:SS:FF<TAB>HH:MM:SS:FF<TAB>UTF8<path>` atau `srt://...` untuk live.

2. **Cek rundown**
   - Klik 👁 **Rundown** pada tanggal → modal tabel: jam WIB, judul, durasi, badge 🟢 Siap / 🔴 Missing / 📡 Live.

3. **Atur video fallback**
   - Panel **📺 Video Pengganti** → **+ Tambah** → pilih dari tree → video diputar round-robin di slot gap/missing/live.

4. **Ganti output streaming (runtime)**
   - Panel **Output Streaming** → pilih mode `Custom RTMP` / `YouTube` → isi URL/key → **Simpan**. Publisher FFmpeg diganti *on-the-fly* di boundary video berikutnya.

5. **Upload video baru**
   - Panel tree → navigasi folder → **Upload Video** → pilih file (max 2 GiB) → masuk ke `UPLOAD_ROOT/uploads/...`.

6. **Monitor**
   - Status bar atas: player aktif, judul konten.
   - Panel **Yang Sedang Berjalan**: *Sudah Diputar* / *Sedang Diputar* (progress bar real-time) / *Berikutnya*.

---

## 5. File Kunci & Lokasi

| File | Fungsi |
|------|--------|
| `app.py` | Flask app, routing, API, auth, scheduler init |
| `precision_scheduler.py` | Engine jadwal presisi (WIB anchor, tick 1s, fallback, live relay) |
| `ffmpeg_controller.py` | FFmpeg headless controller (source→pipe→publisher, retry, lock, stats) |
| `generate_playlist.py` | CLI generate `.playlist` presisi via `ffprobe` durasi riil |
| `logger.py` | `TruncatingFileHandler` (rotasi log manual, known race condition) |
| `templates/dashboard.html` | UI utama (status, tree, fallback, rundown modal, stream output) |
| `templates/form.html` | Builder playlist manual (drag-drop, time picker) |
| `templates/login.html` | Login form (perlu CSRF token) |
| `static/app.js` | Frontend logic: polling, timer sync, modal, tree, fallback picker |
| `static/style.css` | Dark theme, responsive, **known duplicate class overrides** |
| `precision_playlists.json` | Persistensi jadwal presisi per tanggal (auto-save) |
| `fallback_videos.json` | Persistensi daftar video pengganti |
| `settings.json` | Persistensi stream output config, broadcast_start_hour |
| `docker-compose.yml` | Deploy container (gunicorn, volumes, env_file) |
| `Dockerfile` | **Known issues**: root user, no healthcheck, `|| true` masks pip fail |
| `test_ffmpeg_bridge.py` | Test bridge source→publisher pipe |
| `test_output_change.py` | Test runtime RTMP target switch |

---

## 6. Server Deployment

Silahkan minta aksess SSH server ke Salsa/Ipin
Jangan lupa izin ke Pak Eksan

Cara memperbarui aplikasi di Environment server:
1. cd playlist-dashboard-jitv
2. pull pembaruan dari git
3. rebuild dan restart docker (sudo docker compose up --build -d)

---

## 7. Troubleshooting Cepat

Gunakan sistem logging sebagai troubleshooting.
Jika masalah timbul di sisi frontend maka monitor error melalui inspect element dan inspect network.
Jika masalah timbul di sisi backend khususnya player/service ffmpeg gunakan 3 file log berikut:
1. `log_ffmpeg.log` berisi log transaksi ffmpeg
2. `stats_ffmpeg_src.log` berisi log ffmpeg source (pembacaan video yang diteruskan ke ffmpeg publisher)
3. `stats_ffmpeg_pub.log` berisi log ffmpeg publisher (penyiar video ke url tujuan)
4. Masuk ke docker container jika masalah timbul di sisi penggunaan resource (docker exec -it playout_app sh, ketik htop)

---

## 8. Rekomendasi Jangka Panjang

1. Sistem monitoring resource terintegrasi, saat ini aplikasi memiliki sistem monitor dalam container, belum di implementasikan ke aplikasi.
2. Pematangan fitur upload video, saat ini fitur upload video masih ditempatkan di folder sementara (built in aplikasi)

---

Cara run project di local/development:
1. Clone project ini dan pindah ke direktori project.
2. run di terminal: docker compose up --build

Cara melakukan pengujian secara lokal:
Alat dan bahan:
1. Repository project.
2. Akun youtube yang bisa live streaming, dilengkapi dengan stream key.
3. VLC desktop
4. Docker dan docker compose
5. File yml pengujian `pengujian.yml`
6. Copy isi file `pengujian.yml` ke `docker-compose.yml`
7. Lakukan perintah docker compose up -d --build
8. Setelah container terbuild, akses halaman `localhost:8043` via browser.
9. Siapkan video untuk di upload.
10. Siapkan url tujuan: jika menggunakan rtmp/rtsp pastikan cek IP address container `media` lalu isi url tujuan dengan format valid (contoh: rtmp://host:1935/live/test), jika menggunakan youtube maka copy paste stream key.
11. Cek IP address container dengan cara `docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' media`
12. Buat playlist atau import playlist.
13. Buka url tujuan sesuai outputnya.
14. Jika menggunakan url rtmp/rtsp: buka VLC dan play from network, isi url tujuan.

*Dokumen ini menggantikan versi lama. Simpan sebagai referensi utama serah terima.*
