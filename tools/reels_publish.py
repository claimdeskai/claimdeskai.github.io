"""Upload and schedule one finished short: YouTube (native publishAt), Instagram Reels (publish, then the
first comment), TikTok (caption + first comment printed for TikTok's own scheduler - no write API).

Built for one to two videos per platform: every command names its short, a publish.json ledger stops double
uploads, and dry run is the default. Schedule mode uploads YouTube early with publishAt set to the plan row's
slot and creates a Windows Task Scheduler job that posts the Instagram reel at that time; TikTok stays manual.

DRY RUN by default: prints exactly what would happen, touches nothing. --live is the only path to the network.

Gates (all must pass before any upload): approved.json, qc.json with fail 0, final.mp4, post.md, and a dated
plan row (row number = short number unless --row).

CLI (run from the reels folder):
  python reels_publish.py post S<NNN> [--live] [--only yt|ig|tiktok] [--row N]
  python reels_publish.py schedule S<NNN> [--live] [--row N]      # yt publishAt + an IG task + TikTok paste text
  python reels_publish.py list                                    # what is uploaded and what is waiting
"""
import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import reels_dm as D
import reels_paths as P
import reels_plan

YT_UPLOAD = "https://www.googleapis.com/upload/youtube/v3/videos"  # resumable endpoint
IG_RUPLOAD = "https://rupload.facebook.com/ig-api-upload"  # Meta, resumable video upload host
IG_STATUS_TIMEOUT_S = 420  # internal: max wait for a container to finish processing
IG_STATUS_POLL_S = 15  # internal: poll interval
LEDGER = P.SCRIPTS / "publish.json"  # internal, short -> per-platform result; stops double uploads
TASK_PREFIX = "ClaimDeskAi"  # Windows Task Scheduler task name prefix
LOCAL_TZ_OFFSET_H = 3  # plan slots are UTC+3 (reels_paths.SLOT); the Windows task uses local time
YT_COMMENT_LEAD_MIN = 5  # internal: first-comment task starts this long after publishAt (or after now when public)
YT_COMMENT_RI_MIN = 15  # internal: the first-comment task repeats this often ...
YT_COMMENT_DU = "03:00"  # ... for this long (a slow processing video still gets its comment)
GH_REPO = "claimdeskai/claimdeskai-media"  # public release host for the Instagram fallback
GH_TIMEOUT_S = 900  # internal: one gh call (a big upload) may take this long


class PublishError(Exception):
    pass


def _say(msg):
    D._say(msg)


def log(msg):
    D.log(msg)


def short_n(value):
    """1 from 'S001' or '1'."""
    m = re.fullmatch(r"[Ss]?(\d+)", str(value).strip())
    if not m:
        raise PublishError(f"short must be S<NNN> or a number, got {value!r}")
    return int(m.group(1))


def _fenced(path, heading):
    """The ```text block under '## <heading>' in a platform md file written by reels_post.py."""
    text = Path(path).read_text(encoding="utf-8")
    m = re.search(rf"## {re.escape(heading)}\s*```text\n(.*?)```", text, re.S)
    if not m or not m.group(1).strip():
        raise PublishError(f"no '## {heading}' text block in {Path(path).name}")
    return m.group(1).rstrip("\n")


def _caption_block(path):
    """The caption: the first ```text block of tiktok.md or instagram.md."""
    m = re.search(r"```text\n(.*?)```", Path(path).read_text(encoding="utf-8"), re.S)
    if not m or not m.group(1).strip():
        raise PublishError(f"no caption text block in {Path(path).name}")
    return m.group(1).rstrip("\n")


