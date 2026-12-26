"""
YouTube Shorts Uploader & History State Manager.
Publishes finished Shorts to the target YouTube channel when OAuth is configured,
and records all runs into upload_history.json to enforce zero duplicate cutscenes.
"""
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Any, Optional, List

from config.settings import ROOT_DIR
from core.seo_optimizer import build_seo_metadata

UPLOAD_HISTORY_PATH = os.path.join(ROOT_DIR, "upload_history.json")


def _resolve_oauth_env() -> Dict[str, Optional[str]]:
    """Resolves YouTube OAuth env vars supporting both YOUTUBE_* and bare secret names."""
    client_secret = (os.environ.get("YOUTUBE_CLIENT_SECRET") or os.environ.get("CLIENT_SECRET") or "").strip()
    refresh_token = (os.environ.get("YOUTUBE_REFRESH_TOKEN") or os.environ.get("REFRESH_TOKEN") or "").strip()
    client_id_env = (os.environ.get("YOUTUBE_CLIENT_ID") or os.environ.get("CLIENT_ID") or "").strip()

    creds_data = json.loads(client_secret) if client_secret.startswith("{") else {}
    app_block = creds_data.get("installed") or creds_data.get("web") or {}
    client_id = app_block.get("client_id") or client_id_env
    client_secret_val = app_block.get("client_secret") or client_secret
    stored = _stored_refresh_token()
    if stored:
        refresh_token = stored
    return {
        "client_id": client_id,
        "client_secret": client_secret_val,
        "refresh_token": refresh_token,
    }


TOKEN_ENC_PATH = os.path.join(ROOT_DIR, "analytics", "token.enc")


def _stored_refresh_token(path: str = TOKEN_ENC_PATH) -> str:
    """
    Refresh token saved by yt_analytics_auth.yml (exchange mode): AES-256 encrypted with the
    OAuth client secret, so it is useless without that secret. It is the newest sign-in
    (upload + readonly + analytics scopes), so it is preferred over the YOUTUBE_REFRESH_TOKEN
    secret, which the user cannot update from a phone. Returns '' when absent or undecryptable.
    """
    raw_secret = os.environ.get("YOUTUBE_CLIENT_SECRET") or os.environ.get("CLIENT_SECRET") or ""
    if not raw_secret or not os.path.exists(path):
        return ""
    import subprocess
    try:
        p = subprocess.run(
            ["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "200000", "-a",
             "-pass", "env:_YT_TOKEN_PASS", "-in", path],
            capture_output=True, timeout=20, env={**os.environ, "_YT_TOKEN_PASS": raw_secret},
        )
        tok = p.stdout.decode().strip() if p.returncode == 0 else ""
        return tok if tok.startswith("1//") or len(tok) > 30 else ""
    except Exception:
        return ""


def build_youtube_client():
    """Builds an authenticated YouTube Data API v3 client from env secrets, or returns None."""
    oauth = _resolve_oauth_env()
    if not (oauth["client_id"] and oauth["client_secret"] and oauth["refresh_token"]):
        return None

    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    creds = Credentials(
        token=None,
        refresh_token=oauth["refresh_token"],
        token_uri="https://oauth2.googleapis.com/token",
        client_id=oauth["client_id"],
        client_secret=oauth["client_secret"],
    )
    return build("youtube", "v3", credentials=creds)


