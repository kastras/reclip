# ReClip

A self-hosted, open-source video and audio downloader with a clean web UI. Paste links from YouTube, TikTok, Instagram, Twitter/X, and 1000+ other sites — download as MP4 or MP3.

![Python](https://img.shields.io/badge/python-3.12-blue)
![License](https://img.shields.io/badge/license-MIT-green)

https://github.com/user-attachments/assets/419d3e50-c933-444b-8cab-a9724986ba05

![ReClip MP3 Mode](assets/preview-mp3.png)

## Features

- Download videos from 1000+ supported sites (via [yt-dlp](https://github.com/yt-dlp/yt-dlp))
- MP4 video or MP3 audio extraction
- Quality/resolution picker
- Bulk downloads — paste multiple URLs at once
- Automatic URL deduplication
- Clean, responsive UI — no frameworks, no build step
- Single Python file backend (~150 lines)

## Quick Start

```bash
brew install python@3.12 ffmpeg deno
git clone https://github.com/kastras/reclip.git
cd reclip
./reclip.sh
```

Open **http://localhost:8899**.

Or with Docker:

```bash
python3 tools/release.py check --image reclip:candidate
python3 tools/release.py deploy --approve-image sha256:FULL_IMAGE_ID
```

Create `.env` from `.env.example` before deploying. Use the image ID from
`reports/approval.json`, which is only generated when dependency/image scans and tests pass.
See [Dependency and deployment workflow](docs/DEPENDENCIES.md) for update proposals,
Portainer deployment, blocked findings and rollback. Packages are not updated at container startup.

## Usage

1. Paste one or more video URLs into the input box
2. Choose **MP4** (video) or **MP3** (audio)
3. Click **Fetch** to load video info and thumbnails
4. Select quality/resolution if available
5. Click **Download** on individual videos, or **Download All**

## Telegram Bot (Optional)

You can control ReClip from Telegram and receive files directly in chat.

1. Create a bot with [@BotFather](https://t.me/BotFather)
2. Export your token before starting ReClip:

```bash
export TELEGRAM_BOT_TOKEN="123456:your_token_here"
./reclip.sh
```

On Windows PowerShell:

```powershell
$env:TELEGRAM_BOT_TOKEN="123456:your_token_here"
python app.py
```

Then message your bot with a video URL. ReClip will reply with a Telegram menu where you can choose:

- Best video quality
- MP3 audio
- Specific available resolutions (for example, 1080p/720p)

## Supported Sites

Anything [yt-dlp supports](https://github.com/yt-dlp/yt-dlp/blob/master/supportedsites.md), including:

YouTube, TikTok, Instagram, Twitter/X, Reddit, Facebook, Vimeo, Twitch, Dailymotion, SoundCloud, Loom, Streamable, Pinterest, Tumblr, Threads, LinkedIn, and many more.

## Stack

- **Backend:** Python + Flask (~150 lines)
- **Frontend:** Vanilla HTML/CSS/JS (single file, no build step)
- **Download engine:** [yt-dlp](https://github.com/yt-dlp/yt-dlp) + [ffmpeg](https://ffmpeg.org/)
- **Dependencies:** Flask, yt-dlp with EJS, gallery-dl, python-telegram-bot and Gunicorn;
  all Python dependencies are locked with hashes. YouTube uses Deno; Docker builds hash-pinned FFmpeg
  in an isolated stage with a separate binary inventory and vulnerability check.

## Disclaimer

This tool is intended for personal use only. Please respect copyright laws and the terms of service of the platforms you download from. The developers are not responsible for any misuse of this tool.

## License

[MIT](LICENSE)
