"""Publish one episode to the owner's own YouTube channel and Instagram account.

Reads publish/request.json, writes publish/results/<name>.json. Standard library only.
mode "check"  : verify credentials and that they belong to the expected accounts; posts nothing.
mode "publish": post to each requested platform that has no recorded outcome yet.
"""
import json, os, re, sys, time, urllib.error, urllib.parse, urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RAW = "https://raw.githubusercontent.com/ycjaca/exhibit-red-media/main/"
IG = "https://graph.facebook.com/v26.0/"  # Instagram API with Unified Login
YT = "https://www.googleapis.com/youtube/v3/"
YT_UP = "https://www.googleapis.com/upload/youtube/v3/"
IG_USERNAME = "exhibitredhistory"
KNOWN_VIDEO = "V64pkU-X7fw"  # an existing video, used to confirm we hold the right channel
SECRETS = ["YT_CLIENT_ID", "YT_CLIENT_SECRET", "YT_REFRESH_TOKEN", "IG_ACCESS_TOKEN"]


class Fail(Exception):
    pass


def clean(text):
    for name in SECRETS:
        if os.environ.get(name):
            text = text.replace(os.environ[name], "***")
    return re.sub(r"(ya29\.|IGAA|EAA)[\w.\-]+", "***", text)[:500]


def need(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise Fail(f"missing GitHub secret {name}")
    return value


def call(url, token=None, form=None, data=None, headers=None, method=None, timeout=120):
    headers = dict(headers or {})
    if token:
        headers["Authorization"] = "Bearer " + token
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
            return (json.loads(body) if body else {}), r.headers
    except urllib.error.HTTPError as e:
        raise Fail(f"HTTP {e.code}: {e.read().decode(errors='replace')}")


def yt_token():
    out, _ = call("https://oauth2.googleapis.com/token", form={
        "client_id": need("YT_CLIENT_ID"), "client_secret": need("YT_CLIENT_SECRET"),
        "refresh_token": need("YT_REFRESH_TOKEN"), "grant_type": "refresh_token"})
    return out["access_token"]


def yt_check():
    t = yt_token()
    mine = call(YT + "channels?part=snippet&mine=true", t)[0].get("items", [])
    video = call(YT + "videos?part=snippet&id=" + KNOWN_VIDEO, t)[0].get("items", [])
    if not mine or not video or mine[0]["id"] != video[0]["snippet"]["channelId"]:
        name = mine[0]["snippet"]["title"] if mine else "none"
        raise Fail(f"YouTube authorisation is for the wrong channel: {name}")
    return t, mine[0]["snippet"]["title"]


def ig_check():
    t = need("IG_ACCESS_TOKEN")
    # With Unified Login the token belongs to a system user, so list the accounts shared with it.
    accounts = call(IG + "me/assigned_instagram_accounts?fields=id,username", t)[0].get("data", [])
    for a in accounts:
        if a.get("username") == IG_USERNAME:
            return t, a["id"], a["username"]
    raise Fail(f"Instagram token does not cover {IG_USERNAME}; it covers: {[a.get('username') for a in accounts]}")


def wait_processed(t, vid):
    """Shorts only accept a custom thumbnail once processing has succeeded."""
    state = None
    for _ in range(30):
        items = call(YT + "videos?part=processingDetails&id=" + vid, t)[0].get("items", [])
        state = items[0].get("processingDetails", {}).get("processingStatus") if items else None
        if state == "succeeded":
            return
        if state in ("failed", "terminated"):
            break
        time.sleep(20)
    raise Fail(f"video is uploaded but the thumbnail was not set; processing status: {state}")


def post_youtube(ep, req):
    t, _ = yt_check()
    video = (ROOT / f"{ep}.mp4").read_bytes()
    meta = {"snippet": {"title": req["title"], "description": req["description"],
                        "tags": req["tags"], "categoryId": "27"},
            "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False,
                       "containsSyntheticMedia": False}}
    _, h = call(YT_UP + "videos?uploadType=resumable&part=snippet,status", t,
                data=json.dumps(meta).encode(),
                headers={"Content-Type": "application/json; charset=UTF-8",
                         "X-Upload-Content-Type": "video/mp4",
                         "X-Upload-Content-Length": str(len(video))})
    try:
        out, _ = call(h["Location"], t, data=video, method="PUT", timeout=900,
                      headers={"Content-Type": "video/mp4"})
        vid = out["id"]
    except Exception as e:  # may have reached YouTube: never retry blindly
        return {"status": "unknown", "error": clean(f"upload outcome unclear: {e}")}
    res = {"status": "published", "url": "https://www.youtube.com/shorts/" + vid,
           "privacy": out.get("status", {}).get("privacyStatus")}
    try:
        wait_processed(t, vid)
        call(YT_UP + "thumbnails/set?uploadType=media&videoId=" + vid, t,
             data=(ROOT / f"{ep}.jpg").read_bytes(), headers={"Content-Type": "image/jpeg"})
    except Exception as e:
        res["thumbnail_error"] = clean(str(e))
    return res


def post_instagram(ep, req):
    t, uid, _ = ig_check()
    box = call(IG + f"{uid}/media", t, form={
        "media_type": "REELS", "video_url": RAW + f"{ep}.mp4", "cover_url": RAW + f"{ep}.jpg",
        "caption": req["caption"], "share_to_feed": "true", "is_ai_generated": "true"})[0]["id"]
    for _ in range(20):
        time.sleep(30)
        st = call(IG + f"{box}?fields=status_code,status", t)[0]
        if st["status_code"] == "FINISHED":
            break
        if st["status_code"] != "IN_PROGRESS":
            raise Fail(f"Instagram could not process the video: {st}")
    else:
        raise Fail("Instagram was still processing after 10 minutes; nothing was posted")
    try:
        mid = call(IG + f"{uid}/media_publish", t, form={"creation_id": box})[0]["id"]
    except Exception as e:
        return {"status": "unknown", "error": clean(f"publish outcome unclear: {e}")}
    res = {"status": "published", "media_id": mid}
    try:
        res["url"] = call(IG + f"{mid}?fields=permalink", t)[0]["permalink"]
    except Exception as e:
        res["url_error"] = clean(str(e))
    return res


def main():
    req = json.loads((ROOT / "publish/request.json").read_text(encoding="utf-8"))
    ep = "check" if req["mode"] == "check" else req["episode"]
    if ep != "check" and (req["mode"] != "publish" or not re.fullmatch(r"ep\d{2,3}", ep)):
        sys.exit("bad request")
    path = ROOT / f"publish/results/{ep}.json"
    path.parent.mkdir(exist_ok=True)
    res = json.loads(path.read_text(encoding="utf-8")) if path.exists() and ep != "check" else {}
    res["request_id"] = req["request_id"]
    jobs = {"youtube": post_youtube, "instagram": post_instagram}
    for name in req["platforms"]:
        if res.get(name, {}).get("status") in ("published", "unknown"):
            continue
        try:
            if ep == "check":
                who = yt_check()[1] if name == "youtube" else ig_check()[2]
                res[name] = {"status": "ok", "account": who}
            else:
                res[name] = jobs[name](ep, req)
        except Exception as e:
            res[name] = {"status": "failed", "error": clean(f"{type(e).__name__}: {e}")}
        path.write_text(json.dumps(res, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(json.dumps(res, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
