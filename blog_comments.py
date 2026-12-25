#!/usr/bin/env python3
"""Comments left directly on the blog.

A small WSGI app that only runs when someone logs in, posts, or moderates.
Reading comments doesn't touch it: every change regenerates a static json file
per post, which nginx serves and snippets/comment_script.js displays.

Standard library only, so there's nothing to keep up to date.

Everything lives in one state directory.  It runs as its own user, with the
directory setgid to a group that can read everything, for backups:

  config.json          settings, see load_config
  secret               signs cookies and unsubscribe links; made on first run
  posts/SLUG.jsonl     comments, one per line, oldest first; the truth
  public/SLUG.json     generated from posts/; the only thing nginx can serve
  users/UID.json       one per person who has logged in
  held/UID.json        a new person's first comment, waiting for review
  banned/UID.json      the same, for someone banned while it was waiting
  review_emailed       when we last emailed about comments to review; removed
                       once some have been reviewed
  readonly             if this exists nobody can log in or comment

Usage:
  /etc/systemd/system/uwsgi-blog-comments.service runs this in uwsgi, with
  BLOG_COMMENTS_DIR set, and nginx.conf sends it /comments/ and the admin site.
  See blog_comments_setup.md
  BLOG_COMMENTS_DIR=... blog_comments.py daily       # from cron
  BLOG_COMMENTS_DIR=... blog_comments.py regenerate  # rebuild public/
"""

import base64
import contextlib
import fcntl
import hashlib
import hmac
import html
import http.cookies
import json
import os
import re
import secrets
import smtplib
import sys
import time
import traceback
import urllib.parse
import urllib.request
from email.message import EmailMessage

MAX_TEXT = 10000
MAX_NAME = 60
MAX_BODY = 100000
MAX_HELD = 500
HELD_DAYS = 30
MAX_POSTS_PER_DAY = 30
MAX_EDITS_PER_DAY = 50
MAX_REPLY_EMAILS_PER_DAY = 20
MIN_SECONDS_TO_WRITE = 3
REVIEW_EMAIL_SECONDS = 3 * 60 * 60
SESSION_DAYS = 180
ADMIN_SESSION_DAYS = 30
DAY = 24 * 60 * 60

GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"

SLUG_RE = re.compile(r"[a-zA-Z0-9_.-]{1,200}\Z")
PARENT_ID_RE = re.compile(r"[\w.:/@=-]{1,200}\Z")
ID_RE = re.compile(r"[a-f0-9]{1,64}\Z")
ADMIN_PATH_RE = re.compile(
    r"/(review|recent|banned|moderate\?post=[a-zA-Z0-9_.-]+&id=[a-f0-9]+)?\Z")


class UserError(Exception):
    """Something to tell the user about, as opposed to a bug."""
    def __init__(self, message, status="400 Bad Request"):
        Exception.__init__(self, message)
        self.status = status


# --- storage ---------------------------------------------------------------

def state_path(*parts):
    return os.path.join(os.environ["BLOG_COMMENTS_DIR"], *parts)


def read_json(path, default=None):
    try:
        with open(path) as inf:
            return json.load(inf)
    except FileNotFoundError:
        return default


