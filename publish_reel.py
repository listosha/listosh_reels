# -*- coding: utf-8 -*-
"""Cloud reel publisher — runs inside GitHub Actions (PC-off), mirrors the carousel workflow.

One run = ONE due reel → Instagram Reel (video_url + designed cover_url) + YouTube Short.
Picks the earliest pending entry in schedule.json whose slot time has already passed (never early,
only late), marks it published, and the workflow commits schedule.json back.

VK is NOT here on purpose: its video token is IP-bound + 24h and GH runners change IP → handled
separately (local PC / VPS).

Repo layout (public): videos/<slug>.mp4, thumbs/<slug>.png, schedule.json, this script.
Env:
  INSTAGRAM_ACCESS_TOKEN   IG token (GitHub secret; same as carousels)
  IG_USER_ID               default 17841403939108726
  REPO_RAW                 e.g. https://raw.githubusercontent.com/<user>/<repo>/main
  PLATFORMS                "ig,yt" (default)
  YT_TOKEN_JSON_PATH       token.json with refresh_token (written by the workflow from a secret)
  YT_CLIENT_SECRET_PATH    client_secret.json (written from a secret)
"""
import json
import os
import re
import sys
import time
from datetime import datetime, timezone, timedelta

import requests

GRAPH = "https://graph.facebook.com/v21.0"
IG_USER_ID = os.environ.get("IG_USER_ID", "17841403939108726")
REPO_RAW = os.environ.get("REPO_RAW", "").rstrip("/")
PLATFORMS = [p.strip() for p in os.environ.get("PLATFORMS", "ig,yt").split(",") if p.strip()]
# Какое расписание обрабатываем. По умолчанию обычные рилсы; лид-магниты задают
# SCHEDULE_FILE=leadmagnets-schedule.json (отдельная очередь, свой workflow+крон).
SCHEDULE_FILE = os.environ.get("SCHEDULE_FILE", "schedule.json")
MSK = timezone(timedelta(hours=3))


def due_entry(schedule):
    """Earliest pending whose slot already passed (drains strictly in order, never early)."""
    now = datetime.now(MSK)
    best_i, best_dt = None, None
    for i, e in enumerate(schedule):
        if e.get("status") != "pending":
            continue
        dt = datetime.strptime(f"{e['date']} {e['time']}", "%Y-%m-%d %H:%M").replace(tzinfo=MSK)
        if dt > now:
            continue
        if best_dt is None or dt < best_dt:
            best_i, best_dt = i, dt
    return best_i


def thumb_rel(slug):
    """png у старых роликов, jpg у обложек-иллюстраций (лимит превью YouTube 2 МБ)."""
    for ext in ("png", "jpg", "jpeg"):
        rel = f"thumbs/{slug}.{ext}"
        if os.path.exists(rel):
            return rel
    return None


def publish_ig(slug, caption):
    token = os.environ["INSTAGRAM_ACCESS_TOKEN"]
    video_url = f"{REPO_RAW}/videos/{slug}.mp4"
    rel = thumb_rel(slug) or f"thumbs/{slug}.png"
    cover_url = f"{REPO_RAW}/{rel}"
    r = requests.post(f"{GRAPH}/{IG_USER_ID}/media", params={
        "media_type": "REELS", "video_url": video_url, "cover_url": cover_url,
        "caption": caption, "share_to_feed": "true", "access_token": token}, timeout=120).json()
    if "id" not in r:
        raise RuntimeError("IG container: " + json.dumps(r, ensure_ascii=False))
    cid = r["id"]
    # Reels processing can take a while when IG fetches the video by URL
    for _ in range(60):
        time.sleep(5)
        s = requests.get(f"{GRAPH}/{cid}", params={
            "fields": "status_code", "access_token": token}, timeout=30).json()
        if s.get("status_code") == "FINISHED":
            break
        if s.get("status_code") == "ERROR":
            raise RuntimeError("IG processing ERROR: " + json.dumps(s, ensure_ascii=False))
    else:
        raise RuntimeError("IG container not ready in time")
    pub = requests.post(f"{GRAPH}/{IG_USER_ID}/media_publish", params={
        "creation_id": cid, "access_token": token}, timeout=60).json()
    if "id" not in pub:
        raise RuntimeError("IG publish: " + json.dumps(pub, ensure_ascii=False))
    perma = requests.get(f"{GRAPH}/{pub['id']}", params={
        "fields": "permalink", "access_token": token}, timeout=30).json()
    return perma.get("permalink") or ("https://www.instagram.com/reel/" + pub["id"])


