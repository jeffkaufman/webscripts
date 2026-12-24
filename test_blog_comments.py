#!/usr/bin/env python3
"""Run with: python3 -m unittest test_blog_comments"""

import io
import json
import re
import os
import shutil
import tempfile
import time
import unittest
import urllib.parse
from unittest import mock

import blog_comments as bc

SITE = "https://blog.example"
ADMIN = "admin@example.com"

HN = [["eve", "https://hn.example/1", "hn-1", "<p>top &amp; more</p>", 5, [
    ["mal&lt;b&gt;", "https://hn.example/2", "hn-2", "nested", 6, []]]]]


class Person:
    """A browser: keeps cookies, and sends the headers a real one would."""
    def __init__(self, name=None, email=None, subject=None):
        self.cookies = {}
        self.origin = SITE
        if name:
            email = email or name.lower() + "@example.com"
            self.uid = self.keep(bc.log_in(
                bc.Request(self.environ("GET", "/comments/login")),
                "test", subject or name, email, name, "a-post"))

    def environ(self, method, path, body=b"", content_type=""):
        path, _, query = path.partition("?")
        return {"REQUEST_METHOD": method, "PATH_INFO": path,
                "QUERY_STRING": query, "CONTENT_TYPE": content_type,
                "CONTENT_LENGTH": str(len(body)),
                "HTTP_ORIGIN": self.origin,
                "HTTP_COOKIE": "; ".join(
                    "%s=%s" % x for x in self.cookies.items()),
                "wsgi.input": io.BytesIO(body)}

    def keep(self, response):
        for k, v in response.headers:
            if k == "Set-Cookie":
                name, _, value = v.split(";")[0].partition("=")
                self.cookies[name] = value
        return bc.unsigned("session", urllib.parse.unquote(
            self.cookies.get("jt_session", "")))

    def request(self, *args):
        response = bc.respond(self.environ(*args))
        self.keep(response)
        return response

    def api(self, path, **data):
        response = self.request("POST", "/comments/" + path,
                                json.dumps(data).encode(), "application/json")
        return json.loads(response.body)

    def post(self, text="hello", parent=None, **kwargs):
        return self.api("post", **{
            "slug": "a-post", "text": text,
            "notify": True, "seconds": 60, "parent": parent, **kwargs})

    def review(self, rest, *approve):
        held = ["%s:%s" % (c["uid"], c["id"]) for c in bc.load_held()]
        return self.request(
            "POST", "/comments/review", urllib.parse.urlencode(
                [("shown", x) for x in held] +
                [("ok", x) for x in held if x.split(":")[0] in approve] +
                [("rest", rest)]).encode(),
            "application/x-www-form-urlencoded")


def public(slug="a-post"):
    return bc.read_json(bc.state_path("public", slug + ".json"), [])


class BlogCommentsTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        posts_file = os.path.join(self.dir, "comment_posts.json")
        for patch in [
                mock.patch.dict(os.environ, BLOG_COMMENTS_DIR=self.dir),
                mock.patch.object(bc, "deliver", self.deliver),
                mock.patch.object(bc, "fetch_comments", self.fetch),
                mock.patch.object(bc.traceback, "print_exc")]:
            patch.start()
            self.addCleanup(patch.stop)
        self.mail = []
        bc.make_directories()
        bc.write_json(posts_file, {
            "a-post": {"title": "A Post", "services": [["hn", "77"]]},
            "b-post": {"title": "B Post", "services": []}})
        bc.write_json(bc.state_path("config.json"), {
            "site": SITE, "posts_file": posts_file, "admin_email": ADMIN,
            "admin_name": "Jeff Kaufman", "mail_from": "n@example.com",
            "reply_to": "r@example.com",
            "google_client_id": "cid", "google_client_secret": "cs"})
        self.admin = Person("Admin", ADMIN)

    def deliver(self, message):
        self.mail.append(message)

    def fetch(self, config, kind, service, token):
        self.assertEqual((service, token), ("hn", "77"))
        return HN if kind == "json-comments" else []

    def approved(self, name):
        person = Person(name)
        self.assertEqual(person.post("first")["status"], "held")
        self.admin.review("keep", person.uid)
        self.mail.clear()
        return person

    def test_first_comment_held_then_trusted(self):
        alice = Person("Alice")
        self.assertEqual(alice.post("hi")["status"], "held")
        self.assertEqual(public(), [])
        self.assertEqual([m["To"] for m in self.mail], [ADMIN])
        self.mail.clear()
        self.assertIn("waiting for review", alice.post("again")["error"])
        me = json.loads(alice.request("GET", "/comments/me").body)
        self.assertEqual(me["held"]["html"], "<p>hi</p>")
        self.assertEqual(me["held"]["parent"], None)

        self.admin.review("ban", alice.uid)
        self.assertEqual([c["html"] for c in public()], ["<p>hi</p>"])
        self.assertEqual(alice.post("more")["status"], "published")
        self.assertEqual(len(public()), 2)
        self.assertEqual([m["To"] for m in self.mail], [ADMIN])

    def test_review_rest(self):
        people = {n: Person(n) for n in ["Good", "Bad"]}
        for p in people.values():
            p.post()
        self.admin.review("ban", people["Good"].uid)
        self.assertEqual(bc.load_held(), [])
        self.assertEqual([c["name"] for c in public()], ["Good"])
        self.assertIn("can't comment", people["Bad"].post()["error"])

        later = Person("Later")
        later.post()
        self.admin.review("keep")
        self.assertEqual(len(bc.load_held()), 1)
        self.admin.review("delete")
        self.assertEqual(bc.load_held(), [])
        self.assertEqual(later.post()["status"], "held")

    def test_review_ignores_comments_not_shown(self):
        Person("New").post()
        self.admin.request(
            "POST", "/comments/review", b"rest=ban",
            "application/x-www-form-urlencoded")
        self.assertEqual(len(bc.load_held()), 1)

    def test_moderation_needs_admin(self):
        alice, bob = self.approved("Alice"), self.approved("Bob")
        spam = Person("Spam")
        spam.post()
        spam.review("keep", spam.uid)
        self.assertEqual(len(bc.load_held()), 1)
        self.assertIn("error", alice.api("ban", uid=bob.uid))
        theirs = [c for c in public() if c["name"] == "Bob"][0]["id"]
        self.assertIn("error", alice.api("delete", slug="a-post", id=theirs))
        self.assertIn("error", self.admin.api("ban", uid=self.admin.uid))
        for who in [alice, Person()]:
            self.assertNotIn(b"Spam", who.request(
                "GET", "/comments/review").body)

    def unban(self, who, uid):
        return who.request(
            "POST", "/comments/banned", b"uid=" + uid.encode(),
            "application/x-www-form-urlencoded")

    def test_ban_hides_and_unban_restores(self):
        alice, bob = self.approved("Alice"), self.approved("Bob")
        bobs = {"service": "jt", "id": public()[1]["id"]}
        gone = bob.post("i deleted this")["id"]
        bob.api("delete", slug="a-post", id=gone)
        bob.post("<b>why</b>", slug="b-post")
        alice.post("reply", parent=bobs)
        before = public(), public("b-post")

        self.assertEqual(self.admin.api("ban", uid=bob.uid), {})
        self.assertIn("error", self.admin.api("ban", uid=bob.uid))
        self.assertEqual([c["name"] for c in public("b-post")], ["[deleted]"])
        self.assertEqual([c["name"] for c in public()],
                         ["Alice", "[deleted]", "[deleted]", "Alice"])
        self.assertNotIn("why", json.dumps(public("b-post")))
        self.assertNotIn(bob.uid, json.dumps(public()))
        self.assertIn("can't comment", bob.post()["error"])

        page = self.admin.request("GET", "/comments/banned").body.decode()
        self.assertIn("bob@example.com", page)
        self.assertIn("&lt;b&gt;why&lt;/b&gt;", page)
        for who in [alice, bob, Person()]:
            self.assertNotIn(b"bob@", who.request(
                "GET", "/comments/banned").body)
            self.unban(who, bob.uid)
        self.assertEqual([c["name"] for c in public("b-post")], ["[deleted]"])

        self.unban(self.admin, bob.uid)
        self.assertEqual((public(), public("b-post")), before)
        self.assertEqual(bob.post()["status"], "published")

    def test_admin_pages(self):
        eve, stranger = Person("Eve"), Person()
        eve.post("rude")
        index = self.admin.request("GET", "/comments").body.decode()
        self.assertIn('/comments/review">Comments to review</a> (1)', index)
        self.assertIn('/comments/banned">Banned people</a> (0)', index)
        self.assertEqual(sorted(bc.ADMIN_PAGES), [
            "/comments", "/comments/banned", "/comments/review"])
        for path in bc.ADMIN_PAGES:
            self.assertEqual(self.admin.request("GET", path).status, "200 OK")
            response = eve.request("GET", path)
            self.assertEqual(response.status, "403 Forbidden")
            self.assertNotIn(b"/comments/", response.body)
            self.assertEqual(
                dict(stranger.request("GET", path).headers)["Location"],
                SITE + "/comments/login?post=" + path)
            self.assertEqual(bc.return_url(bc.load_config(), path),
                             SITE + path)
        self.assertEqual(stranger.request(
            "GET", "/comments/login?post=//evil.example").status[:3], "400")

    def test_ban_from_review_keeps_comment(self):
        eve = Person("Eve")
        eve.post("rude")
        self.admin.review("ban")
        self.assertEqual(bc.load_held(), [])
        self.assertIn(b"rude", self.admin.request(
            "GET", "/comments/banned").body)
        self.unban(self.admin, eve.uid)
        self.assertEqual([c["text"] for c in bc.load_held()], ["rude"])
        self.admin.review("keep", eve.uid)
        self.assertEqual([c["html"] for c in public()], ["<p>rude</p>"])

    def test_no_html_gets_through(self):
        alice = self.approved("Alice")
        attacks = [
            "<script>alert(1)</script>", "<img src=x onerror=alert(1)>",
            "https://x.example/\"onmouseover=alert(1)",
            "https://x.example/'onmouseover='alert(1)",
            "javascript:alert(1)", "&lt;script&gt;"]
        for attack in attacks:
            self.assertEqual(alice.post(attack)["status"], "published")
        shown = "".join(c["html"] for c in public())
        for tag in ["<script", "<img", "javascript:alert(1)\""]:
            self.assertNotIn(tag, shown)
        self.assertNotIn("\"onmouse", shown)
        self.assertNotIn("'onmouse", shown)
        self.assertIn("&amp;lt;script&amp;gt;", shown)

        Person("<script>y</script>").post("<script>x</script>")
        page = self.admin.request("GET", "/comments/review").body
        self.assertNotIn(b"<script", page)

    def test_text_to_html(self):
        self.assertEqual(
            bc.text_to_html("a\nb\n\n\nsee https://e.com/?a=1&b=2."),
            '<p>a<br>b</p><p>see <a href="https://e.com/?a=1&amp;b=2" '
            'rel="nofollow ugc">https://e.com/?a=1&amp;b=2</a>.</p>')

    def test_reply_to_other_service(self):
        alice = self.approved("Alice")
        alice.post("re", parent={"service": "hn", "id": "hn-2",
                                 "name": "forged"})
        parent = public()[-1]["parent"]
        self.assertEqual(parent, {
            "service": "hn", "id": "hn-2", "name": "mal<b>",
            "link": "https://hn.example/2"})
        self.assertEqual([m["To"] for m in self.mail], [ADMIN])
        # Gone by the time they finished writing.
        alice.post("re", parent={"service": "hn", "id": "hn-9",
                                 "name": "forged", "link": "forged"})
        self.assertEqual(public()[-1]["parent"], {
            "service": "hn", "id": "hn-9", "link": "",
            "name": "a comment that's no longer there"})
        for bad in [{"service": "hn", "id": "<b>"},
                    {"service": "jt", "id": "nope"},
                    {"service": "zz", "id": "hn-2"}, {}]:
            self.assertIn("Couldn't find", alice.post(parent=bad)["error"])

    def test_reply_notifications(self):
        alice, bob = self.approved("Alice"), self.approved("Bob")
        parent = {"service": "jt", "id": public()[0]["id"]}
        bob.post("hi alice\n\nbye", parent=parent)
        self.assertEqual({m["To"] for m in self.mail},
                         {ADMIN, "alice@example.com"})
        to_alice = [m for m in self.mail if m["To"] != ADMIN][0]
        self.assertNotIn("bob@", to_alice.as_string())
        self.assertIn("\n\n> hi alice\n>\n> bye\n\n", to_alice.get_content())
        self.mail.clear()

        alice.post("me again", parent=parent)  # not to yourself
        self.assertEqual([m["To"] for m in self.mail], [ADMIN])
        self.mail.clear()

        # Mail scanners fetch the link; only the button counts.
        link = to_alice["List-Unsubscribe"][1:-1].replace(SITE, "")
        nobody = Person()
        nobody.origin = None
        for method, expected in [("GET", 2), ("POST", 0)]:
            nobody.request(method, link)
            self.admin.post("x", parent=parent)
            bob.post("x", parent=parent)
            self.assertEqual(len(self.mail) - 1, expected)
            self.mail.clear()
        self.assertEqual(nobody.request(
            "POST", link[:-1] + "x").status, "400 Bad Request")

    def test_unsubscribe_from_one_comment(self):
        alice, bob = self.approved("Alice"), self.approved("Bob")
        ids = [public()[0]["id"], alice.post("another")["id"]]

        def replies_emailed():
            self.mail.clear()
            for i in ids:
                bob.post("re", parent={"service": "jt", "id": i})
            return [m for m in self.mail if m["To"] == "alice@example.com"]

        first, _ = replies_emailed()
        body = first.get_content()
        one, every = re.findall(
            r"To stop getting replies for (?:this|all) comments?: (.*)", body)
        self.assertEqual(first["List-Unsubscribe"], "<%s>" % every)
        # Can't turn permission to mute one into permission to mute them all.
        link = one.replace(SITE, "")
        self.assertEqual(Person().request("POST", link.replace(
            "&c=" + ids[0], "")).status, "400 Bad Request")
        for method, expected in [("GET", 2), ("POST", 1), ("POST", 1)]:
            self.assertEqual(Person().request(method, link).status, "200 OK")
            self.assertEqual(len(replies_emailed()), expected)

    def test_held_reply_only_emails_parent_once_approved(self):
        self.approved("Alice")
        parent = {"service": "jt", "id": public()[0]["id"]}
        eve = Person("Eve")
        eve.post("spam", parent=parent)
        self.assertEqual([m["To"] for m in self.mail], [ADMIN])
        self.mail.clear()
        self.admin.review("ban", eve.uid)
        self.assertEqual([m["To"] for m in self.mail], ["alice@example.com"])

    def test_reply_email_limit(self):
        self.approved("Alice")
        bob = self.approved("Bob")
        parent = {"service": "jt", "id": public()[0]["id"]}
        for _ in range(bc.MAX_POSTS_PER_DAY - 1):
            self.assertEqual(bob.post(parent=parent)["status"], "published")
        self.assertIn("one day", bob.post()["error"])
        self.assertEqual(sum(m["To"] != ADMIN for m in self.mail),
                         bc.MAX_REPLY_EMAILS_PER_DAY)

    def test_deleting(self):
        alice, bob = self.approved("Alice"), self.approved("Bob")
        parent = public()[0]["id"]
        reply = bob.post("re", parent={"service": "jt", "id": parent})["id"]
        self.assertEqual(alice.api("delete", slug="a-post", id=parent), {})
        blanked = public()[0]
        self.assertEqual((blanked["name"], blanked["html"], blanked["uid"]),
                         ("[deleted]", "", ""))
        self.admin.api("delete", slug="a-post", id=reply)
        self.assertEqual([(c["id"], c["html"]) for c in public()][-1],
                         (reply, ""))
        self.assertEqual(public()[-1]["parent"]["id"], parent)
        self.assertIn("error", alice.api("delete", slug="a-post", id=parent))

    def test_finishing_reply_to_deleted(self):
        alice, bob, eve = [self.approved(x) for x in ["Alice", "Bob", "Eve"]]
        ids = [c["id"] for c in public()]
        alice.api("delete", slug="a-post", id=ids[0])
        self.admin.api("ban", uid=eve.uid)
        for parent in [ids[0], ids[2]]:
            self.assertEqual("published", bob.post(
                "worked hard on this",
                parent={"service": "jt", "id": parent})["status"])
            self.assertEqual(public()[-1]["parent"]["id"], parent)
            self.assertEqual(set(public()[-1]["parent"]), {"service", "id"})
        self.assertEqual({m["To"] for m in self.mail}, {ADMIN})

    def test_deleting_leaves_nothing(self):
        alice, bob = self.approved("Alice"), self.approved("Bob")
        i = alice.post("SECRET", parent={"service": "hn", "id": "hn-2"})["id"]
        kept = alice.post("kept")["id"]
        parent = {"service": "jt", "id": i}
        bob.post("re", parent=parent)
        eve = Person("Eve")
        eve.post("held", parent=parent)
        self.assertIn(b"SECRET", self.admin.request(
            "GET", "/comments/review").body)
        alice.api("delete", slug="a-post", id=i)
        for directory, _, leaves in os.walk(self.dir):
            for leaf in leaves:
                with open(os.path.join(directory, leaf)) as inf:
                    self.assertNotIn("SECRET", inf.read(), leaf)
        gone = bc.read_comments("a-post")[i]
        self.assertEqual((gone["uid"], gone["name"]), ("", ""))
        self.assertEqual(gone["parent"]["excerpt"], "")
        self.assertEqual(bc.read_comments("a-post")[kept]["text"], "kept")
        self.assertIn(b"[deleted]", self.admin.request(
            "GET", "/comments/review").body)

        # Banning and unbanning shouldn't bring it back.
        self.admin.api("ban", uid=alice.uid)
        self.unban(self.admin, alice.uid)
        self.assertEqual([c["name"] for c in public() if c["id"] == i],
                         ["[deleted]"])

    def test_csrf(self):
        alice = self.approved("Alice")
        for origin in ["https://evil.example", None, "null"]:
            alice.origin = self.admin.origin = origin
            self.assertIn("error", alice.post())
            self.assertIn("error", self.admin.api("ban", uid=alice.uid))
        alice.origin = SITE
        response = alice.request("POST", "/comments/post", b"{}", "text/plain")
        self.assertEqual(response.status, "400 Bad Request")

    def test_forged_and_expired_sessions(self):
        mallory = Person()
        self.assertIn("log in", mallory.post()["error"])
        good = bc.signed("session", self.admin.uid, 60)
        for bad in [good[:-1] + "x", "x|" + good.partition("|")[2],
                    bc.signed("oauth", self.admin.uid, 60),
                    bc.signed("session", self.admin.uid, -1),
                    bc.signed("session", "../config", 60), "", "|", "é"]:
            mallory.cookies["jt_session"] = urllib.parse.quote(bad)
            self.assertIn("log in", mallory.post()["error"], bad)

    def test_names(self):
        for name in ["Jeff Kaufman", "jeff  kaufman", "J.e.f.f Kaufman"]:
            self.assertIn("same name", Person(name).post()["error"])
        for name, shown in [("A\nBcc: x\u202e", "A Bcc: x"),
                            (" \n ", "Anonymous")]:
            self.approved(name)
            self.assertEqual(public()[-1]["name"], shown)
        self.admin.post(name="ignored")
        self.assertEqual([(c["name"], c["author"]) for c in public()[-2:]],
                         [("Anonymous", False), ("Jeff Kaufman", True)])

    def test_name_fixed_once_approved(self):
        def log_in(name):
            return Person(name, "a@example.com", subject="1")
        log_in("Alice")
        alicia = log_in("Alicia")  # changed it before commenting
        alicia.post(name="ignored")
        self.admin.review("keep", alicia.uid)
        log_in("Bob").post()
        self.assertEqual([c["name"] for c in public()], ["Alicia", "Alicia"])

    def test_bad_input(self):
        alice = self.approved("Alice")
        for kwargs in [
                {"text": ""}, {"text": " \n"}, {"text": "x" * 10001},
                {"slug": "nope"}, {"slug": "../users/x"}, {"slug": None},
                {"slug": ["a-post"]}, {"website": "x"}, {"seconds": 1},
                {"seconds": None}, {"parent": "x"}]:
            self.assertIn("error", alice.post(**kwargs), kwargs)
        self.assertEqual(len(public()), 1)

    def test_public_has_no_private_information(self):
        self.approved("Alice")
        self.admin.post("hi")
        for leaf in os.listdir(bc.state_path("public")):
            with open(bc.state_path("public", leaf)) as inf:
                self.assertNotIn("@", inf.read())

    def test_failed_write_leaves_log_intact(self):
        alice = self.approved("Alice")
        with mock.patch.object(bc.os, "fsync", side_effect=OSError("full")):
            self.assertIn("went wrong", alice.post("lost")["error"])
        self.assertEqual(alice.post("kept")["status"], "published")
        self.assertEqual([c["html"] for c in public()],
                         ["<p>first</p>", "<p>kept</p>"])

    def test_readonly(self):
        alice = self.approved("Alice")
        open(bc.state_path("readonly"), "w").close()
        self.assertIn("turned off", alice.post()["error"])
        self.assertEqual(alice.request(
            "GET", "/comments/login?post=a-post").status[:3], "503")

    def test_daily(self):
        Person("Old").post("old")
        now = time.time()
        with mock.patch.object(bc.time, "time",
                               return_value=now + 29 * bc.DAY):
            Person("New").post("new")
        self.mail.clear()
        with mock.patch.object(bc.time, "time",
                               return_value=now + 31 * bc.DAY):
            bc.daily()
        self.assertEqual([c["text"] for c in bc.load_held()], ["new"])
        self.assertEqual([m["Subject"] for m in self.mail],
                         ["1 comment waiting for review"])
        self.admin.review("delete")
        self.mail.clear()
        bc.daily()
        self.assertEqual(self.mail, [])

    def test_review_emails(self):
        now = time.time()
        with mock.patch.object(bc.time, "time", side_effect=lambda: now):
            def subjects():
                out = [m["Subject"].split()[0] for m in self.mail]
                self.mail.clear()
                return out

            def post(name):
                self.assertEqual(Person(name).post()["status"], "held")
                return subjects()

            self.assertEqual(post("A"), ["1"])
            self.assertEqual(post("B"), [])  # recent, and nothing reviewed
            self.admin.review("keep")  # doesn't count as reviewing
            bc.daily()
            self.assertEqual(post("C"), [])
            now += 3 * 60 * 60 + 1
            self.assertEqual(post("D"), ["4"])
            for rest, expected in [("delete", ["1"]), ("ban", ["1"])]:
                self.admin.review(rest)
                self.assertEqual(post("E" + rest), expected)
            self.admin.review("keep", bc.load_held()[0]["uid"])
            subjects()
            self.assertEqual(post("F"), ["1"])
            now += 24 * 60 * 60
            bc.daily()
            self.assertEqual(subjects(), ["1"])
            self.admin.review("delete")
            now += 24 * 60 * 60
            bc.daily()
            self.assertEqual(subjects(), [])

    def start_login(self, person, page="a-post"):
        response = person.request("GET", "/comments/login?post=" + page)
        url = dict(response.headers)["Location"]
        self.assertTrue(url.startswith("https://accounts.google.com/"))
        return dict(urllib.parse.parse_qsl(url.partition("?")[2]))

    def google_says(self, **claims):
        payload = bc.b64url(json.dumps({
            "aud": "cid", "iss": "https://accounts.google.com", "sub": "1",
            "exp": time.time() + 60, "email": "z@example.com",
            "email_verified": True, "name": "Zed", **claims}).encode())
        return mock.patch.object(
            bc.urllib.request, "urlopen", return_value=io.BytesIO(
                json.dumps({"id_token": "h.%s.s" % payload}).encode()))

    def test_google_login(self):
        zed = Person()
        sent = self.start_login(zed)
        callback = "/comments/callback?code=c&state="
        with self.google_says(nonce=sent["state"]):
            self.assertEqual(zed.request(
                "GET", callback + "wrong").status[:3], "400")
            response = zed.request("GET", callback + sent["state"])
        self.assertEqual(dict(response.headers)["Location"],
                         SITE + "/p/a-post")
        self.assertEqual(json.loads(zed.request(
            "GET", "/comments/me").body)["name"], "Zed")

    def test_google_login_returns_to_page(self):
        for page in bc.ADMIN_PAGES:
            zed = Person()
            sent = self.start_login(zed, page)
            with self.google_says(nonce=sent["state"]):
                response = zed.request(
                    "GET", "/comments/callback?code=c&state=" + sent["state"])
            self.assertEqual(response.status, "303 See Other", response.body)
            self.assertEqual(dict(response.headers)["Location"], SITE + page)

    def test_google_login_rejects(self):
        for claims in [{"aud": "other"}, {"iss": "https://evil.example"},
                       {"exp": 1}, {"nonce": "x"}, {"email_verified": False}]:
            zed = Person()
            sent = self.start_login(zed)
            with self.google_says(**{"nonce": sent["state"], **claims}):
                response = zed.request(
                    "GET", "/comments/callback?code=c&state=" + sent["state"])
            self.assertEqual(response.status[:3], "400", claims)
            self.assertNotIn("jt_session", zed.cookies)

    def test_login_only_returns_to_posts(self):
        for slug in ["", "nope", "//evil.example", "https://evil.example"]:
            response = Person().request(
                "GET", "/comments/login?post=" + urllib.parse.quote(slug))
            self.assertEqual(response.status, "400 Bad Request")


if __name__ == "__main__":
    unittest.main()
