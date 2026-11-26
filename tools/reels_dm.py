"""Auto-DM for Instagram comments on Reels, plus first comments: YouTube once a linked video is public,
Instagram right after a linked reel is posted (link ig), TikTok as paste text (link tiktok, no API).

Run from the reels folder: python reels_dm.py doctor | --once [--dry-run] | yt-login | link yt <n> <video id>
| link ig <n> <media id> | link tiktok <n>
Secrets (IG token, Google client secret, refresh and access tokens) are masked in every printed or logged line.
"""
import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import reels_paths as P

CONFIG = P.DM_CONFIG
RULES = P.DM_RULES
SENT = P.DM_SENT
LOG = P.DM_LOG
RATE_LIMIT_CODES = {4, 17, 32, 613}  # Meta codes for app or account throttling
PAGE_LIMIT = 5  # shortcut: comment paging stops at 5 pages of 50 per reel, upgrade when a reel passes 250 comments
SENT_SUFFIX = "\n\nSent automatically."
TS_FORMAT = "%Y-%m-%dT%H:%M:%S%z"  # Meta comment timestamps, e.g. 2026-11-10T12:00:00+0000
YT_CONFIG = P.SCRIPTS / "yt_config.json"  # internal, paths only: client_secret and token_file
YT_LEDGER = P.SCRIPTS / "yt_comments.json"  # internal, video id -> short, comment text, comment id once posted
YT_API = "https://www.googleapis.com/youtube/v3"  # YouTube Data API v3
YT_SCOPE = "https://www.googleapis.com/auth/youtube.force-ssl"  # scope commentThreads.insert needs
YT_AUTH_URI = "https://accounts.google.com/o/oauth2/auth"  # fixed: secrets go only to Google, never to a URL from a file
YT_TOKEN_URI = "https://oauth2.googleapis.com/token"  # fixed, same reason
YT_LOGIN_TIMEOUT_S = 300  # internal: time to finish the browser sign-in
YT_TOKEN_MARGIN_S = 60  # internal: refresh the access token this long before it expires
YT_IDS_PER_CALL = 50  # videos.list takes at most 50 ids per call
VIDEO_ID_RE = re.compile(r"[A-Za-z0-9_-]{11}")
IG_MEDIA_ID_RE = re.compile(r"\d{5,}")  # Instagram media ids are numeric
FIRST_COMMENT_RE = re.compile(r"^first_comment: (.+)$", re.M)  # line written by reels_post.py
IG_FIRST_COMMENT_RE = re.compile(r"## First comment\s*```text\n(.*?)```", re.S)  # instagram.md block written by reels_post.py
TT_FIRST_COMMENT_RE = re.compile(r"## First comment\s*```text\n(.*?)```", re.S)  # tiktok.md block written by reels_post.py
IG_LEDGER = P.SCRIPTS / "ig_comments.json"  # internal, media id -> short, comment text, comment id once posted
MIN_SECRET_LEN = 8  # shorter values are not masked (they would mangle ordinary text)


class DMError(Exception):
    pass


class RateLimited(Exception):
    pass


def _http(method, url, headers, body_bytes):
    req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as e:  # Meta puts the reason in the body, so an error is a result, not a crash
        status, raw = e.code, e.read()
    except (urllib.error.URLError, OSError) as e:  # no answer at all: DNS, refused, timeout
        raise DMError(f"network error on {method} {url.split('?')[0]}: {getattr(e, 'reason', e)}") from e
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError:
        data = {}
    return status, data if isinstance(data, dict) else {}


def mask(token):
    return "****" + token[-4:]


def _token():
    try:
        return str(json.loads(CONFIG.read_text(encoding="utf-8")).get("token", ""))
    except (OSError, ValueError, AttributeError):
        return ""


def _redact(text):
    for secret in [_token()] + _yt_secrets():
        secret = str(secret or "")
        if len(secret) >= MIN_SECRET_LEN:
            text = text.replace(secret, mask(secret))
    return text


def _say(msg):
    print(_redact(msg))


