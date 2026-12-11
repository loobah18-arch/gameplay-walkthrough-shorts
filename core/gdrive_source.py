import json
import os
import re
import subprocess
import time
from typing import List, Dict, Optional

FOLDER_ID_DEFAULT = "1SqQsxBSdYzv5uXkZhtYxSDYlvdWYvbf_"


def rclone_config_path() -> str:
    rc = (os.environ.get("RCLONE_CONFIG") or "").strip()
    if not rc:
        return ""
    cfg = os.path.join(os.environ.get("RUNNER_TEMP") or os.environ.get("TEMP_DIR") or "/tmp", "rclone.conf")
    os.makedirs(os.path.dirname(cfg), exist_ok=True)
    try:
        existing = open(cfg).read()
    except Exception:
        existing = ""
    if existing != rc:
        with open(cfg, "w") as f:
            f.write(rc)
    return cfg


def list_folder_videos(folder_id: Optional[str] = None) -> List[Dict]:
    """List video files in a Drive folder. Prefers rclone (auth, reliable) when RCLONE_CONFIG is set."""
    folder_id = (folder_id or os.environ.get("GDRIVE_FOLDER_ID") or FOLDER_ID_DEFAULT).strip()
    cfg = rclone_config_path()
    remote = os.environ.get("GDRIVE_RCLONE_REMOTE", "gdrive").strip() or "gdrive"
    if cfg:
        try:
            cmd = ["rclone", "lsjson", f"{remote}:", "--config", cfg, "--drive-root-folder-id", folder_id, "--files-only"]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            if r.returncode == 0 and r.stdout.strip():
                data = json.loads(r.stdout)
                out = []
                for it in data:
                    name = it.get("Name") or it.get("Path") or ""
                    if not re.search(r"\.(mp4|mkv|mov|webm|m4v)$", name, re.I):
                        continue
                    out.append({"id": it.get("ID", ""), "name": name, "size": int(it.get("Size") or 0), "rclone_path": it.get("Path") or name})
                if out:
                    return out
        except Exception:
            pass
    # public fallback: embeddedfolderview (no auth)
    cmd = ["curl", "-fsSL", f"https://drive.google.com/embeddedfolderview?id={folder_id}#list"]
    r = subprocess.run(cmd, capture_output=True, text=True)
    html = r.stdout or ""
    items = []
    for m in re.finditer(r'/file/d/([a-zA-Z0-9_-]+)/view[^>]*>[^<]*<[^>]*>(?:<[^>]*>)*([^<]+)<', html):
        fid, name = m.group(1), m.group(2).strip()
        items.append({"id": fid, "name": name})
    if not items:
        for m in re.finditer(r'/file/d/([a-zA-Z0-9_-]+)', html):
            fid = m.group(1)
            name_m = re.search(rf'{re.escape(fid)}[^>]*>([^<]{{3,120}})<', html)
            name = name_m.group(1).strip() if name_m else fid
            items.append({"id": fid, "name": name})
    seen = set(); out = []
    for it in items:
        if it["id"] in seen:
            continue
        seen.add(it["id"]); out.append(it)
    videos = [it for it in out if re.search(r"\.(mp4|mkv|mov|webm|m4v)$", it.get("name", ""), re.I)]
    return videos or out


