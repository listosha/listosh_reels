# -*- coding: utf-8 -*-
"""Cloud reel publisher — runs inside GitHub Actions (PC-off), mirrors the carousel workflow.

One run = ONE due reel → Instagram Reel (video_url + designed cover_url) + YouTube Short.
Picks the earliest pending entry whose slot has passed. YouTube, если слот ещё впереди
на 20 минут - 8 часов, заливается заранее закрытым с publishAt. Instagram выходит только
в сам слот. Workflow commits schedule.json back.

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


PREP_WINDOW = timedelta(hours=8)
PREP_LEAD = timedelta(minutes=20)
# GitHub raw/git не отдаёт файлы больше 100 МиБ; Instagram Reels video_url — до 300 МБ.
GIT_RAW_MAX_BYTES = 100 * 1024 * 1024
IG_REELS_MAX_BYTES = 300 * 1024 * 1024


def slot_dt(entry):
    return datetime.strptime(f"{entry['date']} {entry['time']}", "%Y-%m-%d %H:%M").replace(tzinfo=MSK)


def entry_platforms(entry):
    """Площадки записи. Без поля platforms остаётся общий список, по умолчанию ig и yt."""
    raw = entry.get("platforms")
    if not raw:
        return PLATFORMS
    if isinstance(raw, str):
        raw = [p.strip() for p in raw.split(",") if p.strip()]
    allowed = [p for p in raw if p in ("ig", "yt")]
    return allowed or PLATFORMS


def pick_entry(schedule):
    """Сначала самый ранний уже созревший pending. Если таких нет, ближайший
    будущий в окне 8 часов, которому ещё не поставлена отложка YouTube.
    Раньше слота в Instagram ничего не уходит."""
    now = datetime.now(MSK)
    due_i, due_dt = None, None
    prep_i, prep_dt = None, None
    for i, e in enumerate(schedule):
        if e.get("status") != "pending":
            continue
        dt = slot_dt(e)
        if dt <= now:
            if due_dt is None or dt < due_dt:
                due_i, due_dt = i, dt
        elif not e.get("yt_video_id") and PREP_LEAD < (dt - now) <= PREP_WINDOW:
            if prep_dt is None or dt < prep_dt:
                prep_i, prep_dt = i, dt
    if due_i is not None:
        return "due", due_i
    if prep_i is not None:
        return "prep", prep_i
    return None, None


def thumb_rel(slug):
    """png у старых роликов, jpg у обложек-иллюстраций (лимит превью YouTube 2 МБ)."""
    for ext in ("png", "jpg", "jpeg"):
        rel = f"thumbs/{slug}.{ext}"
        if os.path.exists(rel):
            return rel
    return None


def ensure_video(slug, entry):
    """Локальный файл для YouTube и для заливки в Instagram.
    Если в git файла нет (ролик больше лимита GitHub 100 МБ), качаем video_url."""
    path = f"videos/{slug}.mp4"
    if os.path.exists(path) and os.path.getsize(path) > 0:
        return path
    url = (entry or {}).get("video_url")
    if not url:
        raise RuntimeError("нет файла " + path)
    os.makedirs("videos", exist_ok=True)
    print("качаю видео:", url)
    with requests.get(url, stream=True, timeout=300) as r:
        r.raise_for_status()
        with open(path, "wb") as f:
            for chunk in r.iter_content(1024 * 1024):
                if chunk:
                    f.write(chunk)
    return path


def local_video_size(slug):
    path = f"videos/{slug}.mp4"
    if os.path.exists(path) and os.path.getsize(path) > 0:
        return path, os.path.getsize(path)
    return path, 0


def ig_video_url_for(slug, entry=None):
    """Публичный URL, с которого Meta сама скачает ролик.
    video_url из schedule (GitHub Releases) нужен файлам больше лимита git 100 МБ."""
    entry_url = (entry or {}).get("video_url")
    if entry_url:
        return entry_url
    if REPO_RAW:
        return f"{REPO_RAW}/videos/{slug}.mp4"
    return None


def resolve_public_video_url(url):
    """GitHub Releases отвечает 302 на HTML-hop. Meta нужен прямой файл, поэтому
    раскрываем редирект до подписанного release-assets URL с кодом 200."""
    if not url:
        return url
    try:
        headed = requests.head(url, allow_redirects=True, timeout=30)
        if headed.ok and getattr(headed, "url", None):
            return headed.url
    except Exception as ex:
        print("IG video_url HEAD:", ex)
    try:
        with requests.get(url, allow_redirects=True, stream=True, timeout=30) as got:
            if got.ok and got.url:
                return got.url
    except Exception as ex:
        print("IG video_url GET:", ex)
    return url


def ig_should_use_video_url(slug, entry=None):
    """Instagram Reels принимает video_url до 300 МБ. rupload оставляем запасным путём:
    он часто отвечает ложным ProcessingFailedError, пока контейнер ещё обрабатывается."""
    if not ig_video_url_for(slug, entry):
        return False
    _, size = local_video_size(slug)
    if size > IG_REELS_MAX_BYTES:
        return False
    if (entry or {}).get("video_url"):
        return True
    return size <= GIT_RAW_MAX_BYTES


def wait_ig_container(cid, token):
    """Reels processing can take a while, especially on 4K."""
    last = {}
    for _ in range(120):
        time.sleep(5)
        last = requests.get(f"{GRAPH}/{cid}", params={
            "fields": "status_code,status", "access_token": token}, timeout=30).json()
        code = last.get("status_code")
        if code in ("FINISHED", "PUBLISHED"):
            return last
        if code in ("ERROR", "EXPIRED"):
            raise RuntimeError("IG processing ERROR: " + json.dumps(last, ensure_ascii=False))
    raise RuntimeError("IG container not ready in time: " + json.dumps(last, ensure_ascii=False))


def publish_finished_ig_container(cid, token):
    pub = requests.post(f"{GRAPH}/{IG_USER_ID}/media_publish", params={
        "creation_id": cid, "access_token": token}, timeout=60).json()
    if "id" not in pub:
        raise RuntimeError("IG publish: " + json.dumps(pub, ensure_ascii=False))
    fallback = "https://www.instagram.com/reel/" + pub["id"]
    try:
        perma = requests.get(f"{GRAPH}/{pub['id']}", params={
            "fields": "permalink", "access_token": token}, timeout=30).json()
        return perma.get("permalink") or fallback
    except Exception as ex:
        print("IG permalink недоступен, оставляю media id:", ex)
        return fallback


def create_ig_container_from_url(slug, caption, entry, token, cover_url):
    video_url = resolve_public_video_url(ig_video_url_for(slug, entry))
    r = requests.post(f"{GRAPH}/{IG_USER_ID}/media", params={
        "media_type": "REELS", "video_url": video_url, "cover_url": cover_url,
        "caption": caption, "share_to_feed": "true", "access_token": token}, timeout=120).json()
    if "id" not in r:
        raise RuntimeError("IG container: " + json.dumps(r, ensure_ascii=False))
    return r["id"]


def rupload_processing_failed(response):
    return "ProcessingFailedError" in (response.text or "")


def upload_ig_resumable_bytes(cid, uri, local, size, token):
    upload_uri = uri or f"https://rupload.facebook.com/ig-api-upload/v21.0/{cid}"
    with open(local, "rb") as f:
        up = requests.post(upload_uri, headers={
            "Authorization": f"OAuth {token}",
            "offset": "0", "file_size": str(size),
        }, data=f, timeout=600)
    accepted = up.ok and '"success":false' not in up.text.replace(" ", "")
    if accepted and not rupload_processing_failed(up):
        return
    # rupload нередко отдаёт 400 ProcessingFailedError, хотя файл уже принят
    # и контейнер доходит до FINISHED в фоне. Сначала опрашиваем статус.
    if rupload_processing_failed(up):
        print("IG rupload ProcessingFailedError, проверяю контейнер", cid)
        wait_ig_container(cid, token)
        return
    raise RuntimeError("IG upload: " + up.text[:400])


def publish_ig_resumable(slug, caption, token, cover_url):
    local, size = local_video_size(slug)
    if not size:
        raise RuntimeError("нет файла " + local)
    r = requests.post(f"{GRAPH}/{IG_USER_ID}/media", params={
        "media_type": "REELS", "upload_type": "resumable",
        "cover_url": cover_url, "caption": caption, "share_to_feed": "true",
        "access_token": token}, timeout=120).json()
    if "id" not in r:
        raise RuntimeError("IG container: " + json.dumps(r, ensure_ascii=False))
    cid = r["id"]
    upload_ig_resumable_bytes(cid, r.get("uri"), local, size, token)
    wait_ig_container(cid, token)
    return publish_finished_ig_container(cid, token)


def publish_ig(slug, caption, entry=None):
    token = os.environ["INSTAGRAM_ACCESS_TOKEN"]
    rel = thumb_rel(slug) or f"thumbs/{slug}.png"
    cover_url = f"{REPO_RAW}/{rel}"
    # Обычные ролики и файлы с GitHub Releases Meta качает по публичному URL.
    # Байтовая заливка — запасной путь, если URL недоступен или файл больше 300 МБ.
    # После media_publish второй контейнер не создаём: иначе возможен дубль Reel.
    if ig_should_use_video_url(slug, entry):
        cid = None
        try:
            cid = create_ig_container_from_url(slug, caption, entry, token, cover_url)
            wait_ig_container(cid, token)
        except Exception as ex:
            _, size = local_video_size(slug)
            if not size:
                raise
            print("IG video_url не прошёл, запасной resumable:", ex)
            return publish_ig_resumable(slug, caption, token, cover_url)
        return publish_finished_ig_container(cid, token)
    return publish_ig_resumable(slug, caption, token, cover_url)


def wait_yt_processed(yt, vid, timeout=900):
    """Обложку и публичный статус ставим после обработки, не по сырому файлу."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        listed = yt.videos().list(part="processingDetails", id=vid).execute()
        items = listed.get("items") or []
        status = ""
        if items:
            status = (items[0].get("processingDetails") or {}).get("processingStatus") or ""
        if status == "succeeded":
            return
        if status in ("failed", "terminated"):
            raise RuntimeError("YT processing " + status)
        time.sleep(15)
    raise RuntimeError("YT processing timeout")