def _qc_passed(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8")).get("fail", 1) == 0
    except (OSError, ValueError):
        return False


def gates(n, need_row=True):
    """Every upload gate for one short; raises PublishError naming the missing step."""
    checks = (("approved.json", P.work_file(n, "approved.json")),
              ("qc.json (0 FAIL)", P.work_file(n, "qc.json")),
              ("final.mp4", P.any_file(n, "final.mp4")),
              ("post.md", P.work_file(n, "post.md")))
    for label, path in checks:
        if not path.is_file():
            raise PublishError(f"{label} missing: {path} (finish the claimdesk_video steps first)")
    if not _qc_passed(checks[1][1]):
        raise PublishError("qc.json holds a FAIL: rerun step 3 until QC is 0 FAIL")
    out = {"approved": checks[0][1], "qc": checks[1][1], "final": checks[2][1], "post": checks[3][1],
           "when_utc": None, "row_id": None}
    if need_row:
        row = plan_row(n)
        out["when_utc"], out["row_id"] = row_dt_utc(row), row["id"]
    return out


def plan_row(n, row=None):
    """The plan row that owns this short's slot: row number = short number unless --row."""
    try:
        state = reels_plan.load()
    except (FileNotFoundError, ValueError) as e:
        raise PublishError(f"plan.md unreadable: {e}")
    rid = row or n
    r = next((r for r in state["rows"] if r["id"] == rid), None)
    if r is None:
        raise PublishError(f"plan row {rid} does not exist (plan holds {len(state['rows'])} rows)")
    if r["status"] not in ("Not Done", "In Progress", "Done"):
        raise PublishError(f"plan row {rid} is {r['status']}; a Moved row is re-dated by the planner first")
    if not str(r.get("date", "")).strip() or r["date"] == "-":
        raise PublishError(f"plan row {rid} has no date")
    return r


def row_dt_utc(row):
    """The row's slot as UTC (plan slots are 21:00 UTC+3)."""
    return reels_plan.row_dt(row).astimezone(timezone.utc)


def _load_ledger():
    if not LEDGER.exists():
        return {}
    try:
        data = json.loads(LEDGER.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def _save_ledger(data):
    tmp = LEDGER.parent / (LEDGER.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    D.os.replace(tmp, LEDGER)


def _record(n, platform, value):
    data = _load_ledger()
    entry = data.setdefault(f"S{n:03d}", {})
    entry[platform] = value
    _save_ledger(data)


def _already(n, platform):
    return (_load_ledger().get(f"S{n:03d}") or {}).get(platform)


# ---- YouTube: resumable videos.insert, private with publishAt, then the first-comment link ----

def _request(method, url, headers, body=None, timeout=600):
    """One HTTP call that keeps the response headers (the resumable Location and Range headers are data)."""
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as e:  # an error body is a result, not a crash
        return e.code, dict(e.headers or {}), e.read()


def _yt_upload(final_mp4, title, description, tags, publish_at_utc):
    """One resumable upload. Returns the video id."""
    meta = {"snippet": {"title": title, "description": description, "tags": tags,
                        "categoryId": "28"},  # 28 = Science & Technology
            "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False,
                       "containsSyntheticMedia": True}}
    if publish_at_utc is not None:  # YouTube wants private until publishAt; no publishAt means public now
        meta["status"]["privacyStatus"] = "private"
        meta["status"]["publishAt"] = publish_at_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    token = D._yt_access_token()
    status, headers, body = _request(
        "POST", f"{YT_UPLOAD}?uploadType=resumable&part=snippet,status",
        {"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        json.dumps(meta).encode("utf-8"))
    url = headers.get("Location") or headers.get("location")
    if status != 200 or not url:
        raise D.DMError(f"YouTube upload init failed: HTTP {status}: {body[-400:].decode(errors='replace')}")
    data = Path(final_mp4).read_bytes()
    size, sent = len(data), 0
    while True:
        status, headers, body = _request(
            "PUT", url, {"Authorization": f"Bearer {token}", "Content-Type": "video/mp4",
                         "Content-Length": str(size - sent),
                         "Content-Range": f"bytes {sent}-{size - 1}/{size}"}, data[sent:])
        if status in (200, 201):
            out = json.loads(body.decode("utf-8") or "{}")
            vid = str(out.get("id") or "")
            if not vid:
                raise D.DMError("YouTube upload finished without a video id")
            return vid
        if status == 308:  # resume from the offset YouTube confirmed
            probe_status, probe_headers, _ = _request(
                "PUT", url, {"Authorization": f"Bearer {token}", "Content-Range": f"bytes */{size}",
                             "Content-Length": "0"}, b"", timeout=60)
            m = re.search(r"bytes=0-(\d+)", probe_headers.get("Range") or probe_headers.get("range") or "")
            if not m:
                raise D.DMError(f"YouTube upload stalled at {sent} bytes and YouTube reports no progress")
            sent = int(m.group(1)) + 1
            continue
        raise D.DMError(f"YouTube upload failed: HTTP {status}: {body[-400:].decode(errors='replace')}")


def yt_post(n, g, dry):
    if _already(n, "yt"):
        _say(f"youtube: S{n:03d} already uploaded (video {_already(n, 'yt')['video_id']}); nothing to do")
        return
    ytp = P.any_file(n, "youtube.md")
    title = _fenced(ytp, "Title").strip()
    description = _fenced(ytp, "Description")
    tags = [t.strip() for t in _fenced(ytp, "Tags").split(",") if t.strip()]
    when = g["when_utc"]
    if when is not None and when <= datetime.now(timezone.utc):
        when = None  # the slot is already past: publish as soon as it is processed
    _say(f"youtube: upload {Path(g['final']).name} ({Path(g['final']).stat().st_size // 1048576} MB), "
         f"title {counted_hook(title)!r}..., publishAt "
         f"{when.strftime('%Y-%m-%d %H:%M UTC') if when else 'as soon as processed'}")
    if dry:
        _say("youtube: DRY RUN, nothing uploaded")
        _yt_comment_task(n, when, dry=True)
        return
    vid = _yt_upload(g["final"], title, description, tags, when)
    _record(n, "yt", {"video_id": vid,
                      "posted_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
    _say(f"youtube: uploaded video {vid}" + (f", goes public {when.strftime('%Y-%m-%d %H:%M UTC')}" if when else ""))
    try:
        D.yt_link(n, vid)  # queue the first comment (posted by reels_dm --once once the video is public)
    except D.DMError as e:
        _say(f"WARN: {e}")
    _yt_comment_task(n, when, dry=False)


def yt_comment_fire_local(when_utc, now=None):
    """Local start of the first-comment task: 5 min after publishAt, or 5 min from now when public at once."""
    if when_utc is None:
        base_time = now or datetime.now()
    else:
        base_time = when_utc.astimezone(timezone(timedelta(hours=LOCAL_TZ_OFFSET_H))).replace(tzinfo=None)
    return base_time + timedelta(minutes=YT_COMMENT_LEAD_MIN)


def yt_comment_argv(n, fire_local):
    """schtasks argv: runs reels_dm.py --once every 15 min for 3 h from fire_local (list args, no shell)."""
    py = sys.executable or "python"
    scripts = Path(__file__).resolve().parent
    tr = subprocess.list2cmdline([py, str(scripts / "reels_dm.py"), "--once"])
    return ["schtasks", "/Create", "/SC", "ONCE", "/TN", f"{TASK_PREFIX}_S{n:03d}_YTC", "/F",
            "/ST", f"{fire_local:%H:%M}", "/SD", _sd(fire_local),
            "/RI", str(YT_COMMENT_RI_MIN), "/DU", YT_COMMENT_DU, "/TR", tr]


def _yt_comment_task(n, when, dry):
    """After a live YouTube upload: the Task Scheduler job that lets reels_dm --once post the first comment."""
    argv = yt_comment_argv(n, yt_comment_fire_local(when))
    if dry:
        _say(f"  would create: {subprocess.list2cmdline(argv)}")
        return
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        _say(f"WARN: first-comment task not created ({e}); run by hand: {subprocess.list2cmdline(argv)}")
        return
    if proc.returncode != 0:
        _say(f"WARN: first-comment task not created (exit {proc.returncode}): "
             f"{(proc.stderr or proc.stdout).strip()[:200]}; run by hand: {subprocess.list2cmdline(argv)}")
        return
    _say(f"youtube first-comment task: {TASK_PREFIX}_S{n:03d}_YTC from {argv[argv.index('/ST') + 1]} "
         f"every {YT_COMMENT_RI_MIN} min for 3 h")


# ---- Instagram: resumable REELS container, publish, then the first comment (recorded in the ig ledger) ----

def ig_post(n, g, dry):
    if _already(n, "ig"):
        _say(f"instagram: S{n:03d} already posted (media {_already(n, 'ig')['media_id']}); nothing to do")
        return
    igp = P.any_file(n, "instagram.md")
    caption = _caption_block(igp)
    first = D.first_comment_from_md(igp, D.IG_FIRST_COMMENT_RE)
    _say(f"instagram: publish reel from {Path(g['final']).name}, caption {counted_hook(caption)!r}..., "
         f"then comment {first[:40]!r}...")
    _say("reminder: set the Instagram AI-content label at upload (AI_DISCLOSURE on).")
    if dry:
        _say("instagram: if the resumable upload is refused, final.mp4 goes to GitHub first:")
        host_on_github(n, g["final"], dry=True)
        _say("instagram: DRY RUN, nothing posted")
        return
    cfg = D.load_config()
    try:
        container = _ig_resumable_container(cfg, caption, g["final"])
    except D.DMError as e:  # Instagram-Login accounts may refuse the resumable path: host the file instead
        _say(f"WARN: resumable upload refused ({e}); hosting final.mp4 on GitHub and posting from its URL")
        video_url = host_on_github(n, g["final"], dry=False)
        status, data = D.api(cfg, "POST", f"{cfg['account_id']}/media",
                             body={"media_type": "REELS", "video_url": video_url, "caption": caption})
        if status != 200 or not data.get("id"):
            raise D.DMError(f"Instagram container from video_url failed: HTTP {status}: {D._error_text(data)}")
        container = str(data["id"])
    deadline = time.time() + IG_STATUS_TIMEOUT_S
    while True:
        status, data = D.api(cfg, "GET", container, params={"fields": "status_code"})
        code = str((data or {}).get("status_code", ""))
        if code == "FINISHED":
            break
        if status != 200 or code in ("ERROR", "EXPIRED"):
            raise D.DMError(f"Instagram container {container} processing failed: HTTP {status}: {D._error_text(data)}")
        if time.time() > deadline:
            raise D.DMError(f"Instagram container {container} not FINISHED after {IG_STATUS_TIMEOUT_S} s; "
                            "rerun this command later - the container survives")
        time.sleep(IG_STATUS_POLL_S)
    status, data = D.api(cfg, "POST", f"{cfg['account_id']}/media_publish", body={"creation_id": container})
    if status != 200 or not data.get("id"):
        raise D.DMError(f"Instagram publish failed: HTTP {status}: {D._error_text(data)}")
    media_id = str(data["id"])
    _record(n, "ig", {"media_id": media_id, "posted_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
    _say(f"instagram: published media {media_id}")
    status, data = D.api(cfg, "POST", f"{media_id}/comments", body={"message": first})
    comment_id = str(data.get("id") or "") if status == 200 else ""
    log(f"instagram first comment HTTP {status} media {media_id}")
    if status == 200:
        _say(f"instagram: first comment posted ({comment_id or 'posted'}); pin it by hand in the app")
    else:
        _say(f"WARN: first comment failed (HTTP {status}: {D._error_text(data)}); "
             f"run: python reels_dm.py link ig {n} {media_id} and the next --once pass posts it")
    if comment_id:  # record it so reels_dm --once never double-posts
        ledger = D._load_ig_ledger()
        ledger[media_id] = {"short": n, "text": first, "comment_id": comment_id}
        D._save_json(D.IG_LEDGER, ledger)
    if status == 200:
        _ig_verify(cfg, media_id, comment_id)


def _ig_resumable_container(cfg, caption, final_mp4):
    """Resumable REELS container and the rupload of final.mp4. Raises DMError when Meta refuses either step."""
    status, data = D.api(cfg, "POST", f"{cfg['account_id']}/media",
                         body={"media_type": "REELS", "upload_type": "resumable", "caption": caption})
    if status != 200 or not data.get("id"):
        raise D.DMError(f"Instagram container failed: HTTP {status}: {D._error_text(data)}")
    container = str(data["id"])
    video = Path(final_mp4).read_bytes()
    url = f"{IG_RUPLOAD}/{P.IG_API_VERSION}/{container}"
    headers = {"Authorization": f"OAuth {cfg['token']}", "offset": "0", "file_size": str(len(video)),
               "Content-Type": "application/octet-stream"}
    up_status, up_data = D._http("POST", url, headers, video)
    if up_status not in (200, 201) or not (up_data or {}).get("success", False):
        raise D.DMError(f"Instagram video upload failed: HTTP {up_status}: {D._error_text(up_data)}")
    return container


def _ig_verify(cfg, media_id, comment_id):
    """Read the first comment back from /<media-id>/comments: prints verified or a WARN, never raises."""
    try:
        found = D._comments(cfg, media_id)
    except Exception as e:  # noqa: BLE001 - the read-back is advisory only
        _say(f"WARN: instagram read-back failed on media {media_id}: {type(e).__name__}")
        return
    if comment_id and any(str(c.get("id")) == comment_id for c in found):
        _say(f"instagram: verified first comment {comment_id} is live on media {media_id}")
    else:
        _say(f"WARN: instagram first comment not found on read-back of media {media_id}")


def _gh(argv):
    """One gh call with list args and no shell: (returncode, stdout, stderr)."""
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=GH_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise PublishError(f"gh could not run ({type(e).__name__}): is GitHub CLI installed and logged in?")
    return proc.returncode, proc.stdout, proc.stderr


def _gh_ok(argv, label):
    rc, _, err = _gh(argv)
    if rc != 0:
        raise PublishError(f"{label} failed (exit {rc}): {err.strip()[-200:] or 'no message'}")


def host_on_github(n, final_mp4, dry):
    """Host final.mp4 as release asset S<NNN>.mp4 in GH_REPO; returns the download URL. Dry run prints the commands."""
    tag = f"S{n:03d}"
    url = f"https://github.com/{GH_REPO}/releases/download/{tag}/{tag}.mp4"
    repo_args = ["--repo", GH_REPO]
    create_repo = ["gh", "repo", "create", GH_REPO, "--public", "--add-readme",
                   "--description", "ClaimDeskAi media hosting for Instagram video uploads"]
    create_release = ["gh", "release", "create", tag] + repo_args + ["--title", tag, "--notes", f"ClaimDeskAi {tag}"]
    if dry:
        _say(f"  would run: gh repo view {GH_REPO}  (if that fails: {subprocess.list2cmdline(create_repo)})")
        _say(f"  would run: gh release view {tag} --repo {GH_REPO}  (if that fails: {subprocess.list2cmdline(create_release)})")
        _say(f"  would run: gh release upload {tag} <copy of final.mp4 named {tag}.mp4> --repo {GH_REPO} --clobber")
        _say(f"  video_url: {url}")
        return url
    if _gh(["gh", "repo", "view", GH_REPO])[0] != 0:
        _gh_ok(create_repo, "gh repo create")
    if _gh(["gh", "release", "view", tag] + repo_args)[0] != 0:
        _gh_ok(create_release, "gh release create")
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / f"{tag}.mp4"
        shutil.copyfile(final_mp4, copy)  # the asset name must be S<NNN>.mp4
        _gh_ok(["gh", "release", "upload", tag, str(copy)] + repo_args + ["--clobber"], "gh release upload")
    _say(f"github: {tag}.mp4 hosted at {url}")
    return url


def counted_hook(caption):
    return " ".join(caption.split())[:48]


# ---- TikTok: no write API; print everything its own uploader needs ----

def tt_post(n, g, dry):
    if _already(n, "tiktok"):
        _say(f"tiktok: S{n:03d} already marked done; nothing to do")
        return
    tkp = P.any_file(n, "tiktok.md")
    caption = _caption_block(tkp)
    first = D.first_comment_from_md(tkp, D.TT_FIRST_COMMENT_RE)
    when = g["when_utc"]
    _say(f"tiktok: upload {Path(g['final']).name} in the TikTok app or web uploader")
    _say(f"  schedule: {when.strftime('%Y-%m-%d %H:%M UTC')} (TikTok's built-in scheduler), AI-content label ON")
    _say("  caption:")
    for line in caption.splitlines():
        _say(f"    {line}")
    _say("  first comment (paste right after it goes live, then pin it):")
    _say(f"    {first}")
    if dry:
        _say("tiktok: DRY RUN, printed only")
        return
    _record(n, "tiktok", {"done": True, "scheduled_for": when.strftime("%Y-%m-%dT%H:%M:%SZ")})


# ---- schedule: YouTube publishAt now, Instagram via a Windows scheduled task, TikTok paste text ----

def _sd(day):
    """schtasks /SD wants the Windows short-date order (this PC: mm/dd/yyyy), never ISO."""
    order = "M"
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Control Panel\International") as k:
            order = (winreg.QueryValueEx(k, "sShortDate")[0].strip() or "M")[0].upper()
    except OSError:
        pass
    return day.strftime({"D": "%d/%m/%Y", "Y": "%Y/%m/%d"}.get(order, "%m/%d/%Y"))


def schtasks_argv(n, when_local):
    """The Windows Task Scheduler job that posts the reel at the slot time (the PC must be on); list args, no shell."""
    py = sys.executable or "python"
    scripts = Path(__file__).resolve().parent
    tr = subprocess.list2cmdline([py, str(scripts / Path(__file__).name), "post", f"S{n:03d}", "--live", "--only", "ig"])
    return ["schtasks", "/Create", "/SC", "ONCE", "/TN", f"{TASK_PREFIX}_S{n:03d}_IG", "/F",
            "/ST", f"{when_local:%H:%M}", "/SD", _sd(when_local), "/TR", tr]


def schtasks_cmd(n, when_local):
    """schtasks_argv as one printable command line."""
    return subprocess.list2cmdline(schtasks_argv(n, when_local))


def schedule(n, g, dry):
    """YT goes up now as private with publishAt; IG waits for the slot via Task Scheduler; TikTok is manual."""
    when = g["when_utc"]
    row = plan_row(n, g.get("row_id"))
    when_local = reels_plan.row_dt(row).replace(tzinfo=None)  # the slot is already local time (UTC+3)
    _say(f"schedule S{n:03d}: slot {when.strftime('%Y-%m-%d %H:%M UTC')}")
    if dry:
        _say(f"  would run: post S{n:03d} --live --only yt  (private upload with publishAt)")
        _say(f"  would create: {schtasks_cmd(n, when_local)}")
        tt_post(n, g, dry)
        _say("schedule: DRY RUN, nothing uploaded or scheduled")
        return
    yt_post(n, g, dry)
    cmd = schtasks_cmd(n, when_local)
    try:
        proc = subprocess.run(schtasks_argv(n, when_local), capture_output=True, text=True, timeout=60)
        _say(f"instagram task: {proc.stdout.strip() or proc.stderr.strip() or 'created'}")
    except (OSError, subprocess.TimeoutExpired) as e:
        _say(f"WARN: the Task Scheduler job was not created ({e}); run this by hand:")
        _say(f"  {cmd}")
    _say(f"instagram: the task runs only while the PC is on; check it with `schtasks /Query /TN {TASK_PREFIX}_S{n:03d}_IG`")
    tt_post(n, g, dry)


def list_status():
    ledger = _load_ledger()
    if not ledger:
        _say("publish.json: nothing uploaded yet")
        return
    for short, platforms in sorted(ledger.items()):
        parts = ", ".join(f"{k}: {json.dumps(v)[:60]}" for k, v in platforms.items())
        _say(f"{short}: {parts}")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Upload and schedule one finished short (dry run unless --live).")
    sub = parser.add_subparsers(dest="command", required=True)
    def add(name, help_text):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("short", help="S<NNN> (or the plain number)")
        p.add_argument("--live", action="store_true", help="really upload/post; without it everything is printed only")
        p.add_argument("--only", choices=("yt", "ig", "tiktok"), help="restrict to one platform")
        p.add_argument("--row", type=int, help="plan row holding the slot time (default: the short number)")
        return p
    add("post", "upload/post one short now (YouTube gets publishAt when the row slot is in the future)")
    add("schedule", "upload YouTube early with publishAt, create the Instagram task, print the TikTok plan")
    sub.add_parser("list", help="show publish.json")
    args = parser.parse_args(argv)
    try:
        if args.command == "list":
            list_status()
            return 0
        n = short_n(args.short)
        g = gates(n, need_row=True)
        if args.row is not None:
            g["when_utc"] = row_dt_utc(plan_row(n, args.row))
        dry = not args.live
        only = args.only
        if args.command == "schedule":
            schedule(n, g, dry)
            return 0
        if only in (None, "yt"):
            yt_post(n, g, dry)
        if only in (None, "ig"):
            ig_post(n, g, dry)
        if only in (None, "tiktok"):
            tt_post(n, g, dry)
    except (PublishError, D.DMError, D.RateLimited) as e:
        _say(f"error: {e}")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
