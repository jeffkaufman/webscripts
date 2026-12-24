#!/usr/bin/env python3
"""Try out blog_comments.py locally, without google or email.

Shows real posts from the live site, with real comments from other services,
but with the comment script and css from this checkout and with new comments
going to a local directory.

Usage: blog_comments_dev.py STATE_DIR [PORT]

Then visit http://localhost:8011/p/limiting-charging-to-80 or, to moderate,
http://127.0.0.1:8011

"Log in with Google" shows a list of made up people instead.  If there's a
STATE_DIR/google.json, as downloaded from the google console, then you can also
log in for real.  Email goes to STATE_DIR/outbox/, and you can read it at
http://localhost:8011/outbox

If STATE_DIR/site is the output of makerss.py, with native_comments on, posts
come from there instead of being adapted from the live site.

This is a separate file so that nothing that can skip logging in is ever on the
server.
"""

import email
import email.policy
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from socketserver import ThreadingMixIn
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

LIVE = "https://www.jefftk.com"
PEOPLE = ["Jeff Kaufman", "Alice", "Bob", "Spam Bot"]


def snippet(name):
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "snippets", name)) as inf:
        return inf.read()


def fetch(path):
    with urllib.request.urlopen(LIVE + path, timeout=60) as response:
        return response.read().decode("utf-8")