def publish_yt(slug, title, caption, tags, first_comment=None, yt_caption=None,
               no_hashtags=False):
    # Опыт «хештеги в заголовке»: в ветке B хештеги из заголовка YouTube убираем.
    # Меняется ровно одна вещь - заголовок; описание, теги и файл остаются прежними.
    if no_hashtags:
        title = re.sub(r"\s*#[^\s#]+", "", title).strip()

    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload

    creds = Credentials.from_authorized_user_file(
        os.environ["YT_TOKEN_JSON_PATH"],
        ["https://www.googleapis.com/auth/youtube.upload",
         "https://www.googleapis.com/auth/youtube.force-ssl"])
    if not creds.valid:
        creds.refresh(Request())               # headless refresh via refresh_token
    yt = build("youtube", "v3", credentials=creds)

    # YT gets its own description if provided (no IG keyword→DM CTA; link lives in the pinned
    # first comment). Falls back to the shared IG caption when yt_caption is absent.
    description = (yt_caption or caption) + "\n\n#Shorts"
    body = {
        "snippet": {"title": title[:95], "description": description,
                    "tags": tags, "categoryId": "22"},
        "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False},
    }
    # YT-specific cut if present (e.g. different burned CTA): videos/<slug>-yt.mp4, else the IG file
    yt_file = f"videos/{slug}-yt.mp4"
    vfile = yt_file if os.path.exists(yt_file) else f"videos/{slug}.mp4"
    media = MediaFileUpload(vfile, chunksize=8 * 1024 * 1024, resumable=True,
                            mimetype="video/*")
    req = yt.videos().insert(part="snippet,status", body=body, media_body=media)
    resp = None
    while resp is None:
        _, resp = req.next_chunk()
    vid = resp["id"]
    thumb = thumb_rel(slug)
    if thumb:
        yt.thumbnails().set(videoId=vid, media_body=MediaFileUpload(thumb)).execute()
    comment_err = None
    if first_comment:                       # первый коммент со ссылкой (ключевые ролики; пин — вручную)
        try:
            yt.commentThreads().insert(part="snippet", body={
                "snippet": {"videoId": vid,
                            "topLevelComment": {"snippet": {"textOriginal": first_comment}}}}).execute()
        except Exception as ex:             # коммент не валит уже залитое видео (иначе ретрай зальёт дубль)
            comment_err = str(ex)
    return "https://youtu.be/" + vid, comment_err


def main():
    with open(SCHEDULE_FILE, encoding="utf-8") as f:
        schedule = json.load(f)
    i = due_entry(schedule)
    if i is None:
        print("Нет созревших pending-роликов. Выходим.")
        return 0
    e = schedule[i]
    # Опыт «хештеги в заголовке»: ветки чередуются по числу уже размеченных роликов,
    # а не по дате: так чередование не сбивается, если очередь пополняют вразнобой.
    # Ветка B публикуется без хештегов в заголовке YouTube; метка живёт в schedule.json,
    # чтобы замер мог связать ролик с веткой, не полагаясь на текст заголовка.
    if not e.get("branch"):
        done = sum(1 for x in schedule if x.get("branch"))
        e["branch"] = "A" if done % 2 == 0 else "B"
    print(f"Публикую {e['slug']} (слот {e['date']} {e['time']}, ветка {e['branch']}) на: {','.join(PLATFORMS)}")

    results, failed = {}, []
    if "ig" in PLATFORMS:
        try:
            results["instagram"] = publish_ig(e["slug"], e["caption"])
            print("  ✓ IG:", results["instagram"])
        except Exception as ex:
            failed.append(f"ig: {ex}"); print("  ✗ IG:", ex)
    if "yt" in PLATFORMS:
        try:
            results["youtube"], yt_cerr = publish_yt(
                e["slug"], e["title"], e["caption"], e.get("tags", []), e.get("yt_comment"),
                e.get("yt_caption"), no_hashtags=(e.get("branch") == "B"))
            print("  ✓ YT:", results["youtube"])
            if yt_cerr:
                failed.append(f"yt_comment: {yt_cerr}"); print("  ✗ YT comment:", yt_cerr)
        except Exception as ex:
            failed.append(f"yt: {ex}"); print("  ✗ YT:", ex)

    # mark published only if at least one platform succeeded; record per-platform result
    if results:
        e["status"] = "published"
        e["results"] = results
        e["published_at"] = datetime.now(MSK).isoformat()
        if failed:
            e["partial_errors"] = failed
        with open(SCHEDULE_FILE, "w", encoding="utf-8") as f:
            json.dump(schedule, f, ensure_ascii=False, indent=2)
        print("schedule.json обновлён.")
    if failed and not results:
        sys.exit(1)   # nothing posted → fail the run so it retries next trigger
    return 0


if __name__ == "__main__":
    sys.exit(main())