def pick_next_video(history: List[Dict], folder_id: Optional[str] = None) -> Optional[Dict]:
    """Pick the next unused video from the folder (oldest name order, skip used ids/names)."""
    videos = list_folder_videos(folder_id)
    if not videos:
        return None
    used_ids = {str(h.get("gdrive_file_id") or h.get("source_video_id") or "") for h in history}
    used_names = {str(h.get("source_name") or h.get("cutscene_title") or "") for h in history}
    # stable order by name
    videos.sort(key=lambda x: (x.get("name") or "").lower())
    for v in videos:
        if v["id"] in used_ids or v.get("name") in used_names:
            continue
        return v
    # all used -> recycle oldest
    return videos[0] if videos else None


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
    """Download a Drive file to dest (returns dest). Uses rclone when configured (reliable for large files)."""
    os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
    if _looks_like_video(dest):
        return dest
    if os.path.exists(dest):
        try: os.remove(dest)
        except Exception: pass

    cfg = rclone_config_path()
    remote = os.environ.get("GDRIVE_RCLONE_REMOTE", "gdrive").strip() or "gdrive"
    if cfg:
        # download by name/path (reliable) then by copyid
        folder_id = (os.environ.get("GDRIVE_FOLDER_ID") or FOLDER_ID_DEFAULT).strip()
        names = []
        name_hint = os.environ.get("GDRIVE_FILE_NAME", "").strip()
        if name_hint:
            names.append(name_hint)
        try:
            for it in list_folder_videos(folder_id):
                if it.get("id") == file_id and it.get("name"):
                    names.append(it["name"])
        except Exception:
            pass
        for name in dict.fromkeys(names):
            cmd = ["rclone", "copyto", f"{remote}:{name}", dest, "--config", cfg, "--drive-root-folder-id", folder_id, "--progress"]
            r = subprocess.run(cmd, text=True, capture_output=True)
            if _looks_like_video(dest):
                return dest
            last = (r.stderr or r.stdout or "")[-300:]
            if os.path.exists(dest) and not _looks_like_video(dest):
                try: os.remove(dest)
                except Exception: pass
        # last resort: backend copyid (needs dir arg)
        cmd = ["rclone", "backend", "copyid", f"{remote}:", file_id, dest, "--config", cfg, "--drive-root-folder-id", folder_id]
        r = subprocess.run(cmd, text=True, capture_output=True)
        if _looks_like_video(dest):
            return dest
        last = (r.stderr or r.stdout or "")[-300:]
        if os.path.exists(dest) and not _looks_like_video(dest):
            try: os.remove(dest)
            except Exception: pass
        # fall through to public attempts

    url = f"https://drive.google.com/uc?id={file_id}"
    attempts = [
        ["gdown", "--id", file_id, "-O", dest],
        ["gdown", url, "-O", dest],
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
    try:
        import gdown as _gdown
        _gdown.download(id=file_id, output=dest, quiet=False)
        if _looks_like_video(dest):
            return dest
    except Exception as e:
        last = str(e)[-300:]
        if os.path.exists(dest):
            try: os.remove(dest)
            except Exception: pass
    raise RuntimeError(f"gdrive download failed: {last}")


def render_section_cmd(file_id: str, start: float, duration: float, out_path: str) -> list:
    """ffmpeg command that cuts a section. For gdown-downloaded local files use local path; this is a helper."""
    return ["ffmpeg", "-y", "-ss", str(start), "-i", out_path, "-t", str(duration), "-c", "copy", out_path]


def start_rclone_serve(folder_id: Optional[str] = None, port: int = 18080):
    """Start `rclone serve http` for the Drive folder. Returns (process, base_url) or (None, '')."""
    cfg = rclone_config_path()
    if not cfg:
        return None, ""
    remote = os.environ.get("GDRIVE_RCLONE_REMOTE", "gdrive").strip() or "gdrive"
    folder_id = (folder_id or os.environ.get("GDRIVE_FOLDER_ID") or FOLDER_ID_DEFAULT).strip()
    cmd = ["rclone", "serve", "http", f"{remote}:", "--config", cfg,
           "--drive-root-folder-id", folder_id, "--addr", f"127.0.0.1:{port}", "--read-only"]
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        return None, ""
    # wait for server
    for _ in range(10):
        try:
            r = subprocess.run(["curl", "-fsS", f"http://127.0.0.1:{port}/"], capture_output=True, text=True, timeout=2)
            if r.returncode == 0:
                return p, f"http://127.0.0.1:{port}"
        except Exception:
            pass
        time.sleep(1)
    return p, f"http://127.0.0.1:{port}"


def stop_rclone_serve(proc):
    try:
        if proc:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except Exception:
                proc.kill()
    except Exception:
        pass


# back-compat alias
def list_folder_files(folder_id: Optional[str] = None) -> List[Dict]:
    return list_folder_videos(folder_id)
