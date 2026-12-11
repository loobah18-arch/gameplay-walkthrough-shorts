"""List and download gameplay source videos from a public Google Drive folder.

Used as the source for walkthrough shorts (phone-downloaded walkthroughs uploaded to Drive).
"""
from __future__ import annotations
import os, re, subprocess, json
from pathlib import Path
from typing import List, Dict, Optional

FOLDER_ID_DEFAULT = "1SqQsxBSdYzv5uXkZhtYxSDYlvdWYvbf_"


def list_folder_files(folder_id: str = FOLDER_ID_DEFAULT) -> List[Dict[str, str]]:
    """Return [{id,name}] for video files in a public Drive folder (via gdown/yt-dlp-free scrape)."""
    # Use the embeddedfolderview HTML (public folders) to extract ids+names.
    import urllib.request
    url = f"https://drive.google.com/embeddedfolderview?id={folder_id}#list"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    html = urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "ignore")
    # entries look like: <a href="https://drive.google.com/file/d/FILEID/view?..." target="_blank">NAME</a>
    items = []
    for m in re.finditer(r'href="https://drive\.google\.com/file/d/([a-zA-Z0-9_-]+)/view[^"]*".*?>([^<]+)<', html, re.S):
        fid, name = m.group(1), m.group(2).strip()
        if re.search(r'\.(mp4|mkv|webm|mov|m4v)$', name, re.I):
            items.append({"id": fid, "name": name})
    # fallback: gdown listing (works for some public folders)
    if not items:
        try:
            out = subprocess.run(["gdown", "--folder", f"https://drive.google.com/drive/folders/{folder_id}", "--dry-run"],
                                 capture_output=True, text=True, timeout=60)
            for line in (out.stdout + out.stderr).splitlines():
                m = re.search(r'([a-zA-Z0-9_-]{20,})\s+(\S+\.(?:mp4|mkv|webm|mov|m4v))', line, re.I)
                if m:
                    items.append({"id": m.group(1), "name": m.group(2)})
        except Exception:
            pass
    return items


def _looks_like_video(path: str) -> bool:
    if not os.path.isfile(path) or os.path.getsize(path) < 1_000_000:
        return False
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                           capture_output=True, text=True, timeout=30)
        return r.returncode == 0 and bool(r.stdout.strip())
    except Exception:
        return os.path.getsize(path) > 1_000_000


def download_file(file_id: str, dest: str) -> str:
    """Download a public Drive file to dest (returns dest)."""
    os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
    if _looks_like_video(dest):
        return dest
    if os.path.exists(dest):
        try: os.remove(dest)
        except Exception: pass
    url = f"https://drive.google.com/uc?id={file_id}"
    attempts = [
        ["gdown", "--id", file_id, "-O", dest, "--fuzzy"],
        ["gdown", "--fuzzy", "-O", dest, url],
        ["gdown", "-O", dest, f"https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm=t"],
        ["curl", "-L", "-o", dest, f"https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm=t"],
    ]
    last = ""
    for cmd in attempts:
        r = subprocess.run(cmd, text=True, capture_output=True)
        last = (r.stderr or r.stdout or "")[-300:]
        if _looks_like_video(dest):
            return dest
        if os.path.exists(dest):
            try: os.remove(dest)
            except Exception: pass
    # python gdown API (handles large-file confirm tokens in newer versions)
    try:
        import gdown as _gdown
        _gdown.download(id=file_id, output=dest, quiet=False, fuzzy=True)
        if _looks_like_video(dest):
            return dest
    except Exception as e:
        last = str(e)[-300:]
        if os.path.exists(dest):
            try: os.remove(dest)
            except Exception: pass
    raise RuntimeError(f"gdrive download failed: {last}")


def pick_next(folder_id: str = FOLDER_ID_DEFAULT, used_names: Optional[set] = None) -> Optional[Dict[str, str]]:
    files = list_folder_files(folder_id)
    used_names = used_names or set()
    for f in files:
        if f["name"] not in used_names and f["id"] not in used_names:
            return f
    return files[0] if files else None