def publish_yt(slug, title, caption, tags, first_comment=None, yt_caption=None,
               no_hashtags=False, publish_at=None):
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
    status = {"privacyStatus": "private", "selfDeclaredMadeForKids": False}
    # publishAt и ручная отложка Студии - одно поле. Пока ролик private,
    # публичным его делает сам YouTube в этот час, уже после обработки.
    if publish_at is not None:
        status["publishAt"] = publish_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    body = {
        "snippet": {"title": title[:95], "description": description,
                    "tags": tags, "categoryId": "22"},
        "status": status,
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
    wait_yt_processed(yt, vid)
    thumb = thumb_rel(slug)
    if thumb:
        yt.thumbnails().set(videoId=vid, media_body=MediaFileUpload(thumb)).execute()
    if publish_at is None:
        yt.videos().update(part="status", body={
            "id": vid,
            "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False},
        }).execute()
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
    mode, i = pick_entry(schedule)
    if i is None:
        print("Нет созревших pending-роликов. Выходим.")
        return 0
    e = schedule[i]
    when = slot_dt(e)
    # Опыт «хештеги в заголовке»: ветки чередуются по числу уже размеченных роликов,
    # а не по дате: так чередование не сбивается, если очередь пополняют вразнобой.
    # Ветка B публикуется без хештегов в заголовке YouTube; метка живёт в schedule.json,
    # чтобы замер мог связать ролик с веткой, не полагаясь на текст заголовка.
    if not e.get("branch"):
        done = sum(1 for x in schedule if x.get("branch"))
        e["branch"] = "A" if done % 2 == 0 else "B"
    plats = entry_platforms(e)
    print(f"Публикую {e['slug']} (слот {e['date']} {e['time']}, ветка {e['branch']}, режим {mode}) на: {','.join(plats)}")
    ensure_video(e["slug"], e)

    results, failed = {}, []
    fresh = {}
    if mode == "prep":
        if "yt" not in plats:
            print("YouTube выключен, заранее ставить нечего.")
            return 0
        try:
            url, yt_cerr = publish_yt(
                e["slug"], e["title"], e["caption"], e.get("tags", []), e.get("yt_comment"),
                e.get("yt_caption"), no_hashtags=(e.get("branch") == "B"), publish_at=when)
            e["yt_video_id"] = url.rsplit("/", 1)[-1]
            e["yt_url"] = url
            if yt_cerr:
                e["yt_comment_error"] = yt_cerr
            with open(SCHEDULE_FILE, "w", encoding="utf-8") as f:
                json.dump(schedule, f, ensure_ascii=False, indent=2)
            print("  ✓ YT отложка:", url)
        except Exception as ex:
            print("  ✗ YT prep:", ex)
            return 1
        return 0
    if "ig" in plats:
        try:
            fresh["instagram"] = publish_ig(e["slug"], e["caption"], e)
            print("  ✓ IG:", fresh["instagram"])
        except Exception as ex:
            failed.append(f"ig: {ex}"); print("  ✗ IG:", ex)
    if "yt" in plats:
        if e.get("yt_url"):
            print("  ✓ YT уже в отложке:", e["yt_url"])
            # Ролик только для YouTube: отложка уже стоит, Instagram ждать нечего.
            # Без этой отметки запись остаётся pending и держит всю очередь.
            if "ig" not in plats:
                fresh["youtube"] = e["yt_url"]
        else:
            try:
                fresh["youtube"], yt_cerr = publish_yt(
                    e["slug"], e["title"], e["caption"], e.get("tags", []), e.get("yt_comment"),
                    e.get("yt_caption"), no_hashtags=(e.get("branch") == "B"))
                print("  ✓ YT:", fresh["youtube"])
                if yt_cerr:
                    failed.append(f"yt_comment: {yt_cerr}"); print("  ✗ YT comment:", yt_cerr)
            except Exception as ex:
                failed.append(f"yt: {ex}"); print("  ✗ YT:", ex)

    # Уже поставленная отложка YouTube сама по себе не закрывает слот:
    # иначе сбой Instagram больше не повторится.
    if fresh:
        results = dict(fresh)
        if e.get("yt_url"):
            results["youtube"] = e["yt_url"]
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