class YouTubeUploader:
    """Handles channel uploads and persists non-repeating upload history."""

    def __init__(self, history_path: str = UPLOAD_HISTORY_PATH):
        self.history_path = history_path

    def load_history(self) -> List[Dict[str, Any]]:
        if not os.path.isfile(self.history_path):
            return []
        try:
            with open(self.history_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, list) else data.get("entries", [])
        except Exception:
            return []

    def record_upload(
        self,
        video_file: str,
        title: str,
        game_name: str,
        source_video_id: str,
        cutscene_title: str,
        top_question: str = "",
        published: bool = False,
        youtube_id: Optional[str] = None,
        duration: float = 0.0,
        extra: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Appends entry to upload_history.json with timestamp and metadata."""
        history = self.load_history()
        now_iso = datetime.now(timezone.utc).isoformat()

        entry = {
            "timestamp": now_iso,
            "title": title,
            "game_name": game_name,
            "source_video_id": source_video_id,
            "cutscene_title": cutscene_title,
            "top_question": top_question,
            "file": os.path.basename(video_file),
            "duration": round(duration, 2),
            "published": published,
            "youtube_id": youtube_id or "",
            "status": "published" if published else "ready_for_upload",
        }
        if extra:
            for k, v in extra.items():
                if v in (None, "") or (published and k == "status"):
                    continue
                entry[k] = v

        history.append(entry)
        try:
            with open(self.history_path, "w", encoding="utf-8") as f:
                json.dump(history, f, indent=2, ensure_ascii=False)
            print(f"📝 Recorded in {self.history_path}: '{title}' ({source_video_id})")
        except Exception as e:
            print(f"⚠️ Warning: Failed to write to {self.history_path}: {e}")

        # Passive best-upload-time learning (no-op unless metrics present; never blocks upload).
        try:
            from core.upload_tuner import record_observation
            record_observation(entry)
        except Exception:
            pass

        return entry

    def publish_short(
        self,
        video_path: str,
        title: str,
        game_name: str,
        source_video_id: str,
        cutscene_title: str,
        top_question: str = "",
        duration: float = 0.0,
        privacy_status: str = "public",
        transcript: str = "",
        extra: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Uploads Short to YouTube if credentials exist, or saves clean metadata artifact.
        """
        history = self.load_history()
        seo = build_seo_metadata(
            title=title,
            game_name=game_name,
            source_video_id=source_video_id,
            cutscene_title=cutscene_title,
            top_question=top_question,
            transcript=transcript,
            history_records=history,
        )
        seo_title = seo["title"]

        oauth = _resolve_oauth_env()
        if not (oauth["client_id"] and oauth["client_secret"] and oauth["refresh_token"]):
            print("\n=======================================================")
            print("ℹ️ YouTube Channel Not Connected Yet")
            print("   Output Short is saved and ready in the output directory.")
            print("   To enable automatic publishing, set GitHub Secrets:")
            print("   - YOUTUBE_CLIENT_ID (or CLIENT_ID)")
            print("   - YOUTUBE_CLIENT_SECRET (or CLIENT_SECRET)")
            print("   - YOUTUBE_REFRESH_TOKEN (or REFRESH_TOKEN)")
            print("=======================================================\n")
            return self.record_upload(
                video_file=video_path,
                title=seo_title,
                game_name=game_name,
                source_video_id=source_video_id,
                cutscene_title=cutscene_title,
                top_question=top_question,
                published=False,
                duration=duration,
                extra=extra,
            )

        print(f"🚀 Publishing Short to YouTube: '{seo_title}'...")
        print(f"🔎 SEO Tags ({len(seo['tags'])}): {', '.join(seo['tags'][:8])}...")
        # Authenticated upload logic using google-api-python-client
        try:
            from googleapiclient.http import MediaFileUpload

            youtube = build_youtube_client()
            if youtube is None:
                raise RuntimeError("Missing YouTube OAuth client credentials")

            body = {
                "snippet": {
                    "title": seo_title,
                    "description": seo["description"],
                    "tags": seo["tags"],
                    "categoryId": "20",  # Gaming
                    "defaultLanguage": "en",
                    "defaultAudioLanguage": "en",
                },
                "status": {
                    "privacyStatus": privacy_status,
                    "selfDeclaredMadeForKids": False,
                },
            }

            media = MediaFileUpload(video_path, chunksize=-1, resumable=True, mimetype="video/mp4")
            req = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
            resp = req.execute()
            yt_id = resp.get("id")
            print(f"🎉 Short successfully published! URL: https://youtube.com/shorts/{yt_id}")

            return self.record_upload(
                video_file=video_path,
                title=seo_title,
                game_name=game_name,
                source_video_id=source_video_id,
                cutscene_title=cutscene_title,
                top_question=top_question,
                published=True,
                youtube_id=yt_id,
                duration=duration,
                extra=extra,
            )
        except Exception as e:
            print(f"⚠️ YouTube upload error ({e}). Saving artifact safely without publishing.")
            return self.record_upload(
                video_file=video_path,
                title=seo_title,
                game_name=game_name,
                source_video_id=source_video_id,
                cutscene_title=cutscene_title,
                top_question=top_question,
                published=False,
                duration=duration,
                extra=extra,
            )