def log(msg):
    with LOG.open("a", encoding="utf-8") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {_redact(msg)}\n")


def _days_left(expires):
    return (date.fromisoformat(expires) - date.today()).days


def load_config():
    if not CONFIG.exists():
        raise DMError(f"{CONFIG} is missing: create it with account_id and token")
    try:
        cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    except ValueError as e:
        raise DMError(f"{CONFIG.name} is not valid JSON: {e}")
    if not isinstance(cfg, dict):
        raise DMError(f"{CONFIG.name} must be a JSON object")
    if not str(cfg.get("token", "")).strip():
        raise DMError(f"token is blank in {CONFIG.name}: paste the long-lived token there")
    if not str(cfg.get("account_id", "")).strip():
        raise DMError(f"account_id is blank in {CONFIG.name}: paste the Instagram account id there")
    expires = str(cfg.get("token_expires", "")).strip()
    if expires:
        try:
            left = _days_left(expires)
        except ValueError:
            raise DMError(f"token_expires must be YYYY-MM-DD in {CONFIG.name}")
        if left < 0:
            raise DMError("token expired: create a new long-lived token and paste it into dm_config.json")
    return cfg


def _load_rules():
    if not RULES.exists():
        return {}
    try:
        rules = json.loads(RULES.read_text(encoding="utf-8"))
    except ValueError as e:
        raise DMError(f"{RULES.name} is not valid JSON: {e}")
    for media_id, rule in rules.items():
        if not str(rule.get("keyword", "")).strip() or not str(rule.get("message", "")).strip():
            raise DMError(f"rule for media {media_id} needs keyword and message in {RULES.name}")
    return rules


def word_match(text, keyword):
    if not keyword.strip():
        return False  # an empty keyword would match every comment
    return re.search(r"(?<!\w)" + re.escape(keyword) + r"(?!\w)", text, re.I) is not None


def load_sent():
    if not SENT.exists():
        return {"comments": [], "people": [], "times": []}
    data = json.loads(SENT.read_text(encoding="utf-8"))
    return {"comments": data.get("comments", []), "people": data.get("people", []), "times": data.get("times", [])}


def _sent_last_hour(sent, now):
    hour_ago = now - timedelta(hours=1)
    sent["times"] = [t for t in sent["times"] if (_parse_ts(t) or hour_ago) > hour_ago]
    return len(sent["times"])


def save_sent(sent):
    tmp = SENT.parent / (SENT.name + ".tmp")
    tmp.write_text(json.dumps(sent, indent=2), encoding="utf-8")
    os.replace(tmp, SENT)  # one rename, so a crash never leaves a half-written ledger


def _headers(cfg):
    return {"Authorization": f"Bearer {cfg['token']}"}


def ig_host(token):
    """EAA... is a Facebook Login token (graph.facebook.com); IGAA... is an Instagram Login token (graph.instagram.com)."""
    return P.IG_FB_HOST if str(token).startswith("EAA") else P.IG_HOST


def api(cfg, method, path, params=None, body=None):
    url = f"{ig_host(cfg['token'])}/{P.IG_API_VERSION}/{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    headers = _headers(cfg)
    body_bytes = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        body_bytes = json.dumps(body).encode("utf-8")
    return _http(method, url, headers, body_bytes)


def _error_text(data):
    err = data.get("error") if isinstance(data.get("error"), dict) else {}
    return str(err.get("message", "no error message"))


def _is_rate_limit(status, data):
    err = data.get("error") if isinstance(data.get("error"), dict) else {}
    return status == 429 or err.get("code") in RATE_LIMIT_CODES


def _parse_ts(text):
    try:
        return datetime.strptime(text, TS_FORMAT)
    except (TypeError, ValueError):
        return None


