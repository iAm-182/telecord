# TeleCord Bridge

Bot Discord multifungsi + engine sinkronisasi & downloader **video/file antar channel Telegram → Discord** secara real-time maupun bulk backfill (menyamakan isi video channel Telegram & Discord tanpa upload manual 1 per 1).

> **Mau langsung dieksekusi pakai Agent Muse?** Buka **[TODO_MUSE.md](./TODO_MUSE.md)** — berisi copy-paste prompt siap pakai + checklist lengkap untuk langsung setup & sinkron video dari awal sampai jalan.

## Fitur Utama

1. **Akses & Manajemen Channel Discord (`/channel`)**
   - `/channel list` — Lihat semua channel + ID + status izin baca/tulis bot.
   - `/channel info` — Detail channel, topic, slowmode, pinned count, dan batas upload server.
   - `/channel read` — Baca histori pesan & daftar lampiran channel.
   - `/channel send` — Kirim teks / Embed berwarna + file lampiran ke channel tujuan.
   - `/channel purge` — Hapus pesan terbaru (opsional filter per member).
   - `/channel mirror` — Salin/forward pesan beserta lampiran antar channel Discord.

2. **Pesan ke Member / DM (`/dm`)**
   - `/dm user` — Kirim DM (teks/Embed + lampiran) ke satu member.
   - `/dm role` — Broadcast DM ke seluruh member dalam satu role (skip bot, rate-limited, tahan DM tertutup, audit log lengkap).
   - `/dm members` — Inspeksi daftar member sebelum kirim pesan.
   - `/dm history` — Riwayat pengiriman DM dari SQLite (`sent`, `blocked`, `error`).

3. **Sinkronisasi & Download Antar Channel Telegram → Discord (`/sync`)**
   - Mendukung **MTProto User Session (`TG_MODE=user`)** untuk mengakses **channel publik maupun privat** yang diikuti akun Telegram (tanpa perlu jadi admin, limit download hingga 2GB/4GB), maupun **Bot Mode (`TG_MODE=bot`)**.
   - **Multi-Route Mapping** (`/sync map`, `/sync routes`, `/sync toggle`, `/sync unmap`): 1:1, 1:N, atau N:1 antar channel Telegram ↔ Discord, aktif instan tanpa restart.
   - **Album / Media Group Batching**: foto/video album di Telegram dikumpulkan dan dikirim utuh ke Discord (maks 10 lampiran per pesan, otomatis dipecah batch agar tidak pernah kena limit payload Discord).
   - **Deduplikasi SQLite**: mencegah postingan ganda saat restart atau backfill.
   - **Preset Video-Only & Bulk Backfill Tanpa Upload 1 per 1**:
     - `/sync map ... video_only:True` otomatis memfilter khusus video (`.mp4,.mov,.mkv,.webm,.avi,.m4v`).
     - `/sync backfill <route_id> limit:0 video_only:True` atau CLI `python -m telecord.sync_all --video-only --limit 0` menyamakan seluruh koleksi video lama dari Telegram → Discord secara berurutan dengan deduplikasi SQLite.
   - **Penanganan File/Video Besar (> limit upload Discord 10/50/100 MB)**:
     - `compress`: auto-compress video via `ffmpeg` (H.264/AAC `+faststart`) agar langsung bisa diputar inline di Discord (fallback otomatis ke `link` jika `ffmpeg` tidak terpasang atau video terlalu panjang).
     - `link`: simpan file ke `downloads/` + buat signed HMAC-SHA256 link **▶ Play/Stream** (`/stream/...`) & **⬇️ Download** (`/dl/...`) lewat HTTP file server bawaan (support HTTP Range resume).
     - `split`: auto-pecah file jadi `.part001`, `.part002`, ... + tampilkan perintah gabung & SHA-256.
     - `meta`: simpan lokal + kirim Embed metadata & path file.
   - **Direct Link Downloader**:
     - `/sync download` — download file atau seluruh album langsung dari link `https://t.me/...` atau `https://t.me/c/...`.

## Setup Cepat

### 1. Persiapan Discord Bot (Full Mode: `/channel`, `/dm`, `/sync`)
1. Buka [Discord Developer Portal](https://discord.com/developers/applications) → **New Application** → beri nama (mis. `TeleCord`) → buka tab **Bot**.
2. Aktifkan **Privileged Gateway Intents** lalu klik **Save Changes**:
   - `SERVER MEMBERS INTENT` (wajib untuk `/dm role` & `/dm members`)
   - `MESSAGE CONTENT INTENT` (wajib untuk `/channel read` & `!sync_tree`)
3. Klik **Reset Token** → salin **Bot Token** ke `DISCORD_TOKEN` di `.env`.
4. Invite bot ke server via **OAuth2 → URL Generator**:
   - **Scopes**: centang `bot` dan `applications.commands`
   - **Bot Permissions** (integer: `536996864`): `View Channels`, `Send Messages`, `Manage Messages`, `Embed Links`, `Attach Files`, `Read Message History`, `Manage Webhooks`.
   - Atau langsung buka URL invite dengan mengganti `<CLIENT_ID>` (Application ID di tab *General Information*):
     ```text
     https://discord.com/oauth2/authorize?client_id=<CLIENT_ID>&permissions=536996864&scope=bot%20applications.commands
     ```

> **Catatan Webhook-Only Mode:** Jika hanya butuh sinkronisasi satu arah Telegram → 1 channel Discord tanpa akses member/DM/slash command, kamu bisa isi `DISCORD_WEBHOOK_URL` + `WEBHOOK_ROUTES=@channel_tg=https://discord.com/api/webhooks/...` tanpa `DISCORD_TOKEN`. Cek validitas webhook dengan `python -m telecord.test_webhook`.

### 2. Persiapan Telegram
- Ambil `API ID` dan `API Hash` di [my.telegram.org/apps](https://my.telegram.org/apps).
- Pilih mode di `.env`:
  - `TG_MODE=user` (disarankan): jalankan login sekali dengan `.venv\Scripts\python.exe -m telecord.tg_login` (input nomor HP + OTP + 2FA jika aktif).
  - `TG_MODE=bot`: isi `TG_BOT_TOKEN` dari `@BotFather` (bot Telegram wajib dijadikan Admin di channel Telegram sumber).

### 3. Konfigurasi & Jalankan
```powershell
cd E:\telecord
Copy-Item .env.example .env
# Edit .env (isi DISCORD_TOKEN, DISCORD_GUILD_ID, TG_API_ID, TG_API_HASH, dll)

# Jika TG_MODE=user, login Telegram sekali saja:
.\.venv\Scripts\python.exe -m telecord.tg_login

# Jalankan bot:
.\.venv\Scripts\python.exe run.py
```

## Menjalankan Automated Test Suite
```powershell
cd E:\telecord
.\.venv\Scripts\pytest.exe -v
```