def make_app(state_dir, site, admin_site):
    os.makedirs(state_dir, exist_ok=True)
    os.environ["BLOG_COMMENTS_DIR"] = state_dir
    import blog_comments as bc
    bc.make_directories()
    os.makedirs(bc.state_path("outbox"), exist_ok=True)
    posts_file = bc.state_path("comment_posts.json")
    google = bc.read_json(bc.state_path("google.json"), {}).get("web", {})
    bc.write_json(bc.state_path("config.json"), {
        "site": site, "admin_site": admin_site, "posts_file": posts_file,
        "admin_email": "jeff.kaufman@example.com",
        "admin_name": "Jeff Kaufman",
        "mail_from": "notifications@example.com",
        "reply_to": "jeff.kaufman@example.com",
        "google_client_id": google.get("client_id"),
        "google_client_secret": google.get("client_secret")})

    def deliver(message):
        with open(bc.state_path("outbox", "%.6f.eml" % time.time()),
                  "wb") as outf:
            outf.write(message.as_bytes())
    bc.deliver = deliver

    # Other services' comments come from the live site.
    def fetch_comments(config, kind, service, token):
        return json.loads(fetch("/wsgi/%s/%s/%s" % (kind, service, token)))
    bc.fetch_comments = fetch_comments

    def outbox():
        out = []
        for leaf in sorted(os.listdir(bc.state_path("outbox")), reverse=True):
            with open(bc.state_path("outbox", leaf), "rb") as inf:
                message = email.message_from_binary_file(
                    inf, policy=email.policy.default)
            text = html.escape("\n".join(
                ["%s: %s" % (k, message[k])
                 for k in ["From", "To", "Subject"]] +
                ["", message.get_content()]))
            out.append("<pre style='white-space: pre-wrap'>%s</pre>" % re.sub(
                r"(http://(?:localhost|127.0.0.1):[^\s]*)",
                r'<a href="\1">\1</a>', text))
        return "<h3>Email, newest first</h3>" + (
            '<p><a href="/outbox/daily">Run the daily job now</a>') + (
            "<hr>".join(out) or "Nothing yet.")

    real_login = bc.handle_login

    def handle_login(request):
        if "real" in request.query:
            return real_login(request)
        bc.check_open(request)
        key = "to" if request.on_admin_site else "post"
        to = request.query.get(key, "")
        bc.return_url(request, to)
        if "as" in request.query:
            name = request.query["as"]
            return bc.log_in(
                request, "dev", name,
                name.lower().replace(" ", ".") + "@example.com", name, to)
        return bc.page("Pretend to be", "".join(
            '<p><a href="?%s">%s</a>' % (
                html.escape(urllib.parse.urlencode(
                    {key: to, "as": person})), html.escape(person))
            for person in PEOPLE) + (
                '<p><a href="?%s">Really log in with Google</a>'
                % html.escape(urllib.parse.urlencode(
                    {key: to, "real": 1})) if google else ""))
    bc.HANDLERS["GET", "/comments/login"] = handle_login
    bc.ADMIN_HANDLERS["GET", "/login"] = handle_login

    def built_page(slug):
        try:
            with open(bc.state_path("site", "p", slug + ".html")) as inf:
                page = inf.read()
        except FileNotFoundError:
            return None
        posts = bc.read_json(posts_file, {})
        posts[slug] = bc.read_json(
            bc.state_path("site", "comment_posts.json"))[slug]
        bc.write_json(posts_file, posts)
        return drop_analytics(page)

    def drop_analytics(page):
        # Don't count test views.
        return re.sub(r"<script(?:(?!</script>).)*google-?analytics.*?"
                      r"</script>", "", page, flags=re.S | re.I)

    def post_page(slug):
        page = drop_analytics(fetch("/p/" + slug))
        # The live css hides these even where there's no hover.
        page = page.replace("visibility: hidden;", "")
        page = page.replace("</head>", "<style>%s</style></head>" % (
            snippet("post.css")), 1)
        pulls = re.findall(
            r"^pullComments\('/wsgi/json-comments/([^/]*)/(.*?)', '.*'\);$",
            page, flags=re.M)
        calls = "\n".join(re.findall(r"^pullComments\('.*\);$", page,
                                     flags=re.M))
        posts = bc.read_json(posts_file, {})
        posts[slug] = {
            "title": html.unescape(
                re.search(r"<title>(.*?)</title>", page, re.S)[1]),
            "services": pulls}
        bc.write_json(posts_file, posts)
        # Same as makerss.py will do.
        page = re.sub(r"(<p>Comment via: .*?)</p>",
                      r"\1, or directly here:</p>", page, count=1, flags=re.S)
        before, _, rest = page.partition('<div id="comments">')
        _, _, after = rest.rpartition("</script>\n</div>")
        if not rest:
            raise ValueError("no comments section on %s" % slug)
        return "%s<div id=comments><script>%s</script><script>%s\n%s" \
            "</script></div>%s" % (
                before, snippet("comment_script.js"), calls,
                "setupNativeComments(%s);" % json.dumps(slug), after)

    def app(environ, start_response):
        path = environ["PATH_INFO"]
        # On the server nginx sets this.
        environ["SERVER_NAME"] = environ["HTTP_HOST"].split(":")[0]
        if environ["SERVER_NAME"] == "127.0.0.1":
            return bc.application(environ, start_response)
        content_type = "text/html; charset=utf-8"
        try:
            if path.startswith("/comments/data/"):
                content_type = "application/json"
                slug = path.split("/")[3].removesuffix(".json")
                assert bc.SLUG_RE.match(slug)
                body = json.dumps(
                    bc.read_json(bc.state_path("public", slug + ".json"), []))
            elif path == "/comments" or path.startswith("/comments/"):
                return bc.application(environ, start_response)
            elif path == "/outbox":
                body = outbox()
            elif path == "/outbox/daily":
                bc.daily()
                start_response("303 See Other", [("Location", "/outbox")])
                return [b""]
            elif path.startswith("/p/"):
                assert bc.SLUG_RE.match(path[3:])
                body = built_page(path[3:]) or post_page(path[3:])
            elif path.startswith("/wsgi/"):
                content_type = "text/javascript"
                body = fetch(path)
            else:
                start_response("404 Not Found", [])
                return [b""]
        except urllib.error.HTTPError as e:
            start_response("%s Upstream" % e.code, [])
            return [b""]
        start_response("200 OK", [("Content-Type", content_type)])
        return [body.encode("utf-8")]
    return app


class ThreadingServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


class QuietHandler(WSGIRequestHandler):
    def log_message(self, *args):
        pass


def start(state_dir, port="8011"):
    site = "http://localhost:%s" % port
    # A different name for the same server, so it has its own cookies.
    app = make_app(os.path.abspath(state_dir), site,
                   "http://127.0.0.1:%s" % port)
    server = make_server("127.0.0.1", int(port), app, ThreadingServer,
                         QuietHandler)
    print("%s/p/limiting-charging-to-80" % site, flush=True)
    server.serve_forever()


if __name__ == "__main__":
    start(*sys.argv[1:])
