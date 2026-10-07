import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def probe(path):
    result = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", path],
                            check=True, capture_output=True, text=True)
    return json.loads(result.stdout)


def main():
    parser = argparse.ArgumentParser(description="Verificar descarga real de video y extraccion MP3")
    parser.add_argument("url")
    args = parser.parse_args()
    os.environ["TELEGRAM_BOT_TOKEN"] = ""
    import app

    with tempfile.TemporaryDirectory(prefix="reclip-media-") as directory:
        app.DOWNLOAD_DIR = directory
        info = app.fetch_video_info(args.url)
        video_formats = [f for f in info.get("formats", [])
                         if f.get("vcodec") not in (None, "none") and f.get("height") and f.get("ext") == "mp4"]
        selected = min(video_formats, key=lambda f: f["height"])
        results = []
        for choice in ("video", "audio"):
            path, _ = app.download_sync(choice, args.url, choice,
                                        format_id=selected["format_id"] if choice == "video" else None)
            metadata = probe(path)
            codecs = {s["codec_type"]: s["codec_name"] for s in metadata["streams"]}
            if "audio" not in codecs or (choice == "video" and "video" not in codecs):
                raise ValueError(f"Pistas incompletas en {choice}")
            if choice == "audio" and codecs["audio"] != "mp3":
                raise ValueError("La extraccion no ha producido audio MP3")
            duration = float(metadata["format"]["duration"])
            if duration <= 0:
                raise ValueError("El archivo descargado no tiene duracion valida")
            results.append({"choice": choice, "codecs": codecs, "duration": duration,
                            "bytes": Path(path).stat().st_size})
        print(json.dumps({"url": args.url, "formats": len(info["formats"]), "downloads": results}, indent=2))


if __name__ == "__main__":
    main()