def write_file(path, contents, mode=0o640):
    """Replace path atomically, so a full disk can't leave half a file."""
    tmp = "%s.%s.tmp" % (path, secrets.token_hex(4))
    try:
        with open(tmp, "w", opener=lambda p, f: os.open(p, f, mode)) as outf:
            outf.write(contents)
            outf.flush()
            os.fsync(outf.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise


def write_json(path, value, mode=0o640):
    write_file(path, json.dumps(value) + "\n", mode)


@contextlib.contextmanager
def lock():
    """Hold this for any read-modify-write.  Not reentrant."""
    with open(state_path("lock"), "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def load_config():
    """config.json has:

    site: "https://www.jefftk.com", without a trailing slash
    admin_site: the same, for the domain that's only for moderating.  It's
      separate so that a page on site running a script it shouldn't can't
      moderate, even if we're logged in.
    posts_file: written by makerss.py; {slug: {title, services}}
    admin_email: whoever logs in to google with this can moderate
    admin_name: display name nobody else can use
    mail_from: address to send mail from
    reply_to: where it goes if people reply to that mail
    google_client_id, google_client_secret: from the google cloud console
    """
    return read_json(state_path("config.json"))


def secret():
    path = state_path("secret")
    if not os.path.exists(path):
        write_file(path, secrets.token_hex(32))
    with open(path) as inf:
        return inf.read().strip().encode()


def make_directories():
    for name in ["posts", "public", "users", "held", "banned"]:
        os.makedirs(state_path(name), exist_ok=True)


def append_comment(slug, comment):
    """Add to a post's file, leaving it as it was if that fails."""
    with open(state_path("posts", slug + ".jsonl"), "ab") as f:
        size = f.seek(0, os.SEEK_END)
        try:
            f.write(json.dumps(comment).encode() + b"\n")
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            os.ftruncate(f.fileno(), size)
            raise


def read_comments(slug):
    """Returns {id: comment}, oldest first."""
    try:
        with open(state_path("posts", slug + ".jsonl")) as inf:
            return {c["id"]: c for c in map(json.loads, inf)}
    except FileNotFoundError:
        return {}


def write_comments(slug, comments):
    write_file(state_path("posts", slug + ".jsonl"), "".join(
        json.dumps(comment) + "\n" for comment in comments.values()))


def delete_comment(slug, comment_id):
    """Really forget what it said and who said it.  All that's left is where
    it was, so replies stay in the right place.  Caller holds the lock."""
    comments = read_comments(slug)
    old = comments[comment_id]
    comments[comment_id] = {
        "id": old["id"], "uid": "", "name": "", "ts": old["ts"],
        "parent": old["parent"] and dict(old["parent"], excerpt=""),
        "text": "", "deleted": True}
    write_comments(slug, comments)


def all_slugs():
    return [leaf.removesuffix(".jsonl")
            for leaf in os.listdir(state_path("posts"))]


def load_user(uid):
    if not uid or not ID_RE.match(uid):
        return None
    return read_json(state_path("users", uid + ".json"))


def save_user(user):
    write_json(state_path("users", user["id"] + ".json"), user)


def load_held():
    held = []
    for leaf in sorted(os.listdir(state_path("held"))):
        if leaf.endswith(".json"):
            comment = read_json(state_path("held", leaf))
            if comment:
                held.append(comment)
    return held


def drop_held(uid):
    with contextlib.suppress(FileNotFoundError):
        os.remove(state_path("held", uid + ".json"))


# --- turning comments into html --------------------------------------------

def text_to_html(text):
    """Comments are plain text; the only markup is paragraphs and links."""
    def paragraph(chunk):
        # Splitting on a group means the odd entries are the urls.
        parts = re.split(r"(https?://[^\s<>\"]*[^\s<>\".,!?;:)'])", chunk)
        return "".join(
            '<a href="%s" rel="nofollow ugc">%s</a>' % (
                html.escape(part), html.escape(part))
            if i % 2 else html.escape(part).replace("\n", "<br>")
            for i, part in enumerate(parts))

    return "".join("<p>%s</p>" % paragraph(chunk.strip("\n"))
                   for chunk in re.split(r"\n\s*\n", text) if chunk.strip())


def html_to_text(comment_html):
    return html.unescape(re.sub(r"<[^>]*>", " ", comment_html))


def excerpt(text, length=200):
    text = " ".join(text.split())
    return text if len(text) <= length else text[:length].rstrip() + "..."


def shown_name(comment):
    """What everyone but the admin sees."""
    if comment.get("first_name_only"):
        return comment["name"].split()[0]
    return comment["name"]


def regenerate(slug):
    """Rebuild the public json for a post.  Never include emails here, or full
    names for people who only want to show their first, or anything that says
    which comments are by the same person."""
    comments = read_comments(slug)
    for uid in {comment["uid"] for comment in comments.values()}:
        user = load_user(uid)
        if user and user["status"] == "banned":
            for comment in comments.values():
                if comment["uid"] == uid:
                    comment["deleted"] = True  # only in what we show

    config = load_config()
    out = []
    for comment in comments.values():
        # Deleted comments stay, blanked, so that replies to them can stay in
        # the right place.  The browser hides the ones without replies.
        deleted = comment.get("deleted", False)
        parent = comment["parent"]
        out.append({
            "id": comment["id"],
            "parent": parent and {
                k: v for k, v in parent.items() if k != "excerpt"},
            "ts": comment["ts"],
            "edited": not deleted and comment.get("edited", False),
            "deleted": deleted,
            "name": "[deleted]" if deleted else shown_name(comment),
            "author": not deleted and comment["name"] == config["admin_name"],
            "html": "" if deleted else text_to_html(comment["text"])})
    write_json(state_path("public", slug + ".json"), out, mode=0o644)


# --- signing ---------------------------------------------------------------

def sign(purpose, value):
    mac = hmac.new(secret(), ("%s:%s" % (purpose, value)).encode(),
                   hashlib.sha256)
    return mac.hexdigest()


def signed(purpose, value, seconds):
    value = "%s|%s" % (int(time.time() + seconds), value)
    return "%s|%s" % (sign(purpose, value), value)


def unsigned(purpose, signed_value):
    """Returns what was passed to signed(), or None if forged or expired."""
    mac, _, value = (signed_value or "").partition("|")
    if not hmac.compare_digest(mac.encode(), sign(purpose, value).encode()):
        return None
    expires, _, value = value.partition("|")
    return value if int(expires) > time.time() else None


# --- email -----------------------------------------------------------------

def deliver(message):
    # Postfix queues and retries, so handing it over is enough.  Not using the
    # sendmail command because it doesn't work with NoNewPrivileges.
    with smtplib.SMTP("127.0.0.1", 25, timeout=20) as smtp:
        smtp.send_message(message)


def send_mail(config, to, subject, body, unsubscribe=None):
    """Problems sending are logged, never raised: the comment is saved."""
    try:
        message = EmailMessage()
        message["From"] = "%s's blog <%s>" % (
            config["admin_name"], config["mail_from"])
        message["To"] = to
        message["Reply-To"] = config["reply_to"]
        message["Subject"] = " ".join(subject.split())
        message["Auto-Submitted"] = "auto-generated"
        if unsubscribe:
            message["List-Unsubscribe"] = "<%s>" % unsubscribe
            message["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
        message.set_content(body)
        deliver(message)
    except Exception:
        traceback.print_exc()


def is_admin(config, user):
    return bool(user) and user["email"].lower() == (
        config["admin_email"].lower())


def under_daily_limit(user, key, limit):
    """Counts this use if it's allowed.  Caller holds the lock."""
    today = int(time.time() // DAY)
    day, count = user.get(key, [0, 0])
    if day != today:
        count = 0
    if count >= limit:
        return False
    user[key] = [today, count + 1]
    save_user(user)
    return True


def unsubscribe_url(config, uid, comment_id=""):
    """For replies to one comment, or to all of them if none is given."""
    query = {"u": uid}
    if comment_id:
        query["c"] = comment_id
    query["s"] = sign("unsubscribe", "%s:%s" % (uid, comment_id))
    return "%s/comments/unsubscribe?%s" % (
        config["site"], urllib.parse.urlencode(query))


def comment_url(config, slug, comment_id):
    return "%s/p/%s#jt-%s" % (config["site"], slug, comment_id)


def notify(config, slug, comment, admin_knows=False):
    """Tell the people who should hear about a newly published comment."""
    title = post_info(config, slug)["title"]
    link = comment_url(config, slug, comment["id"])
    author = load_user(comment["uid"])

    if not admin_knows and not is_admin(config, author):
        send_mail(
            config, config["admin_email"],
            "Comment from %s on %s" % (comment["name"], title),
            "%s\n\n-- \n%s\n" % (comment["text"], link))

    parent = comment["parent"]
    if not parent or parent["service"] != "jt":
        return  # we have no way to reach people on other services
    original = read_comments(slug).get(parent["id"])
    if (not original or original.get("deleted")
            or original["uid"] == comment["uid"]):
        return
    with lock():
        recipient = load_user(original["uid"])
        if (not recipient or not recipient["notify"]
                or original["id"] in recipient.get("muted", [])
                or recipient["status"] != "approved"
                or is_admin(config, recipient)
                or not under_daily_limit(recipient, "emailed",
                                         MAX_REPLY_EMAILS_PER_DAY)):
            return
    quoted = "\n".join(
        ("> " + line).rstrip() for line in comment["text"].split("\n"))
    unsubscribe_one = unsubscribe_url(config, recipient["id"], original["id"])
    unsubscribe_all = unsubscribe_url(config, recipient["id"])
    send_mail(
        config, recipient["email"],
        "%s replied to your comment on %s" % (shown_name(comment), title),
        "%s replied to your comment on \"%s\":\n\n%s\n\n"
        "To see it or reply: %s\n\n-- \n"
        "To stop getting replies for this comment: %s\n\n"
        "To stop getting replies for all comments: %s\n" % (
            shown_name(comment), title, quoted, link, unsubscribe_one,
            unsubscribe_all),
        unsubscribe=unsubscribe_all)


# --- posts and parents -----------------------------------------------------

def post_info(config, slug):
    if not isinstance(slug, str) or not SLUG_RE.match(slug):
        raise UserError("No such post.")
    info = read_json(config["posts_file"], {}).get(slug)
    if not info:
        raise UserError("No such post.")
    return info


def fetch_comments(config, kind, service, token):
    url = "%s/wsgi/%s/%s/%s" % (
        config["site"], kind, service, urllib.parse.quote(token))
    with urllib.request.urlopen(url, timeout=15) as response:
        return json.load(response)


def find_in_tree(comments, comment_id):
    for comment in comments:
        if str(comment[2]) == comment_id:
            return comment
        if len(comment) > 5:
            found = find_in_tree(comment[5], comment_id)
            if found:
                return found
    return None


def resolve_parent(config, slug, info, parent):
    """Look up what's being replied to ourselves, instead of trusting the
    browser to tell us who said what.  For other services keep enough of it
    that the reply still makes sense if the original goes away.

    It might already have gone away, while they were writing.  They've put in
    the work, so take it anyway.  The page doesn't offer to start replies to
    deleted comments."""
    if parent is None:
        return None
    service, parent_id = str(parent.get("service")), str(parent.get("id"))

    if service == "jt":
        original = read_comments(slug).get(parent_id)
        if original:
            return {"service": "jt", "id": parent_id}

    for post_service, token in info["services"]:
        if service != post_service:
            continue
        # They were just looking at it, so it should be in the cache.
        for kind in ["json-comments-cached", "json-comments"]:
            try:
                original = find_in_tree(
                    fetch_comments(config, kind, service, token), parent_id)
            except (OSError, ValueError):
                original = None
            if original:
                return {"service": service, "id": parent_id,
                        "name": html.unescape(original[0]),
                        "link": html.unescape(original[1]),
                        "excerpt": excerpt(html_to_text(original[3]))}

        # Either it's gone or the service is down.  If it comes back the page
        # will put this under it.
        if PARENT_ID_RE.match(parent_id):
            return {"service": service, "id": parent_id,
                    "name": "a comment that's no longer there",
                    "link": "", "excerpt": ""}

    raise UserError("Couldn't find the comment you're replying to.")


# --- requests --------------------------------------------------------------

class Request:
    def __init__(self, environ):
        self.config = load_config()
        # nginx sets this from its own config, not from what the browser sent.
        self.on_admin_site = environ["SERVER_NAME"] == urllib.parse.urlsplit(
            self.config["admin_site"]).hostname
        self.site = self.config[
            "admin_site" if self.on_admin_site else "site"]
        self.method = environ["REQUEST_METHOD"]
        self.path = environ["PATH_INFO"]
        self.query = dict(urllib.parse.parse_qsl(
            environ.get("QUERY_STRING", "")))
        self.origin = environ.get("HTTP_ORIGIN")
        self.content_type = environ.get("CONTENT_TYPE", "").split(";")[0]
        self.body = b""
        if self.method == "POST":
            length = int(environ.get("CONTENT_LENGTH") or 0)
            if length > MAX_BODY:
                raise UserError("That's too long.")
            self.body = environ["wsgi.input"].read(length)
        self.cookies = {}
        # Parse by hand: SimpleCookie gives up on everything if any cookie,
        # including ones that aren't ours, is unusual.
        for part in environ.get("HTTP_COOKIE", "").split(";"):
            k, _, v = part.strip().partition("=")
            self.cookies.setdefault(k, urllib.parse.unquote(v))
        self.user = load_user(self.unsigned_cookie("session"))

    def check_origin(self):
        """Other sites can't post here using our visitors' cookies."""
        if self.origin != self.site:
            raise UserError("Wrong origin.", "403 Forbidden")

    def json(self):
        # Html forms can't send this type, so this also helps with csrf.
        if self.content_type != "application/json":
            raise UserError("Expected json.")
        try:
            value = json.loads(self.body)
        except ValueError:
            raise UserError("Bad json.")
        if not isinstance(value, dict):
            raise UserError("Bad json.")
        return value

    def form(self):
        return urllib.parse.parse_qs(self.body.decode("utf-8", "replace"))

    def require_user(self):
        if not self.user:
            raise UserError("Please log in.", "401 Unauthorized")
        return self.user

    def require_admin(self):
        if not self.on_admin_site or not is_admin(self.config, self.user):
            raise UserError("Not allowed.", "403 Forbidden")

    def cookie_name(self, name):
        if not self.on_admin_site:
            return "jt_" + name
        # Browsers don't let other domains set __Host- cookies for us.
        return ("__Host-" if self.site.startswith("https:") else "") + (
            "jt_admin_" + name)

    def signed_cookie(self, name, value, seconds):
        """The two sites' cookies aren't interchangeable."""
        return self.cookie(
            name, signed(self.cookie_name(name), value, seconds), seconds)

    def unsigned_cookie(self, name):
        name = self.cookie_name(name)
        return unsigned(name, self.cookies.get(name))

    def cookie(self, name, value, seconds, path="/comments",
               http_only=True):
        name = self.cookie_name(name)
        if self.on_admin_site:
            path = "/"  # needed for __Host-
        c = http.cookies.SimpleCookie()
        # Escape everything, or SimpleCookie adds quotes that we don't expect.
        c[name] = urllib.parse.quote(value, safe="")
        c[name]["path"] = path
        c[name]["max-age"] = int(seconds)
        c[name]["samesite"] = "Lax"
        c[name]["httponly"] = http_only
        c[name]["secure"] = self.site.startswith("https:")
        return ("Set-Cookie", c[name].OutputString())


class Response:
    def __init__(self, body="", status="200 OK",
                 content_type="text/html; charset=utf-8", headers=()):
        self.body = body.encode("utf-8")
        self.status = status
        self.headers = [
            ("Content-Type", content_type),
            ("Cache-Control", "no-store"),
            ("X-Content-Type-Options", "nosniff"),
            # Not no-referrer: then forms would send "Origin: null".
            ("Referrer-Policy", "same-origin"),
            ("Content-Security-Policy",
             "default-src 'none'; style-src 'unsafe-inline'; "
             "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"),
            *headers]


def json_response(value, status="200 OK", headers=()):
    return Response(json.dumps(value), status, "application/json", headers)


def redirect(url, headers=()):
    return Response("", "303 See Other", headers=[("Location", url), *headers])


def page(title, body, status="200 OK", headers=()):
    """body is html."""
    return Response("""<!DOCTYPE html>
<html lang=en><meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1">
<title>%s</title>
<style>
body { max-width: 550px; margin: 8px }
.held { border-top: 1px solid black; padding: 0.5em 0;
        overflow-wrap: break-word }
.context { color: #555; font-size: 90%% }
</style>
<h3>%s</h3>
%s
""" % (html.escape(title), html.escape(title), body), status, headers=headers)


# --- logging in ------------------------------------------------------------

def check_open(request):
    if request.on_admin_site:
        return
    if os.path.exists(state_path("readonly")):
        raise UserError("Commenting is turned off right now.",
                        "503 Service Unavailable")


def b64url(data):
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def admin_only(handler):
    """For pages on the admin site: offers a login if there isn't one."""
    def handle(request):
        if request.method == "GET" and not request.user:
            return redirect(request.site + "/login?" + urllib.parse.urlencode(
                {"to": request.path + (
                    "?" + urllib.parse.urlencode(request.query)
                    if request.query else "")}))
        if request.method == "POST":
            request.check_origin()
        request.require_admin()
        return handler(request)
    return handle


def return_url(request, to):
    """Only ever send people back to one of our own pages.  This is the post's
    slug, or on the admin site the path."""
    if request.on_admin_site:
        if not ADMIN_PATH_RE.match(to):
            raise UserError("No such page.")
        return request.site + to
    post_info(request.config, to)
    return "%s/p/%s" % (request.site, to)


def callback_url(request):
    return request.site + (
        "/callback" if request.on_admin_site else "/comments/callback")


def handle_login(request):
    check_open(request)
    to = request.query.get("to" if request.on_admin_site else "post", "")
    return_url(request, to)  # raises if it's not real
    state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    return redirect(GOOGLE_AUTH + "?" + urllib.parse.urlencode({
        "client_id": request.config["google_client_id"],
        "redirect_uri": callback_url(request),
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "nonce": state,
        "code_challenge": b64url(hashlib.sha256(verifier.encode()).digest()),
        "code_challenge_method": "S256",
        "prompt": "select_account",
    }), [request.signed_cookie(
        "oauth", json.dumps([state, verifier, to]), 600)])


def google_identity(request, code, verifier, nonce):
    """Trade the code for who they are.  We get the token directly from
    google over https, so per the openid spec we don't need to check its
    signature."""
    config = request.config
    with urllib.request.urlopen(GOOGLE_TOKEN, urllib.parse.urlencode({
            "code": code,
            "client_id": config["google_client_id"],
            "client_secret": config["google_client_secret"],
            "redirect_uri": callback_url(request),
            "grant_type": "authorization_code",
            "code_verifier": verifier}).encode(), timeout=15) as response:
        payload = json.load(response)["id_token"].split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(
        payload + "=" * (-len(payload) % 4)))
    if (claims["aud"] != config["google_client_id"]
            or claims["iss"] not in ["https://accounts.google.com",
                                     "accounts.google.com"]
            or claims["exp"] < time.time()
            or claims.get("nonce") != nonce
            or claims.get("email_verified") is not True):
        raise UserError("Google login didn't check out.")
    return claims["sub"], claims["email"], claims.get("name", "")


def log_in(request, provider, subject, email, name, to):
    """Find or make the user, and send them back with a session cookie."""
    if request.on_admin_site and not is_admin(
            request.config, {"email": email}):
        raise UserError("Not allowed.", "403 Forbidden")
    uid = hashlib.sha256(
        ("%s:%s" % (provider, subject)).encode()).hexdigest()[:20]
    with lock():
        user = load_user(uid) or {
            "id": uid, "status": "new", "notify": True,
            "created": int(time.time())}
        user["email"] = email
        # Once we've approved someone their name is fixed, so they can't
        # change it to something we wouldn't have approved.
        if user["status"] == "new":
            user["name"] = clean_name(name) or "Anonymous"
        if is_admin(request.config, user):
            user["status"] = "approved"
            user["name"] = request.config["admin_name"]
        save_user(user)
    seconds = DAY * (
        ADMIN_SESSION_DAYS if request.on_admin_site else SESSION_DAYS)
    return redirect(return_url(request, to), [
        request.signed_cookie("session", uid, seconds),
        # So pages know whether it's worth asking us who's logged in.
        request.cookie("commenter", "1", seconds, "/", http_only=False),
        request.cookie("oauth", "", 0)])


def handle_callback(request):
    check_open(request)
    saved = request.unsigned_cookie("oauth")
    if not saved:
        raise UserError("That login took too long; please go back to the "
                        "post and try again.")
    state, verifier, to = json.loads(saved)
    if not hmac.compare_digest(state.encode(),
                               request.query.get("state", "").encode()):
        raise UserError("Login mismatch; please try again.")
    if "code" not in request.query:  # they pressed cancel
        return redirect(return_url(request, to))
    return log_in(request, "google", *google_identity(
        request, request.query["code"], verifier, state), to)


def handle_logout(request):
    request.check_origin()
    return json_response({}, headers=[
        request.cookie("session", "", 0),
        request.cookie("commenter", "", 0, "/", http_only=False)])


def handle_me(request):
    user = request.user
    if not user:
        return json_response({})
    held = read_json(state_path("held", user["id"] + ".json"))
    slug = request.query.get("post", "")
    comments = read_comments(slug) if SLUG_RE.match(slug) else {}
    return json_response({
        "uid": user["id"],
        "name": user["name"],
        # Where to moderate, if they can.
        "admin": is_admin(request.config, user) and (
            request.config["admin_site"]),
        "notify": user["notify"],
        "first_name_only": user.get("first_name_only", False),
        # Which comments on this post are theirs.
        "mine": [c["id"] for c in comments.values() if c["uid"] == user["id"]],
        "approved": user["status"] == "approved",
        "held": held and {"slug": held["slug"],
                          "name": shown_name(held),
                          "ts": held["ts"],
                          "parent": held["parent"] and {
                              "service": held["parent"]["service"],
                              "id": held["parent"]["id"]},
                          "html": text_to_html(held["text"])}})


# --- commenting ------------------------------------------------------------

def clean_name(name):
    name = "".join(c if c.isprintable() else " " for c in str(name))
    return " ".join(name.split())[:MAX_NAME]


def clean_text(text):
    text = str(text).replace("\r\n", "\n").strip()
    text = "".join(c for c in text if c == "\n" or c == "\t" or
                   (c >= " " and not "\ud800" <= c <= "\udfff"))
    if not text:
        raise UserError("Your comment is empty.")
    if len(text) > MAX_TEXT:
        raise UserError("Comments can be at most %s characters; yours is %s."
                        % (MAX_TEXT, len(text)))
    return text


def comparable(name):
    return re.sub(r"[\W_]", "", name.casefold())


def handle_post(request):
    request.check_origin()
    check_open(request)
    config = request.config
    uid = request.require_user()["id"]
    data = request.json()

    # Bots fill in every field, and don't take any time about it.
    if data.get("website") or not isinstance(
            data.get("seconds"), (int, float)) or (
            data["seconds"] < MIN_SECONDS_TO_WRITE):
        raise UserError("That looked automated.  If you're a person, please "
                        "wait a few seconds and try again.")

    slug = data.get("slug")
    info = post_info(config, slug)
    text = clean_text(data.get("text", ""))
    admin = is_admin(config, request.user)
    name = request.user["name"]
    if admin:
        name = config["admin_name"]
    elif comparable(name) == comparable(config["admin_name"]):
        raise UserError("Your Google account has the same name as this "
                        "blog's author, so to avoid confusion it can't "
                        "comment here.")
    parent = data.get("parent")
    if parent is not None and not isinstance(parent, dict):
        raise UserError("Bad parent.")
    parent = resolve_parent(config, slug, info, parent)  # can be slow

    comment = {"id": secrets.token_hex(6), "uid": uid,
               "name": name, "ts": int(time.time()), "parent": parent,
               "text": text,
               "first_name_only": bool(data.get("first_name_only"))}

    with lock():
        user = load_user(uid)
        if user["status"] == "banned":
            raise UserError("You can't comment here.", "403 Forbidden")
        held = user["status"] != "approved"
        held_path = state_path("held", uid + ".json")
        if held and os.path.exists(held_path):
            raise UserError("Your first comment is still waiting for review; "
                            "once it's approved you can post more.")
        if held and len(load_held()) >= MAX_HELD:
            raise UserError("There are too many comments waiting for review "
                            "right now; please try again in a few days.",
                            "503 Service Unavailable")
        user["notify"] = bool(data.get("notify"))
        user["first_name_only"] = comment["first_name_only"]
        if not admin and not under_daily_limit(
                user, "posted", MAX_POSTS_PER_DAY):
            raise UserError("That's a lot of comments for one day; please "
                            "come back tomorrow.", "429 Too Many Requests")
        save_user(user)
        if held:
            write_json(held_path, dict(comment, slug=slug))
        else:
            append_comment(slug, comment)
            regenerate(slug)

    if held:
        send_review_email(config)
    else:
        notify(config, slug, comment)
    return json_response({"status": "held" if held else "published",
                          "id": comment["id"]})


def handle_edit(request):
    """Change your own published comment.  Like deleting, this doesn't keep
    what it used to say."""
    request.check_origin()
    check_open(request)
    config = request.config
    uid = request.require_user()["id"]
    data = request.json()
    slug = data.get("slug")
    title = post_info(config, slug)["title"]
    text = clean_text(data.get("text", ""))
    with lock():
        user = load_user(uid)
        if user["status"] != "approved":
            raise UserError("You can't comment here.", "403 Forbidden")
        comments = read_comments(slug)
        comment = comments.get(data.get("id"))
        if not comment or comment.get("deleted"):
            raise UserError("No such comment.")
        if comment["uid"] != uid:
            raise UserError("Not allowed.", "403 Forbidden")
        was_first = comment.get("first_name_only", False)
        first = bool(data.get("first_name_only", was_first))
        new_text = text_to_html(text) != text_to_html(comment["text"])
        if first == was_first and not new_text:
            return json_response({})
        admin = is_admin(config, user)
        if not admin and not under_daily_limit(
                user, "edited", MAX_EDITS_PER_DAY):
            raise UserError("That's a lot of edits for one day; please "
                            "come back tomorrow.", "429 Too Many Requests")
        if first != was_first:
            comment["first_name_only"] = first
            user["first_name_only"] = first
            save_user(user)
        if new_text:
            comment["text"] = text
            comment["edited"] = True
        write_comments(slug, comments)
        regenerate(slug)
    if new_text and not admin:
        # Otherwise something harmless could quietly turn into spam.
        send_mail(
            config, config["admin_email"],
            "Edited comment from %s on %s" % (comment["name"], title),
            "%s\n\n-- \n%s\n" % (
                text, comment_url(config, slug, comment["id"])))
    return json_response({})


def handle_delete(request):
    request.check_origin()
    user = request.require_user()
    data = request.json()
    slug = data.get("slug")
    post_info(request.config, slug)
    with lock():
        comment = read_comments(slug).get(data.get("id"))
        if not comment or comment.get("deleted"):
            raise UserError("No such comment.")
        if comment["uid"] != user["id"]:
            raise UserError("Not allowed.", "403 Forbidden")
        delete_comment(slug, comment["id"])
        regenerate(slug)
    return json_response({})


# --- moderation ------------------------------------------------------------

def ban_user(user):
    """Hides everything they've posted, but keeps it so we can look back at
    why, or change our minds.  Caller holds the lock."""
    user["before_ban"] = user["status"]
    user["banned_at"] = int(time.time())
    user["status"] = "banned"
    save_user(user)
    with contextlib.suppress(FileNotFoundError):
        os.replace(state_path("held", user["id"] + ".json"),
                   state_path("banned", user["id"] + ".json"))
    regenerate_posts_by(user)


def unban_user(user):
    """Puts everything back how it was.  Caller holds the lock."""
    user["status"] = user.pop("before_ban")
    del user["banned_at"]
    save_user(user)
    path = state_path("banned", user["id"] + ".json")
    held = read_json(path)
    if held:
        held["ts"] = int(time.time())  # a full HELD_DAYS to review it again
        write_json(state_path("held", user["id"] + ".json"), held)
        os.remove(path)
    regenerate_posts_by(user)


def comments_by(uid):
    """Returns [(slug, comment)] for what they've published, hidden or not."""
    return [(slug, comment)
            for slug in all_slugs()
            for comment in read_comments(slug).values()
            if comment["uid"] == uid]


def regenerate_posts_by(user):
    for slug in {slug for slug, _ in comments_by(user["id"])}:
        regenerate(slug)


def to_site(request):
    """For www.jefftk.com/comments, which is easier to remember."""
    return redirect(request.config["admin_site"] + "/")


@admin_only
def handle_moderate(request):
    """Linked from each published comment, when we're logged in there."""
    post = request.method == "POST"
    data = {k: v[0] for k, v in request.form().items()} if post else (
        request.query)
    slug = data.get("post")
    post_info(request.config, slug)
    back = '<p><a href="%s">Back to the post</a>' % html.escape(
        "%s/p/%s#comments" % (request.config["site"], slug))
    with lock():
        comment = read_comments(slug).get(data.get("id"))
        user = comment and load_user(comment["uid"])
        if not user or user["status"] == "banned":
            return page("Already gone", back)
        can_ban = not is_admin(request.config, user)
        if post and data.get("action") == "delete":
            delete_comment(slug, comment["id"])
            regenerate(slug)
            return page("Deleted", back)
        if post and data.get("action") == "ban" and can_ban:
            ban_user(user)
            return page("Banned", back)
    return page("Moderate", """
<form method=post action="/moderate" class=held>
<b>%s</b> (%s)
%s
<input type=hidden name=post value="%s">
<input type=hidden name=id value="%s">
<p><button name=action value=delete>Delete this comment</button>
%s</form>%s""" % (
        html.escape(comment["name"]), html.escape(user["email"]),
        text_to_html(comment["text"]), html.escape(slug),
        html.escape(comment["id"]),
        "<p><button name=action value=ban>Ban them, and hide all their "
        "comments</button>" if can_ban else "", back))


@admin_only
def handle_index(request):
    banned = sum(load_user(leaf.removesuffix(".json"))["status"] == "banned"
                 for leaf in os.listdir(state_path("users"))
                 if leaf.endswith(".json"))
    return page("Comments", """
<p><a href="/review">Comments to review</a> (%s)
<p><a href="/recent">Recent comments</a>
<p><a href="/banned">Banned people</a> (%s)""" % (
        len(load_held()), banned))


def post_link(config, slug):
    # The full url, because posts aren't on the admin site.
    return '<a href="%s">%s</a>' % (
        html.escape("%s/p/%s" % (config["site"], slug)), html.escape(slug))


@admin_only
def handle_recent(request):
    """Every published comment, newest first."""
    config = request.config
    comments = [(slug, comment) for slug in all_slugs()
                for comment in read_comments(slug).values()
                if not comment.get("deleted")]
    comments.sort(key=lambda x: x[1]["ts"], reverse=True)
    users = {uid: load_user(uid) for uid in {c["uid"] for _, c in comments}}
    posts = read_json(config["posts_file"], {})
    out = []
    for slug, comment in comments:
        user = users[comment["uid"]]
        out.append("""<div class=held>
<div class=context>%s: <a href="%s">%s on %s</a>%s</div>
%s</div>""" % (
            time.strftime("%Y-%m-%d", time.gmtime(comment["ts"])),
            html.escape(comment_url(config, slug, comment["id"])),
            html.escape(comment["name"]),
            html.escape(posts.get(slug, {}).get("title", slug)),
            " (hidden: banned)" if user and user["status"] == "banned"
            else "",
            html.escape(excerpt(comment["text"]))))
    return page("Recent comments", "\n".join(out) or "<p>None yet.")


@admin_only
def handle_banned(request):
    """Who's banned and what they wrote, with a way to unban them."""
    if request.method == "POST":
        with lock():
            user = load_user(request.form().get("uid", [""])[0])
            if user and user["status"] == "banned":
                unban_user(user)
        return redirect(request.site + "/banned")

    users = [load_user(leaf.removesuffix(".json"))
             for leaf in os.listdir(state_path("users"))
             if leaf.endswith(".json")]
    banned = sorted((u for u in users if u and u["status"] == "banned"),
                    key=lambda u: -u["banned_at"])
    published = {u["id"]: [] for u in banned}
    for slug in all_slugs() if banned else []:
        for comment in read_comments(slug).values():
            if comment["uid"] in published:
                published[comment["uid"]].append(dict(comment, slug=slug))

    out = []
    for user in banned:
        held = read_json(state_path("banned", user["id"] + ".json"))
        comments = "".join(
            """<div class=context>%s on %s%s</div>%s"""
            % (time.strftime("%Y-%m-%d", time.gmtime(c["ts"])),
               post_link(request.config, c["slug"]), note,
               text_to_html(c["text"]))
            for note, group in [(", never published", [held] if held else []),
                                ("", published[user["id"]])]
            for c in group)
        out.append("""<form method=post action="/banned" class=held>
<b>%s</b> (%s), banned %s
<input type=hidden name=uid value="%s"> <button>Unban</button>
%s</form>""" % (html.escape(user["name"]), html.escape(user["email"]),
                time.strftime("%Y-%m-%d", time.gmtime(user["banned_at"])),
                html.escape(user["id"]), comments))
    return page("Banned (%s)" % len(out), "\n".join(out) or "<p>Nobody.")


def review_order(comment):
    # Links are usually the point of spam, so look at those last.
    return ("http" in comment["text"].lower() or "www." in
            comment["text"].lower(), comment["ts"])


def send_review_email(config):
    """List what's waiting, unless we did that recently and they haven't
    looked at any of it since."""
    path = state_path("review_emailed")
    with lock():
        held = load_held()
        if not held or (
                time.time() - read_json(path, 0) < REVIEW_EMAIL_SECONDS):
            return
        write_json(path, int(time.time()))
    send_mail(
        config, config["admin_email"],
        "%s comment%s waiting for review" % (
            len(held), "" if len(held) == 1 else "s"),
        "%s/review\n\n%s\n" % (config["admin_site"], "\n".join(
            "%s: %s" % (c["name"], excerpt(c["text"], 100))
            for c in sorted(held, key=review_order)[:20])))


# Only show the buttons that make sense for what's checked.  The first one is
# what pressing enter does, even when it's hidden, so it needs to be harmless.
REVIEW_BUTTONS = """
<style>
form:has([name=ok]:checked) .if-none,
form:not(:has([name=ok]:checked)) :is(.if-some, .if-all),
form:has([name=ok]:not(:checked)) .if-all,
form:not(:has([name=ok]:not(:checked))) .if-some { display: none }
</style>
<p class=if-all><button name=rest value=keep>Approve checked</button>
<p class=if-none><button name=rest value=ban>Ban all</button>
<p class=if-none><button name=rest value=delete>Delete all</button>
<p class=if-some><button name=rest value=ban
  >Approve checked, ban the rest</button>
<p class=if-some><button name=rest value=delete
  >Approve checked, delete the rest</button>
<p class=if-some><button name=rest value=keep
  >Approve checked, decide the rest later</button>"""


@admin_only
def handle_review(request):
    if request.method == "POST":
        return finish_review(request)

    out = []
    for comment in sorted(load_held(), key=review_order):
        user = load_user(comment["uid"]) or {"email": "?"}
        parent = comment["parent"]
        context = "on " + post_link(request.config, comment["slug"])
        if parent and parent["service"] == "jt":
            original = read_comments(comment["slug"])[parent["id"]]
            parent = {"name": original["name"] or "[deleted]",
                      "excerpt": excerpt(original["text"])}
        if parent:
            context += ", replying to %s: %s" % (
                html.escape(parent["name"]), html.escape(parent["excerpt"]))
        key = html.escape("%s:%s" % (comment["uid"], comment["id"]))
        out.append("""<div class=held>
<label><input type=checkbox name=ok value="%s"> <b>%s</b> (%s)</label>
<input type=hidden name=shown value="%s">
<div class=context>%s</div>
%s</div>""" % (key, html.escape(comment["name"]), html.escape(user["email"]),
               key, context, text_to_html(comment["text"])))
    links = ('<p><a href="/recent">Recent comments</a>'
             '<p><a href="/banned">Banned people</a>')
    if not out:
        return page("Comments to review", "<p>Nothing waiting." + links)
    return page("Comments to review (%s)" % len(out), """
<form method=post action="/review">
%s
%s
</form>""" % ("\n".join(out), REVIEW_BUTTONS) + links)


def finish_review(request):
    form = request.form()
    approved, rest = set(form.get("ok", [])), form.get("rest", [""])[0]
    published = []
    reviewed = False
    with lock():
        # Only act on what was on the page, not what's come in since.
        for key in form.get("shown", []):
            uid, _, comment_id = key.partition(":")
            user = load_user(uid)
            held = user and read_json(state_path("held", uid + ".json"))
            if not held or held["id"] != comment_id:
                continue
            if key in approved:
                slug = held.pop("slug")
                user["status"] = "approved"
                save_user(user)
                append_comment(slug, held)
                regenerate(slug)
                published.append((slug, held))
            elif rest == "ban":
                ban_user(user)
                reviewed = True
                continue
            elif rest != "delete":
                continue
            drop_held(uid)
            reviewed = True
        if reviewed:
            with contextlib.suppress(FileNotFoundError):
                os.remove(state_path("review_emailed"))
    for slug, comment in published:
        notify(request.config, slug, comment, admin_knows=True)
    return redirect(request.site + "/review")


def handle_unsubscribe(request):
    """Linked from emails, so this works without being logged in.  Following
    the link only shows a button, since mail scanners follow links."""
    uid, comment_id, signature = [request.query.get(k, "") for k in "ucs"]
    if not hmac.compare_digest(signature.encode(), sign(
            "unsubscribe", "%s:%s" % (uid, comment_id)).encode()):
        raise UserError("That link doesn't look right.")
    which = "this comment" if comment_id else "all your comments"
    if request.method != "POST":
        return page("Stop reply emails?", """
<form method=post>
<button>Stop emailing me about replies to %s</button></form>""" % which)
    with lock():
        user = load_user(uid)
        if user and not comment_id:
            user["notify"] = False
            save_user(user)
        elif user and comment_id not in user.get("muted", []):
            user.setdefault("muted", []).append(comment_id)
            save_user(user)
    return page("Done", "<p>You won't get any more emails about replies to "
                "%s.  If this was a mistake, let me know." % which)


HANDLERS = {
    ("GET", "/comments"): to_site,
    ("GET", "/comments/login"): handle_login,
    ("GET", "/comments/callback"): handle_callback,
    ("GET", "/comments/me"): handle_me,
    ("GET", "/comments/unsubscribe"): handle_unsubscribe,
    ("POST", "/comments/logout"): handle_logout,
    ("POST", "/comments/post"): handle_post,
    ("POST", "/comments/edit"): handle_edit,
    ("POST", "/comments/delete"): handle_delete,
    ("POST", "/comments/unsubscribe"): handle_unsubscribe,
}

ADMIN_HANDLERS = {
    ("GET", "/"): handle_index,
    ("GET", "/login"): handle_login,
    ("GET", "/callback"): handle_callback,
    ("GET", "/review"): handle_review,
    ("GET", "/recent"): handle_recent,
    ("GET", "/banned"): handle_banned,
    ("GET", "/moderate"): handle_moderate,
    ("POST", "/review"): handle_review,
    ("POST", "/banned"): handle_banned,
    ("POST", "/moderate"): handle_moderate,
}


def respond(environ):
    wants_json = environ.get("CONTENT_TYPE", "").startswith(
        "application/json")

    def error(message, status):
        if wants_json:
            return json_response({"error": message}, status)
        return page("Sorry", "<p>" + html.escape(message), status)

    try:
        request = Request(environ)
        handler = (ADMIN_HANDLERS if request.on_admin_site else HANDLERS).get(
            (request.method, request.path))
        if not handler:
            raise UserError("Not found.", "404 Not Found")
        return handler(request)
    except UserError as e:
        return error(str(e), e.status)
    except Exception:
        traceback.print_exc()  # details go in the log, not to the user
        return error("Something went wrong on the server.",
                     "500 Internal Server Error")


def application(environ, start_response):
    response = respond(environ)
    start_response(response.status, response.headers)
    return [response.body]


# --- command line ----------------------------------------------------------

def daily():
    """Drop held comments nobody got to, and remind about any still there."""
    config = load_config()
    with lock():
        for comment in load_held():
            if comment["ts"] < time.time() - HELD_DAYS * DAY:
                drop_held(comment["uid"])
    send_review_email(config)


def regenerate_all():
    with lock():
        for slug in all_slugs():
            regenerate(slug)


if __name__ == "__main__":
    make_directories()
    {"daily": daily, "regenerate": regenerate_all}[sys.argv[1]]()
elif "BLOG_COMMENTS_DIR" in os.environ:
    make_directories()
