"""Cross-post each Short to TikTok when it goes public on YouTube.

Runs inside the upload workflow every 15 minutes. For every Short whose YouTube publish time has
passed (and that went public after tiktok.start_at), it posts the same render to TikTok with the
Content Posting API (Direct Post, FILE_UPLOAD) and writes data/shorts/<id>/tiktok.json.

Does nothing until the three secrets exist (TIKTOK_CLIENT_KEY, TIKTOK_CLIENT_SECRET,
TIKTOK_REFRESH_TOKEN) and config tiktok.enabled is true. While TikTok has not approved (audited)
the app, TikTok only allows private posts; this script then posts SELF_ONLY and says so in alerts.
"""
import os
import sys
import time
from datetime import timedelta
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DATA, WORK, config, iso, load_json, now_utc, save_json, short_dirs  # noqa: E402
from upload import alert, download_render  # noqa: E402

API = "https://open.tiktokapis.com/v2"
LIMIT = DATA / "tiktok_limit.json"


def access_token():
    r = requests.post(f"{API}/oauth/token/", data={
        "client_key": os.environ["TIKTOK_CLIENT_KEY"], "client_secret": os.environ["TIKTOK_CLIENT_SECRET"],
        "grant_type": "refresh_token", "refresh_token": os.environ["TIKTOK_REFRESH_TOKEN"]},
        headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=30)
    j = r.json()
    if r.status_code >= 400 or "access_token" not in j:
        raise RuntimeError(f"TikTok sign-in refresh failed: {r.status_code} {str(j)[:300]}")
    if j.get("refresh_token") and j["refresh_token"] != os.environ["TIKTOK_REFRESH_TOKEN"]:
        save_json(DATA / "tiktok_token_note.json", {"at": iso(), "note": "TikTok issued a new refresh token; "
                  "the old one keeps working until it expires (365 days). Ask Claude to rotate the secret before then."})
    return j["access_token"]


def call(tok, path, body):
    r = requests.post(f"{API}{path}", json=body, timeout=60,
                      headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json; charset=UTF-8"})
    j = r.json() if r.content else {}
    err = (j.get("error") or {}).get("code", "")
    if err and err != "ok":
        raise TikTokError(err, (j.get("error") or {}).get("message", ""), r.status_code)
    return j.get("data", {})


class TikTokError(Exception):
    def __init__(self, code, msg, status):
        super().__init__(f"{status} {code}: {msg[:300]}")
        self.code = code


def caption(spec, cfg):
    tags = [t.replace(" ", "") for t in (spec.get("tags") or []) if t and len(t) < 25][:4]
    tags += [t for t in cfg.get("hashtags", []) if t not in tags]
    credit = next((ln for ln in (spec.get("description") or "").splitlines() if ln.startswith("Footage:")), "")
    credit = credit.split(": http")[0].split(" http")[0].rstrip(":").strip()
    lines = [spec["title"], "", " ".join("#" + t.lstrip("#") for t in tags[:8]), ""]
    lines.append(credit or "Footage: U.S. government (public domain).")
    lines.append("Not affiliated with or endorsed by the U.S. government.")
    return "\n".join(lines)[:2200]


def post(tok, path, spec, cfg):
    info = call(tok, "/post/publish/creator_info/query/", {})
    opts = info.get("privacy_level_options") or ["SELF_ONLY"]
    privacy = "PUBLIC_TO_EVERYONE" if "PUBLIC_TO_EVERYONE" in opts else opts[0]
    size = path.stat().st_size
    chunk = size if size <= 64 * 1024 * 1024 else 10 * 1024 * 1024
    count = 1 if chunk == size else size // chunk
    init = call(tok, "/post/publish/video/init/", {
        "post_info": {"title": caption(spec, cfg), "privacy_level": privacy, "disable_duet": False,
                      "disable_stitch": False, "disable_comment": False, "video_cover_timestamp_ms": 500,
                      "brand_content_toggle": False, "brand_organic_toggle": False},
        "source_info": {"source": "FILE_UPLOAD", "video_size": size, "chunk_size": chunk, "total_chunk_count": count}})
    with open(path, "rb") as f:
        for i in range(count):
            start = i * chunk
            end = size - 1 if i == count - 1 else start + chunk - 1
            f.seek(start)
            data = f.read(end - start + 1)
            r = requests.put(init["upload_url"], data=data, timeout=600, headers={
                "Content-Type": "video/mp4", "Content-Length": str(len(data)),
                "Content-Range": f"bytes {start}-{end}/{size}"})
            if r.status_code >= 400:
                raise TikTokError("upload_failed", r.text, r.status_code)
    status = "PROCESSING"
    for _ in range(20):
        time.sleep(6)
        st = call(tok, "/post/publish/status/fetch/", {"publish_id": init["publish_id"]})
        status = st.get("status", status)
        if status in ("PUBLISH_COMPLETE", "FAILED"):
            if status == "FAILED":
                raise TikTokError("publish_failed", str(st.get("fail_reason")), 200)
            break
    return init["publish_id"], privacy, status


def main():
    cfg = config().get("tiktok", {})
    if not cfg.get("enabled") or not all(os.environ.get(k) for k in
                                         ("TIKTOK_CLIENT_KEY", "TIKTOK_CLIENT_SECRET", "TIKTOK_REFRESH_TOKEN")):
        print("TikTok not set up yet; skipping")
        return
    lim = load_json(LIMIT)
    if lim and lim.get("until", "") > iso():
        print(f"TikTok paused until {lim['until']} ({lim.get('reason')})")
        return
    start = cfg.get("start_at", "")
    due = []
    for d in short_dirs():
        u = load_json(d / "upload.json") or {}
        t = u.get("publish_at")
        if not t or t > iso() or t < start or (d / "tiktok.json").exists():
            continue
        due.append((t, d))
    due.sort()
    if not due:
        print("no Shorts due on TikTok")
        return
    tok = access_token()
    done = 0
    for t, d in due[:int(cfg.get("max_per_run", 2))]:
        spec = load_json(d / "spec.json")
        build = load_json(d / "build.json") or {}
        try:
            path = download_render(build["asset_url"], WORK / "tt" / f"{d.name}.mp4")
            pid, privacy, status = post(tok, path, spec, cfg)
            path.unlink(missing_ok=True)
        except TikTokError as e:
            if e.code in ("spam_risk_too_many_posts", "reached_active_user_cap", "rate_limit_exceeded"):
                save_json(LIMIT, {"at": iso(), "reason": e.code, "until": iso(now_utc() + timedelta(hours=3))})
                alert("tiktok_limit", f"TikTok said {e.code}; pausing 3 h")
                break
            if e.code in ("access_token_invalid", "scope_not_authorized"):
                alert("tiktok_auth", f"TikTok sign-in problem: {e}")
                break
            alert("tiktok_error", f"{d.name}: {e}")
            continue
        except Exception as e:  # noqa: BLE001
            alert("tiktok_error", f"{d.name}: {e}")
            continue
        save_json(d / "tiktok.json", {"short_id": d.name, "publish_id": pid, "privacy": privacy,
                                      "status": status, "posted_at": iso(), "title": spec["title"]})
        print(f"TikTok: posted {d.name} ({privacy}, {status})")
        if privacy != "PUBLIC_TO_EVERYONE":
            alert("tiktok_private", "TikTok posted privately: the app is not approved (audited) by TikTok yet")
        done += 1
    save_json(DATA / "tiktok_last.json", {"at": iso(), "posted": done, "due": len(due)})


if __name__ == "__main__":
    main()