def _comments(cfg, media_id):
    found = []
    status, data = api(cfg, "GET", f"{media_id}/comments", params={"fields": "id,text,timestamp,username", "limit": 50})
    pages = 0
    while True:
        if status != 200:
            if _is_rate_limit(status, data):
                raise RateLimited(f"rate limit HTTP {status} reading media {media_id}: {_error_text(data)}")
            log(f"comments HTTP {status} media {media_id}: {_error_text(data)}")
            break
        found += data.get("data", [])
        pages += 1
        next_url = (data.get("paging") or {}).get("next")
        if not next_url or pages >= PAGE_LIMIT:
            break
        status, data = _http("GET", next_url, _headers(cfg), None)
    return found


# ---- YouTube first comment: commentThreads.insert once the video is public (scope youtube.force-ssl) ----

def _save_json(path, obj):
    tmp = path.parent / (path.name + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2), encoding="utf-8")
    os.replace(tmp, path)  # one rename, so a crash never leaves a half-written file


def _read_json(path, what):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as e:
        raise DMError(f"{what} unreadable: {path}: {e.strerror}")
    except ValueError:
        raise DMError(f"{what} is not valid JSON: {path}")  # no parser detail: it can quote file content
    if not isinstance(data, dict):
        raise DMError(f"{what} must be a JSON object: {path}")
    return data


def _yt_client():
    if not YT_CONFIG.exists():
        raise DMError(f"{YT_CONFIG.name} missing at {YT_CONFIG}: it needs client_secret and token_file paths")
    cfg = _read_json(YT_CONFIG, YT_CONFIG.name)
    for key in ("client_secret", "token_file"):
        if not str(cfg.get(key, "")).strip():
            raise DMError(f"{key} path is blank in {YT_CONFIG.name}")
    secret_path, token_path = Path(cfg["client_secret"]), Path(cfg["token_file"])
    if not secret_path.is_file():
        raise DMError(f"client secret file missing: {secret_path}")
    app = _read_json(secret_path, "client secret file").get("installed")
    if not isinstance(app, dict) or not app.get("client_id") or not app.get("client_secret"):
        raise DMError(f"{secret_path.name} is not an OAuth desktop client (no installed client_id and client_secret)")
    return app, token_path


def _yt_secrets():
    try:
        app, token_path = _yt_client()
    except DMError:
        return []
    found = [app.get("client_secret")]
    try:  # own try: a broken token file must not stop the client secret being masked
        if token_path.is_file():
            tok = _read_json(token_path, "token file")
            found += [tok.get("refresh_token"), tok.get("access_token")]
    except DMError:
        pass
    return found


def _form_post(url, fields):
    return _http("POST", url, {"Content-Type": "application/x-www-form-urlencoded"},
                 urllib.parse.urlencode(fields).encode("utf-8"))


def _oauth_error(data):
    if isinstance(data.get("error"), dict):
        return _error_text(data)
    return str(data.get("error_description") or data.get("error") or "no error message")


