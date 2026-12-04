#!/usr/bin/env python3
"""
Slack channel image collector.

Downloads every image file posted in a Slack channel (optionally including
thread replies) and records the original message text, timestamp, author and
permalink for each image in metadata.csv / metadata.jsonl.

Usage:
    cp .env.example .env               # then set SLACK_TOKEN=xoxb-... (or xoxp-)
    python slack_image_collector.py --channel C0123456789
    python slack_image_collector.py --channel general --since 2026-01-01 --threads
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError
from slack_sdk.http_retry.builtin_handlers import RateLimitErrorRetryHandler

IMAGE_EXTS = {"png", "jpg", "jpeg", "gif", "webp", "heic", "heif", "bmp", "tiff", "svg"}
CSV_FIELDS = [
    "message_ts", "datetime", "date", "user_id", "user_name", "text", "text_resolved",
    "is_thread_reply", "thread_ts", "permalink",
    "file_id", "file_name", "mimetype", "size_bytes", "local_path", "status",
]


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def parse_date(s: str | None, tz: ZoneInfo) -> float | None:
    """'YYYY-MM-DD' (local tz) -> unix ts string Slack accepts."""
    if not s:
        return None
    dt = datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=tz)
    return dt.timestamp()


def safe_name(name: str, limit: int = 120) -> str:
    name = re.sub(r"[^\w.\-가-힣]+", "_", name).strip("._")
    return (name or "file")[:limit]


def is_image(f: dict) -> bool:
    mt = (f.get("mimetype") or "").lower()
    ft = (f.get("filetype") or "").lower()
    return mt.startswith("image/") or ft in IMAGE_EXTS


class Collector:
    def __init__(self, token: str, out_dir: Path, tz: ZoneInfo, resolve_names: bool):
        self.token = token
        self.client = WebClient(token=token)
        self.client.retry_handlers.append(RateLimitErrorRetryHandler(max_retry_count=5))
        self.http = requests.Session()
        self.http.headers["Authorization"] = f"Bearer {token}"
        self.out_dir = out_dir
        self.img_dir = out_dir / "images"
        self.img_dir.mkdir(parents=True, exist_ok=True)
        self.tz = tz
        self.resolve_names = resolve_names
        self._user_cache: dict[str, str] = {}
        self._channel_cache: dict[str, str] = {}

    # ---------------- channel / user lookup ---------------- #
    def resolve_channel(self, channel: str) -> str:
        """Accept a channel ID (C.../G...) or a name (#general / general)."""
        channel = channel.lstrip("#")
        if re.fullmatch(r"[CGD][A-Z0-9]{6,}", channel):
            return channel
        cursor = None
        while True:
            resp = self.client.conversations_list(
                types="public_channel,private_channel", limit=1000,
                exclude_archived=False, cursor=cursor,
            )
            for ch in resp["channels"]:
                if ch["name"] == channel:
                    return ch["id"]
            cursor = resp.get("response_metadata", {}).get("next_cursor")
            if not cursor:
                break
        sys.exit(f"[error] channel '{channel}' not found (is the app/bot a member?)")

    def user_name(self, uid: str | None) -> str:
        if not uid:
            return ""
        if uid in self._user_cache:
            return self._user_cache[uid]
        name = uid
        if self.resolve_names:
            try:
                u = self.client.users_info(user=uid)["user"]
                p = u.get("profile", {})
                name = p.get("display_name") or p.get("real_name") or u.get("name") or uid
            except SlackApiError:
                pass
        self._user_cache[uid] = name
        return name

    def channel_name(self, cid: str) -> str:
        if cid in self._channel_cache:
            return self._channel_cache[cid]
        name = cid
        try:
            name = self.client.conversations_info(channel=cid)["channel"].get("name", cid)
        except SlackApiError:
            pass
        self._channel_cache[cid] = name
        return name

    def resolve_text(self, text: str) -> str:
        """Turn Slack markup (<@U..>, <#C..|name>, <url|label>) into readable text."""
        if not text:
            return ""
        text = re.sub(r"<@([UW][A-Z0-9]+)(?:\|[^>]*)?>", lambda m: "@" + self.user_name(m.group(1)), text)
        text = re.sub(r"<#([CG][A-Z0-9]+)\|([^>]*)>", lambda m: "#" + (m.group(2) or m.group(1)), text)
        text = re.sub(r"<#([CG][A-Z0-9]+)>", lambda m: "#" + self.channel_name(m.group(1)), text)
        text = re.sub(r"<!(here|channel|everyone)[^>]*>", r"@\1", text)
        text = re.sub(r"<(https?://[^|>]+)\|([^>]+)>", r"\2 (\1)", text)
        text = re.sub(r"<(https?://[^>]+)>", r"\1", text)
        return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")

    # ---------------- message iteration ---------------- #
    def iter_messages(self, channel_id: str, oldest: float | None, latest: float | None,
                      threads: bool):
        cursor = None
        while True:
            kwargs = dict(channel=channel_id, limit=200, cursor=cursor)
            if oldest is not None:
                kwargs["oldest"] = str(oldest)
            if latest is not None:
                kwargs["latest"] = str(latest)
            resp = self.client.conversations_history(**kwargs)
            for msg in resp["messages"]:
                yield msg, False
                if threads and msg.get("reply_count") and msg.get("thread_ts") == msg.get("ts"):
                    yield from self.iter_replies(channel_id, msg["ts"])
            cursor = resp.get("response_metadata", {}).get("next_cursor")
            if not resp.get("has_more") or not cursor:
                break

    def iter_replies(self, channel_id: str, thread_ts: str):
        cursor = None
        while True:
            resp = self.client.conversations_replies(
                channel=channel_id, ts=thread_ts, limit=200, cursor=cursor)
            for msg in resp["messages"]:
                if msg.get("ts") != thread_ts:  # skip parent (already yielded)
                    yield msg, True
            cursor = resp.get("response_metadata", {}).get("next_cursor")
            if not resp.get("has_more") or not cursor:
                break

    # ---------------- download ---------------- #
    def full_file(self, f: dict) -> dict:
        """Slack Connect / hidden files come back as stubs — fetch full info."""
        if f.get("url_private_download") or f.get("url_private"):
            return f
        if f.get("file_access") == "check_file_info" or ("mimetype" not in f and "id" in f):
            try:
                return self.client.files_info(file=f["id"])["file"]
            except SlackApiError:
                pass
        return f

    def download(self, f: dict, dest: Path) -> str:
        if dest.exists() and dest.stat().st_size > 0:
            return "skipped_exists"
        url = f.get("url_private_download") or f.get("url_private")
        if not url:
            return "no_url"
        for attempt in range(4):
            r = self.http.get(url, stream=True, timeout=60, allow_redirects=True)
            if r.status_code == 429:
                time.sleep(int(r.headers.get("Retry-After", "5")))
                continue
            ctype = r.headers.get("Content-Type", "")
            if r.status_code != 200 or ctype.startswith("text/html"):
                # text/html => Slack login page: token lacks files:read
                return f"http_{r.status_code}_{'html' if 'html' in ctype else ''}".rstrip("_")
            tmp = dest.with_suffix(dest.suffix + ".part")
            with open(tmp, "wb") as fh:
                for chunk in r.iter_content(1 << 16):
                    fh.write(chunk)
            tmp.rename(dest)
            return "downloaded"
        return "rate_limited"

    # ---------------- main loop ---------------- #
    def run(self, channel: str, oldest: float | None, latest: float | None, threads: bool,
            dry_run: bool):
        channel_id = self.resolve_channel(channel)
        print(f"[info] channel={channel_id} out={self.out_dir}")

        csv_path = self.out_dir / "metadata.csv"
        jsonl_path = self.out_dir / "metadata.jsonl"
        n_msgs = n_imgs = n_dl = 0

        with open(csv_path, "w", newline="", encoding="utf-8-sig") as cf, \
             open(jsonl_path, "w", encoding="utf-8") as jf:
            writer = csv.DictWriter(cf, fieldnames=CSV_FIELDS)
            writer.writeheader()

            for msg, is_reply in self.iter_messages(channel_id, oldest, latest, threads):
                n_msgs += 1
                files = [self.full_file(f) for f in msg.get("files", [])]
                images = [f for f in files if is_image(f)]
                if not images:
                    continue

                ts = msg["ts"]
                dt = datetime.fromtimestamp(float(ts), tz=timezone.utc).astimezone(self.tz)
                uid = msg.get("user") or msg.get("bot_id") or ""
                text = msg.get("text", "")
                try:
                    permalink = self.client.chat_getPermalink(channel=channel_id, message_ts=ts)["permalink"]
                except SlackApiError:
                    permalink = ""

                for idx, f in enumerate(images):
                    n_imgs += 1
                    ext = (f.get("filetype") or "").lower() or "bin"
                    base = safe_name(Path(f.get("name") or f.get("title") or f["id"]).stem)
                    fname = f"{dt:%Y%m%d_%H%M%S}_{f['id']}_{base}.{ext}"
                    dest = self.img_dir / fname
                    status = "dry_run" if dry_run else self.download(f, dest)
                    if status == "downloaded":
                        n_dl += 1

                    row = {
                        "message_ts": ts,
                        "datetime": dt.isoformat(),
                        "date": dt.strftime("%Y-%m-%d"),
                        "user_id": uid,
                        "user_name": self.user_name(msg.get("user")) if msg.get("user") else (msg.get("username") or uid),
                        "text": text,
                        "text_resolved": self.resolve_text(text),
                        "is_thread_reply": is_reply,
                        "thread_ts": msg.get("thread_ts", ""),
                        "permalink": permalink,
                        "file_id": f["id"],
                        "file_name": f.get("name", ""),
                        "mimetype": f.get("mimetype", ""),
                        "size_bytes": f.get("size", ""),
                        "local_path": str(dest.relative_to(self.out_dir)),
                        "status": status,
                    }
                    writer.writerow(row)
                    jf.write(json.dumps(row, ensure_ascii=False) + "\n")
                    print(f"  [{status}] {row['datetime']} {fname}")

        print(f"[done] messages scanned={n_msgs} images={n_imgs} newly downloaded={n_dl}")
        print(f"       metadata -> {csv_path}, {jsonl_path}")


def main():
    # .env next to this script; variables already exported in the shell take precedence.
    load_dotenv(Path(__file__).resolve().with_name(".env"))

    ap = argparse.ArgumentParser(description="Download all images from a Slack channel with message text & date.")
    ap.add_argument("--channel", required=True, help="Channel ID (C0123...) or name (general)")
    ap.add_argument("--out", default="slack_export", help="Output directory (default: slack_export)")
    ap.add_argument("--since", help="Start date YYYY-MM-DD (inclusive, local tz)")
    ap.add_argument("--until", help="End date YYYY-MM-DD (exclusive, local tz)")
    ap.add_argument("--threads", action="store_true", help="Also scan thread replies")
    ap.add_argument("--tz", default="Asia/Seoul", help="Timezone for dates (default: Asia/Seoul)")
    ap.add_argument("--no-names", action="store_true", help="Skip users.info lookups (faster)")
    ap.add_argument("--dry-run", action="store_true", help="List images & write metadata without downloading")
    ap.add_argument("--token", default=os.environ.get("SLACK_TOKEN") or os.environ.get("SLACK_BOT_TOKEN"),
                    help="Slack token (default: $SLACK_TOKEN)")
    args = ap.parse_args()

    if not args.token:
        sys.exit("[error] set SLACK_TOKEN (xoxb-... or xoxp-...) in .env or the environment, or pass --token")

    tz = ZoneInfo(args.tz)
    out_dir = Path(args.out) / safe_name(args.channel.lstrip("#"))
    c = Collector(args.token, out_dir, tz, resolve_names=not args.no_names)
    try:
        c.run(args.channel, parse_date(args.since, tz), parse_date(args.until, tz),
              args.threads, args.dry_run)
    except SlackApiError as e:
        err = e.response.get("error")
        hint = {
            "not_in_channel": "Bot is not in the channel — run `/invite @YourApp` in the channel.",
            "missing_scope": f"Token is missing scope: {e.response.get('needed')}",
            "channel_not_found": "Wrong channel ID, or private channel the token can't see.",
            "invalid_auth": "Token is invalid or revoked.",
        }.get(err, "")
        sys.exit(f"[slack error] {err}. {hint}")


if __name__ == "__main__":
    main()
