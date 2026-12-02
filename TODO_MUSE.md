# TODO & Agent Muse Prompt — TeleCord Video Sync (Telegram ↔ Discord)

Dokumen ini dirancang supaya kamu (atau teman yang baru clone repo ini) bisa langsung mengeksekusi seluruh setup & sinkronisasi **video channel Telegram → channel Discord secara otomatis tanpa upload 1 per 1** lewat **Agent Muse** (atau coding agent lainnya).

---

## 1. Copy-Paste Prompt untuk Agent Muse

Salin blok prompt di bawah ini, lalu paste langsung ke Agent Muse setelah membuka/clone repo `https://github.com/iAm-182/telecord`:

```text
Kamu adalah senior engineer yang bertugas men-setup dan menjalankan project TeleCord (https://github.com/iAm-182/telecord) dari awal sampai video di channel Telegram tersinkron otomatis ke channel Discord yang sesuai (tanpa harus upload manual 1 per 1).

Ikuti seluruh checklist di TODO_MUSE.md secara berurutan, jangan lewati verifikasi, dan JANGAN pernah commit file .env, *.session, data/, atau downloads/ ke git.

Aturan eksekusi:
1. Cek environment dulu (Python 3.11+, pip, dan cek apakah ffmpeg/ffprobe tersedia untuk mode auto-compress video >10MB).
2. Buat virtual environment (.venv), install requirements.txt, dan jalankan `pytest -v` untuk memastikan semua automated test lulus sebelum konfigurasi.
3. Tanyakan ke saya SATU kali saja kredensial yang dibutuhkan untuk mengisi `.env`:
   - Mode Discord:
     * Full Mode (disarankan — akses channel, DM member, slash commands `/channel`, `/dm`, `/sync`): `DISCORD_TOKEN` + `DISCORD_GUILD_ID` (+ panduan cepat buat token jika belum punya).
     * Atau Webhook-Only Mode (cepat, 1 arah sinkron video saja): `DISCORD_WEBHOOK_URL` / daftar `WEBHOOK_ROUTES` (`@channel_tg=https://discord.com/api/webhooks/...`).
   - Telegram: `TG_API_ID`, `TG_API_HASH` (dari https://my.telegram.org/apps), dan `TG_MODE=user` (`TG_PHONE`) agar bisa baca channel publik maupun privat sampai 2GB/4GB — atau `TG_MODE=bot` (`TG_BOT_TOKEN`).
   - Daftar pasangan channel yang mau disamakan videonya: `Telegram Channel A -> Discord Channel A`, `Telegram Channel B -> Discord Channel B`, dst.
   - Pilihan penanganan video yang melebihi batas upload Discord (10MB unboosted / 50MB Lv2 / 100MB Lv3):
     * `compress` (rekomendasi jika ffmpeg ada — otomatis compress video agar bisa langsung diputar inline di Discord, otomatis fallback ke `link` jika terlalu panjang/tanpa ffmpeg)
     * `link` (simpan lokal + kirim Embed berisi signed link ▶ Play/Stream & ⬇️ Download lewat file server bawaan)
     * `split` (pecah otomatis jadi `.part001`, `.part002` + SHA-256)
4. Tulis konfigurasi ke `.env` (pastikan gitignored), lalu pandu/jalankan:
   - Login Telegram sekali (jika `TG_MODE=user`): `python -m telecord.tg_login` dan catat `peer_id` (`-100...`) tiap channel Telegram sumber.
   - Verifikasi webhook (jika pakai webhook): `python -m telecord.test_webhook`.
   - Invite bot Discord dengan permission `536996864` + pastikan `SERVER MEMBERS INTENT` & `MESSAGE CONTENT INTENT` aktif.
5. Mapping setiap pasangan channel Telegram → Discord dengan preset `video_only=True` (ekstensi `.mp4,.mov,.mkv,.webm,.avi,.m4v`) via `/sync map` di Discord atau `INITIAL_ROUTES` / `WEBHOOK_ROUTES` di `.env`.
6. Jalankan sinkronisasi massal video lama (backfill) biar isi channel Telegram & Discord langsung sama tanpa upload 1 per 1:
   - Uji coba dulu 5 video terakhir: `python -m telecord.sync_all --video-only --limit 5`
   - Setelah dikonfirmasi masuk rapi di Discord, tarik semua video: `python -m telecord.sync_all --video-only --limit 0` (aman diulang/resume karena sudah ada deduplikasi SQLite di `data/telecord.db`).
7. Terakhir jalankan daemon sinkronisasi real-time: `python run.py` agar setiap video baru yang masuk ke channel Telegram otomatis tersinkron ke channel Discord pasangannya, sekaligus mengaktifkan command `/channel` dan `/dm`.
8. Laporkan hasil verifikasi setiap tahap dan centang progress checklist di TODO_MUSE.md (lokal, jangan push kredensial).
```

---

## 2. Execution TODO Checklist (Step-by-Step)

### Phase 1 — Clone & Environment Check
- [ ] Clone repo:
  ```bash
  git clone https://github.com/iAm-182/telecord.git
  cd telecord
  ```
- [ ] Buat `.venv` & install dependencies:
  ```bash
  # Windows (PowerShell):
  python -m venv .venv
  .\.venv\Scripts\pip.exe install -r requirements.txt

  # Linux / macOS:
  python3 -m venv .venv
  source .venv/bin/activate
  pip install -r requirements.txt
  ```
- [ ] Jalankan test suite untuk pastikan semua modul sehat:
  ```bash
  pytest -v
  ```
- [ ] *(Opsional tapi disarankan untuk video >10MB)* Cek apakah `ffmpeg` & `ffprobe` terpasang:
  ```bash
  ffmpeg -version && ffprobe -version
  ```
  * Jika ada → bisa pakai `DEFAULT_LARGE_FILE_MODE=compress` supaya video >10MB otomatis dikompres & langsung bisa diputar inline di Discord.
  * Jika belum ada → pakai `DEFAULT_LARGE_FILE_MODE=link` (video tetap tersinkron rapi dengan tombol **▶ Play/Stream** & **⬇️ Download**).

### Phase 2 — Siapkan Kredensial Discord & Telegram
- [ ] Salin `.env.example` menjadi `.env`:
  ```bash
  cp .env.example .env
  ```
- [ ] **Opsi A — Discord Full Bot Mode (Disarankan: akses channel + DM member + slash commands + sync video):**
  1. Buka `https://discord.com/developers/applications` → **New Application** → **Create**.
  2. Tab **General Information** → salin **Application ID** (`<CLIENT_ID>`).
  3. Tab **Bot** → **Reset Token** → salin ke `DISCORD_TOKEN=` di `.env`.
  4. Tab **Bot** → nyalakan **SERVER MEMBERS INTENT** + **MESSAGE CONTENT INTENT** → **Save Changes**.
  5. Invite bot ke server Discord kamu (ganti `<CLIENT_ID>`):
     ```text
     https://discord.com/oauth2/authorize?client_id=<CLIENT_ID>&permissions=536996864&scope=bot%20applications.commands
     ```
  6. Isi `DISCORD_GUILD_ID=` di `.env` (klik kanan nama server Discord → *Copy Server ID* setelah aktifkan *Developer Mode*).
- [ ] **Opsi B — Discord Webhook-Only Mode (Cepat, 1 arah sinkron video tanpa Bot Token):**
  1. Di tiap channel Discord tujuan: *Edit Channel → Integrations → Webhooks → New Webhook → Copy Webhook URL*.
  2. Isi di `.env`:
     ```env
     DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/ID/TOKEN
     WEBHOOK_ROUTES=@channel_tg_1=https://discord.com/api/webhooks/ID1/TOKEN1;@channel_tg_2=https://discord.com/api/webhooks/ID2/TOKEN2
     ```
  3. Verifikasi webhook valid:
     ```bash
     python -m telecord.test_webhook
     ```
- [ ] **Telegram MTProto Credentials:**
  1. Buka `https://my.telegram.org/apps` → login → salin `API ID` & `API Hash` ke `TG_API_ID=` dan `TG_API_HASH=` di `.env`.
  2. Set `TG_MODE=user` dan isi `TG_PHONE=+62...` (bisa akses **semua channel publik maupun privat** yang akun Telegram kamu join, tanpa perlu jadi admin, limit download 2GB/4GB).
  3. Login Telegram sekali saja + lihat daftar ID channel yang diikuti:
     ```bash
     python -m telecord.tg_login
     ```
     *(Catat `peer_id` seperti `-1001234567890` atau `@username` tiap channel Telegram sumber video).*

### Phase 3 — Mapping Channel Video Telegram → Discord
- [ ] Pilih mode file besar di `.env`:
  ```env
  DEFAULT_LARGE_FILE_MODE=compress   # atau: link | split | meta
  DEFAULT_MAX_DOWNLOAD_MB=500
  DEFAULT_KEEP_LOCAL=true
  ```
- [ ] **Jika pakai Full Bot Mode:** jalankan `python run.py`, lalu di Discord jalankan:
  ```text
  /sync channels
  /sync map tg_source:@channel_video_a discord_channel:#video-a video_only:True large_file_mode:compress
  /sync map tg_source:-1001234567890 discord_channel:#video-b video_only:True large_file_mode:compress
  /sync routes
  ```
- [ ] **Jika pakai Webhook-Only Mode / Otomatis via `.env`:** pastikan `WEBHOOK_ROUTES` (atau `INITIAL_ROUTES=@channel_video_a=CHANNEL_DISCORD_ID`) sudah diisi untuk setiap pasangan channel.

### Phase 4 — Samakan Semua Video Lama Sekaligus (Tanpa Upload 1 per 1)
- [ ] Uji coba dulu 5 video terakhir untuk memastikan kualitas & channel tujuan sudah pas:
  ```bash
  python -m telecord.sync_all --video-only --limit 5
  ```
- [ ] Cek hasilnya di channel Discord tujuan. Jika sudah sesuai, sinkronkan **SELURUH** video di semua route aktif:
  ```bash
  python -m telecord.sync_all --video-only --limit 0
  ```
  *(Bisa juga langsung dari dalam Discord lewat `/sync backfill route_id:1 limit:0 video_only:True`.)*
  *(Aman jika berhenti di tengah jalan — tinggal jalankan lagi, video yang sudah terkirim otomatis di-skip oleh tabel deduplikasi SQLite `synced_messages`.)*

### Phase 5 — Aktifkan Real-Time Auto-Sync 24/7
- [ ] Jalankan bot & listener real-time:
  ```bash
  python run.py
  ```
- [ ] Test live: post 1 video baru di channel Telegram yang sudah di-map → pastikan otomatis muncul di channel Discord pasangannya dalam beberapa detik.
- [ ] Cek status live di Discord:
  ```text
  /sync status
  /channel list
  ```

---

## 3. Troubleshooting Cepat

| Masalah | Penyebab & Solusi |
| :--- | :--- |
| Video >10 MB tidak langsung play inline di Discord | Server Discord tanpa Boost limitnya 10 MB. Install `ffmpeg` + set `large_file_mode=compress`, **atau** gunakan `large_file_mode=link` (set `FILE_SERVER_PUBLIC_URL` ke IP publik/Tailscale/domain agar tombol **▶ Play/Stream** & **⬇️ Download** bisa diklik semua member). |
| `/sync` atau `/dm` tidak muncul di Discord | Pastikan `DISCORD_GUILD_ID` terisi di `.env`, bot di-invite dengan scope `bot` + `applications.commands`, atau ketik `!sync_tree` di channel server. |
| `/dm role` hanya mengirim ke 0 member | Nyalakan **SERVER MEMBERS INTENT** di Discord Developer Portal → Bot → Save Changes, lalu restart `run.py`. |
| Channel privat Telegram tidak ketemu | Wajib pakai `TG_MODE=user`, pastikan akun Telegram sudah join channel tersebut, lalu pakai `peer_id` (`-100...`) dari output `/sync channels` atau `python -m telecord.tg_login`. |
| Bot mengirim video ganda saat di-restart | Tidak akan terjadi selama `data/telecord.db` tidak dihapus (setiap pasangan `route_id + tg_peer_id + tg_message_id` unik di SQLite). |