def _seconds(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _yt_access_token():
    app, token_path = _yt_client()
    if not token_path.is_file():
        raise DMError(f"no YouTube token at {token_path}: run python reels_dm.py yt-login")
    tok = _read_json(token_path, "token file")
    if tok.get("access_token") and _seconds(tok.get("expires_at")) > time.time() + YT_TOKEN_MARGIN_S:
        return tok["access_token"]
    if not tok.get("refresh_token"):
        raise DMError("token file has no refresh_token: run python reels_dm.py yt-login")
    status, data = _form_post(YT_TOKEN_URI, {
        "client_id": app["client_id"], "client_secret": app["client_secret"],
        "refresh_token": tok["refresh_token"], "grant_type": "refresh_token"})
    if status != 200 or not data.get("access_token"):
        raise DMError(f"token refresh failed: HTTP {status}: {_oauth_error(data)}; run python reels_dm.py yt-login")
    tok["access_token"] = data["access_token"]
    tok["expires_at"] = time.time() + _seconds(data.get("expires_in", 3600))
    _save_json(token_path, tok)  # saved before any later log line, so _redact knows the new token
    return tok["access_token"]


# ---- Instagram first comment: POST /<media-id>/comments right after the reel is up (same Meta app, comments permission) ----
# ---- TikTok first comment: no comment API, so link tiktok prints the text to paste after upload ----

def first_comment_from_md(path, regex):
    """The ```text block under '## First comment' in a platform md file written by reels_post.py."""
    path = Path(path)
    if not path.is_file():
        raise DMError(f"{path.name} missing for this short: run step 4 first ({path})")
    m = regex.search(path.read_text(encoding="utf-8"))
    if not m or not m.group(1).strip():
        raise DMError(f"no '## First comment' text block in {path.name}: run step 4 first")
    return m.group(1).strip()


def _load_ig_ledger():
    return _read_json(IG_LEDGER, IG_LEDGER.name) if IG_LEDGER.exists() else {}


def ig_link(n, media_id):
    """Queue the reel's first comment: posted by ig_once as soon as the next --once pass runs."""
    if not IG_MEDIA_ID_RE.fullmatch(str(media_id)):
        raise DMError("media id must be the numeric Instagram media id of the published reel")
    text = first_comment_from_md(P.any_file(n, "instagram.md"), IG_FIRST_COMMENT_RE)
    ledger = _load_ig_ledger()
    if (ledger.get(media_id) or {}).get("comment_id"):
        _say(f"media {media_id} already has its first comment: nothing to do")
        return
    ledger[media_id] = {"short": n, "text": text, "comment_id": None}
    _save_json(IG_LEDGER, ledger)
    _say(f"linked S{n:03d} to media {media_id}: the first comment goes up on the next --once pass")


def ig_once(dry_run=False):
    ledger = _load_ig_ledger()
    pending = {mid: job for mid, job in ledger.items() if not job.get("comment_id")}
    if not pending:
        return
    cfg = load_config()
    if dry_run:
        for mid, job in pending.items():
            _say(f"would comment on media {mid} (S{job['short']:03d}): {job['text']}")
        return
    sent = load_sent()
    for mid, job in pending.items():
        if (_load_ig_ledger().get(mid) or {}).get("comment_id"):
            continue  # ledger re-read right before sending
        now = datetime.now(timezone.utc)
        if _sent_last_hour(sent, now) >= P.DM_MAX_PER_HOUR:
            raise RateLimited(f"DM_MAX_PER_HOUR {P.DM_MAX_PER_HOUR} reached before commenting on {mid}")
        status, data = api(cfg, "POST", f"{mid}/comments", body={"message": job["text"]})
        log(f"instagram comment HTTP {status} media {mid}")
        if status == 200:
            comment_id = str(data.get("id") or "posted")
            _say(f"first comment posted on media {mid} (comment {comment_id}): pin it by hand in the Instagram app")
            fresh = _load_ig_ledger()
            fresh.setdefault(mid, job)["comment_id"] = comment_id
            try:
                _save_json(IG_LEDGER, fresh)
            except OSError as e:
                raise DMError(f"comment {comment_id} posted on {mid} but {IG_LEDGER.name} was not saved "
                              f"({e.strerror}): set comment_id for {mid} in it by hand before the next run") from e
            sent["times"].append(now.strftime(TS_FORMAT))
            save_sent(sent)
        elif _is_rate_limit(status, data):
            raise RateLimited(f"rate limit HTTP {status} commenting on {mid}: {_error_text(data)}")
        else:
            log(f"instagram comment failed media {mid}: {_error_text(data)}")


def tt_link(n):
    """Print the TikTok first comment to paste by hand: TikTok has no comment-write API (comments-dm.md)."""
    text = first_comment_from_md(P.any_file(n, "tiktok.md"), TT_FIRST_COMMENT_RE)
    _say(f"TikTok first comment for S{n:03d} (paste it right after upload, then pin it):")
    _say(text)


def tt_doctor():
    _say("tiktok: no comment API; paste the tiktok.md First comment by hand after each upload")


def yt_login(open_browser=webbrowser.open, timeout=YT_LOGIN_TIMEOUT_S):
    """One-time Google sign-in (OAuth desktop flow with PKCE and a loopback redirect). Saves the token file."""
    app, token_path = _yt_client()
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")
    state = secrets.token_urlsafe(16)
    result = {}

    class Callback(BaseHTTPRequestHandler):
        def do_GET(self):
            parts = urllib.parse.urlparse(self.path)
            query = urllib.parse.parse_qs(parts.query)
            if parts.path == "/" and ("code" in query or "error" in query):
                result.update({k: v[0] for k, v in query.items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"ClaimDeskAi: sign-in received. You can close this tab.")

        def log_message(self, *args):
            pass  # the request line holds the code: never print it

    server = HTTPServer(("127.0.0.1", 0), Callback)
    server.timeout = 1
    redirect = f"http://127.0.0.1:{server.server_port}"
    url = YT_AUTH_URI + "?" + urllib.parse.urlencode({
        "client_id": app["client_id"], "redirect_uri": redirect, "response_type": "code", "scope": YT_SCOPE,
        "access_type": "offline", "prompt": "consent", "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256"})
    _say("Opening the Google sign-in page. If no browser opens, paste this URL into one:")
    _say(url)
    try:
        open_browser(url)
        deadline = time.time() + timeout
        while not result and time.time() < deadline:
            server.handle_request()
    finally:
        server.server_close()
    if "error" in result:
        raise DMError(f"sign-in refused: {result['error']}")
    if "code" not in result:
        raise DMError(f"no sign-in within {timeout} s: run python reels_dm.py yt-login again")
    if not secrets.compare_digest(result.get("state", "").encode("utf-8"), state.encode("utf-8")):
        raise DMError("sign-in state mismatch: run python reels_dm.py yt-login again")
    status, data = _form_post(YT_TOKEN_URI, {
        "code": result["code"], "client_id": app["client_id"], "client_secret": app["client_secret"],
        "redirect_uri": redirect, "grant_type": "authorization_code", "code_verifier": verifier})
    if status != 200 or not data.get("refresh_token"):
        raise DMError(f"token exchange failed: HTTP {status}: {_oauth_error(data)}")
    _save_json(token_path, {"refresh_token": data["refresh_token"], "access_token": data.get("access_token", ""),
                            "expires_at": time.time() + _seconds(data.get("expires_in", 0)),
                            "scope": data.get("scope", YT_SCOPE)})
    _say(f"YouTube token saved to {token_path}")


def _load_yt_ledger():
    return _read_json(YT_LEDGER, YT_LEDGER.name) if YT_LEDGER.exists() else {}


def yt_link(n, video_id):
    if not VIDEO_ID_RE.fullmatch(video_id):
        raise DMError("video id must be the 11-character id from the YouTube URL")
    post = P.work_file(n, "post.md")
    if not post.is_file():
        raise DMError(f"post.md missing for S{n:03d}: run step 4 first ({post})")
    m = FIRST_COMMENT_RE.search(post.read_text(encoding="utf-8"))
    if not m:
        raise DMError(f"no first_comment: line in {post}")
    ledger = _load_yt_ledger()
    if (ledger.get(video_id) or {}).get("comment_id"):
        _say(f"video {video_id} already has its first comment: nothing to do")
        return
    ledger[video_id] = {"short": n, "text": m.group(1).strip(), "comment_id": None}
    _save_json(YT_LEDGER, ledger)
    _say(f"linked S{n:03d} to video {video_id}: the first comment goes up once the video is public")


def yt_once(dry_run=False):
    ledger = _load_yt_ledger()
    pending = [vid for vid, job in ledger.items() if not job.get("comment_id")][:YT_IDS_PER_CALL]
    if not pending:
        return
    if dry_run:
        for vid in pending:
            _say(f"would comment on {vid} once public: {ledger[vid]['text']}")
        return
    auth = {"Authorization": f"Bearer {_yt_access_token()}"}
    status, data = _http("GET", f"{YT_API}/videos?" + urllib.parse.urlencode(
        {"part": "status", "id": ",".join(pending)}), auth, None)
    if status != 200:
        log(f"youtube videos HTTP {status}: {_error_text(data)}")
        return
    public = {item.get("id") for item in data.get("items", [])
              if (item.get("status") or {}).get("privacyStatus") == "public"}
    for vid in pending:
        if vid not in public:
            continue
        if (_load_yt_ledger().get(vid) or {}).get("comment_id"):
            continue  # ledger re-read right before sending
        body = {"snippet": {"videoId": vid, "topLevelComment": {"snippet": {"textOriginal": ledger[vid]["text"]}}}}
        status, data = _http("POST", f"{YT_API}/commentThreads?part=snippet",
                             dict(auth, **{"Content-Type": "application/json"}), json.dumps(body).encode("utf-8"))
        log(f"youtube comment HTTP {status} video {vid}")
        if status == 200:
            comment_id = str(data.get("id") or "posted")
            log(f"youtube comment posted video {vid} comment {comment_id}")
            _say(f"first comment posted on {vid} (comment {comment_id}): pin it by hand in YouTube Studio")
            fresh = _load_yt_ledger()  # re-read: keep links added by another run meanwhile
            fresh.setdefault(vid, ledger[vid])["comment_id"] = comment_id
            try:
                _save_json(YT_LEDGER, fresh)
            except OSError as e:
                raise DMError(f"comment {comment_id} posted on {vid} but {YT_LEDGER.name} was not saved "
                              f"({e.strerror}): set comment_id for {vid} in it by hand before the next run") from e
            try:  # read-back: log only, a failed read never raises or blocks the run
                r_status, r_data = _http("GET", f"{YT_API}/commentThreads?" + urllib.parse.urlencode(
                    {"part": "snippet", "videoId": vid, "maxResults": 100}), auth, None)
                log(f"youtube read-back HTTP {r_status} video {vid}")
                found = any(str(t.get("id")) == comment_id for t in (r_data.get("items") or []))
                if r_status == 200 and found:
                    _say(f"verified: first comment {comment_id} is live on {vid}")
                else:
                    _say(f"WARN: first comment {comment_id} not found on {vid} (read-back HTTP {r_status})")
            except Exception as e:  # noqa: BLE001 - the read-back is advisory only
                _say(f"WARN: first comment read-back failed on {vid}: {type(e).__name__}")
        else:
            log(f"youtube comment failed video {vid}: {_error_text(data)}")


def yt_doctor():
    try:
        _, token_path = _yt_client()
    except DMError as e:
        _say(f"WARN: YouTube first comment off: {e}")
        return
    if token_path.is_file():
        _say("youtube: token file present")
    else:
        _say("WARN: no YouTube token: run python reels_dm.py yt-login")
    try:
        waiting = sum(1 for job in _load_yt_ledger().values() if not job.get("comment_id"))
    except DMError as e:
        _say(f"WARN: {e}")
        return
    _say(f"youtube links waiting for public: {waiting}")


def doctor():
    yt_doctor()
    tt_doctor()
    if not RULES.exists():
        _say(f"WARN: {RULES.name} missing at {RULES}: 0 rules, nothing will be sent")
    cfg = load_config()
    me = "me" if ig_host(cfg["token"]) == P.IG_HOST else cfg["account_id"]  # Facebook Login has no IG /me
    status, data = api(cfg, "GET", me, params={"fields": "id,username"})
    if status != 200 or "username" not in data:
        raise DMError(f"account check failed: HTTP {status}: {_error_text(data)}")
    _say(f"account reachable: @{data['username']}")
    expires = str(cfg.get("token_expires", "")).strip()
    if expires:
        _say(f"token days left: {_days_left(expires)}")
    else:
        _say(f"token days left: unknown, set token_expires in {CONFIG.name}")
    _say(f"rules: {len(_load_rules())}")
    try:
        waiting = sum(1 for job in _load_ig_ledger().values() if not job.get("comment_id"))
        _say(f"instagram first comments waiting: {waiting}")
    except DMError as e:
        _say(f"WARN: {e}")


def run_once(dry_run=False):
    try:
        yt_once(dry_run=dry_run)  # own try: a YouTube problem never blocks the Instagram pass
    except DMError as e:
        log(f"youtube: {e}")
        _say(f"youtube: {e}")
    try:
        ig_once(dry_run=dry_run)  # own try: a first-comment problem never blocks the DM pass
    except RateLimited as e:
        log(f"{e}; stopping run")
    except DMError as e:
        log(f"instagram first comment: {e}")
        _say(f"instagram first comment: {e}")
    cfg = load_config()
    rules = _load_rules()
    sent = load_sent()
    cutoff = datetime.now(timezone.utc) - timedelta(days=P.DM_WINDOW_DAYS)
    try:
        for media_id, rule in rules.items():
            for comment in _comments(cfg, media_id):
                cid = str(comment.get("id", ""))
                if not word_match(str(comment.get("text", "")), rule["keyword"]):
                    continue
                log(f"read comment {cid} media {media_id}")
                if cid in sent["comments"]:
                    continue
                when = _parse_ts(comment.get("timestamp", ""))
                if when is None or when < cutoff:
                    continue
                username = comment.get("username")
                person = f"{media_id}|{username}" if username else None
                if person and person in sent["people"]:
                    continue
                msg = rule["message"] + SENT_SUFFIX
                if dry_run:
                    _say(f"would send to comment {cid}: {msg}")
                    continue
                now = datetime.now(timezone.utc)
                if _sent_last_hour(sent, now) >= P.DM_MAX_PER_HOUR:
                    raise RateLimited(f"DM_MAX_PER_HOUR {P.DM_MAX_PER_HOUR} reached")
                status, data = api(cfg, "POST", f"{cfg['account_id']}/messages",
                                   body={"recipient": {"comment_id": cid}, "message": {"text": msg}})
                log(f"reply HTTP {status} comment {cid}")
                if status == 200:
                    sent["comments"].append(cid)
                    sent["times"].append(now.strftime(TS_FORMAT))
                    if person:
                        sent["people"].append(person)
                    save_sent(sent)
                elif _is_rate_limit(status, data):
                    raise RateLimited(f"rate limit HTTP {status} on comment {cid}: {_error_text(data)}")
                else:
                    log(f"reply failed comment {cid}: {_error_text(data)}")
    except RateLimited as e:
        log(f"{e}; stopping run")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Auto-DM Instagram commenters who use a rule keyword; post the first comments (YT, IG).")
    parser.add_argument("--once", action="store_true", help="run one pass over the rules and the first-comment queues")
    parser.add_argument("--dry-run", action="store_true", help="with --once: print what would be sent, send nothing")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("doctor", help="check the token and the account")
    sub.add_parser("yt-login", help="one-time Google sign-in for the YouTube first comment (opens a browser)")
    link_p = sub.add_parser("link", help="link a short to its video: link yt <n> <video id> | link ig <n> <media id> | link tiktok <n>")
    link_p.add_argument("platform", choices=("yt", "ig", "tiktok"))
    link_p.add_argument("n", type=int)
    link_p.add_argument("video_id", nargs="?", help="YouTube video id or Instagram media id (not needed for tiktok)")
    args = parser.parse_args(argv)
    if args.dry_run and not args.once:
        parser.error("--dry-run needs --once")
    try:
        if args.command == "doctor":
            doctor()
        elif args.command == "yt-login":
            yt_login()
        elif args.command == "link":
            if args.platform == "yt":
                if not args.video_id:
                    parser.error("link yt needs the 11-character video id")
                yt_link(args.n, args.video_id)
            elif args.platform == "ig":
                if not args.video_id:
                    parser.error("link ig needs the numeric media id of the published reel")
                ig_link(args.n, args.video_id)
            else:
                if args.video_id:
                    parser.error("link tiktok takes no id: TikTok has no comment API")
                tt_link(args.n)
        elif args.once:
            run_once(dry_run=args.dry_run)
        else:
            parser.print_help()
            return 1
    except DMError as e:
        _say(f"error: {e}")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
