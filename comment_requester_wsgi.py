#!/usr/bin/env python
import traceback
import re
import urllib.request, urllib.parse, urllib.error
import math
import json
import os
import sys
import time
import dateutil.parser
import http.cookies
import subprocess
import base64
from collections import defaultdict
import socket
import html
from html.parser import HTMLParser

sys.path.append(os.path.dirname(__file__))
from private import *

# Monkey patch to force IPv4, since FB seems to hang on IPv6
old_getaddrinfo = socket.getaddrinfo
def new_getaddrinfo(*args, **kwargs):
    responses = old_getaddrinfo(*args, **kwargs)
    return [response
            for response in responses
            if response[0] == socket.AF_INET]
socket.getaddrinfo = new_getaddrinfo

def unescape(s):
    return (s.replace('&lt;', '<')
            .replace('&gt;', '>')
            .replace('&quot;', '"')
            .replace('&amp;', '&'))

def slurp(url, data=None, headers={}, timeout=60):
    identifier = "Jeff Kaufman"
    botname = "cross-comment"
    if "reddit" in url:
        identifier = "/u/cbr"
    elif "lesswrong" in url:
        identifier = "/user/jkaufman"
    elif "schelling.pt" in url:
        identifier = "@jefftk@schelling.pt"
    elif "bsky.app" in url:
        identifier = "@jefftk.com"

    if 'User-Agent' not in headers:
        headers['User-Agent'] = '%s bot by %s (www.jefftk.com)' % (botname, identifier)

    response = urllib.request.urlopen(urllib.request.Request(url, data, headers), None, timeout)
    return response.read().decode("utf-8")

def die500(start_response, e):
    trb = "%s: %s\n\n%s" % (e.__class__.__name__, e, traceback.format_exc())

    start_response('500 Internal Server Error', [('content-type', 'text/plain')])
    #return ""
    return trb

def escape(s):
    s = str(s)
    for f,r in [["&", "&amp;"],
                ["<", "&lt;"],
                [">", "&gt;"]]:
        s = s.replace(f,r)
    return s


def refresh_token_helper(refresh_token, client_id, client_secret):
    token_url = "https://accounts.google.com/o/oauth2/token"
    post_body = urllib.parse.urlencode({
            "refresh_token": refresh_token,
            "client_id": client_id,
            "client_secret": client_secret,
            "grant_type": "refresh_token"})
    j = json.loads(slurp(token_url, post_body))
    return j["access_token"]


def anl_refresh_token():
    return refresh_token_helper(
        refresh_token=A_REFRESH_TOKEN,
        client_id=A_CLIENT_ID,
        client_secret=A_CLIENT_SECRET)

def lat_refresh_token():
    return refresh_token_helper(
        refresh_token=L_REFRESH_TOKEN,
        client_id=L_CLIENT_ID,
        client_secret=L_CLIENT_SECRET)

def epoch(timestring):
    return int(time.mktime(
             dateutil.parser.parse(timestring)
                            .astimezone(dateutil.tz.tzlocal())
                            .timetuple()))

def parse_reddit_style_json_comment(raw_comment, url):
    raw_comment = raw_comment["data"]

    if raw_comment["replies"]:
        children_raw_list = raw_comment["replies"]["data"]["children"]
        children = [parse_reddit_style_json_comment(child_raw, url)
                    for child_raw in children_raw_list]
    else:
        children = []

    return [unescape(raw_comment["author"]),
            "%s#%s" %(re.sub(r"\.json$", "", url), raw_comment["id"]),
            "r-%s" % raw_comment["id"],
            unescape(raw_comment["body_html"]).replace("<a href=", "<a rel=nofollow href="),
            int(raw_comment["created_utc"]),
            children]

def pull_reddit_style_json(url):
    # returns nested comments
    j = json.loads(slurp(url))

    if len(j) < 2:
        return []

    raw_comments = j[1]["data"]["children"]
    return [parse_reddit_style_json_comment(raw_comment, url)
            for raw_comment in raw_comments]


class CommentSanitizer(HTMLParser):
    """Rebuild untrusted comment html, keeping only harmless markup.

    Everything we output is something we generated: tags and attributes not
    listed here are dropped, text is escaped, and tags are balanced so a
    comment can't affect the page around it.
    """
    VOID_TAGS = {"br", "hr", "img"}
    TAGS = VOID_TAGS | {
        "a", "b", "blockquote", "code", "div", "em", "figcaption", "figure",
        "h1", "h2", "h3", "h4", "i", "li", "ol", "p", "pre", "s", "section",
        "span", "strong", "sub", "sup", "table", "tbody", "td", "th", "thead",
        "tr", "u", "ul"}
    ATTRS = {"alt", "aria-hidden", "aria-label", "class", "height", "start",
             "value", "width"}
    DROP_CONTENT_TAGS = {"script", "style"}

    def __init__(self):
        HTMLParser.__init__(self)
        self.out = []
        self.open_tags = []
        self.dropping = False

    def clean_attr(self, tag, k, v):
        """Returns the value to use, or None to drop the attribute."""
        v = v or ""
        if (tag, k) in [("a", "href"), ("img", "src")]:
            return safe_url(v)
        if k == "id":  # footnotes link to these
            return v if re.match("fn[a-zA-Z0-9_-]*$", v) else None
        if k == "style":  # used in rendering math
            return None if re.search(r"url|position|[\\@]|/[*]", v, re.I) else v
        return v if k in self.ATTRS else None

    def handle_starttag(self, tag, attrs):
        if tag in self.DROP_CONTENT_TAGS:
            self.dropping = True
        if tag not in self.TAGS:
            return
        if tag == "p" and self.open_tags and self.open_tags[-1] == "p":
            self.handle_endtag("p")  # HN doesn't close these

        cleaned = [(k, self.clean_attr(tag, k, v)) for k, v in attrs]
        if tag == "a":
            cleaned.append(("rel", "nofollow"))
        self.out.append("<%s%s>" % (tag, "".join(
            ' %s="%s"' % (k, html.escape(v, quote=True))
            for k, v in cleaned if v is not None)))
        if tag not in self.VOID_TAGS:
            self.open_tags.append(tag)

    def handle_startendtag(self, tag, attrs):
        # Browsers ignore the slash in <b/>, so we do too.
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag in self.DROP_CONTENT_TAGS:
            self.dropping = False
        if tag in self.open_tags:
            while True:
                open_tag = self.open_tags.pop()
                self.out.append("</%s>" % open_tag)
                if open_tag == tag:
                    break

    def handle_data(self, data):
        if not self.dropping:
            self.out.append(html.escape(data, quote=True))

    def result(self):
        self.close()
        while self.open_tags:
            self.out.append("</%s>" % self.open_tags.pop())
        return "".join(self.out)

def safe_url(url):
    url = url.strip()
    return url if re.match("(https?://|mailto:|/|#)", url, re.I) else ""

def sanitize_html(untrusted_html):
    sanitizer = CommentSanitizer()
    sanitizer.feed(untrusted_html)
    return sanitizer.result()

def sanitize_comments(comments):
    """All comments go through here before being cached or served.

    The js on the blog puts these into the page as html, so anything that gets
    past here can run code on www.jefftk.com.
    """
    def no_tags(s):
        # Some services have already escaped these, so leave '&' alone.
        return str(s).replace("<", "&lt;").replace(">", "&gt;")

    def for_attribute(s):
        return no_tags(s).replace('"', "&quot;").replace("'", "&#x27;")

    sanitized = []
    for name, link, anchor, text, ts, *children in comments:
        sanitized.append([
            no_tags(name or "[deleted]"),
            for_attribute(safe_url(link)),
            for_attribute(anchor),
            sanitize_html(text),
            int(ts),
            *[sanitize_comments(c) for c in children]])
    return sanitized

def parse_hn_comment(item):
    # Deleted comments have no author or text, but can still have replies.
    return [item["author"] or "[deleted]",
            "https://news.ycombinator.com/item?id=%s" % item["id"],
            "hn-%s" % item["id"],
            item["text"] or "[deleted]",
            item["created_at_i"],
            [parse_hn_comment(child) for child in item["children"]]]

def pull_reddit_style_rss(url):
    def pull_tag(item, tag):
        m = re.match(".*<%s>([^<]*)</%s>.*" % (tag, tag), item)
        if not m:
            return "%s missing" % tag
        return m.groups()[0].strip()

    def title(item):
        return pull_tag(item, 'title')

    def author(item, main_title):
        t = title(item)
        a = t.split()[0]
        title_guess = "%s on %s" % (a, main_title)

        if title_guess != t:
            return "Author not understood"
        return a

    def link(item):
        return pull_tag(item, 'link')

    def anchor(item):
        return link(item).split("/")[-1]

    def fix_links(d):
        return re.sub(r'\[([^\]]+)\]\(([^\)]+)\)',
                      r'<a rel="nofollow" href="\2">\1</a>', d)

    def description(item):
        d = unescape(pull_tag(item, 'description'))
        return fix_links(d)

    def ts(item):
        return epoch(pull_tag(item, 'dc:date'))

    items = slurp(url).replace('\n','').split('<item>')
    if not items:
        return []

    del items[0] # description, header junk
    if not items:
        return []

    article = items[0]
    main_title = title(article)
    del items[0]
    if not items:
        return []

    return [(unescape(author(item, main_title)),
             unescape(link(item)),
             anchor(item),
             description(item),
             ts(item))
            for item in items]

def gather_children(comments_with_parent_ids, root_id=None):
    root = []
    for comment_id, comment in list(comments_with_parent_ids.items()):
        parent_id = comment[-1]
        if parent_id and parent_id != root_id:
            parent = comments_with_parent_ids[parent_id][-2]  # -2 is children
        else:
            parent = root
        parent.append(comment)
    for comment in list(comments_with_parent_ids.values()):
        del comment[-1]  # remove temporary parent_id
    return root

def lw_style_service(token, service, domain):
    if token.startswith('posts/'):
        token = token[len('posts/'):]

    m = re.match('^[a-zA-Z0-9]+$', token)
    if not m:
        return []

    post_body = '{"query": "{comments(input: { terms: { view: \\"postCommentsOld\\", postId: \\"%s\\", }}) { results { _id postedAt author parentCommentId contents { html }}}}"}' % token
    response = json.loads(slurp(
        "%s/graphql" % domain,
        data=post_body.encode("utf-8"),
        headers={'Content-Type': 'application/json'}))

    comments = {}
    for comment in response['data']['comments']['results']:
        # output format:
        #   username
        #   permalink
        #   comment id (derived from link)
        #   comment_html
        #   timestamp
        #   children
        #   parent_id (temporary)
        comments[comment["_id"]] = [
            comment["author"],
            "%s/posts/%s#%s" % (domain, token, comment["_id"]),
            "%s-%s" % (service, comment["_id"]),
            comment["contents"]["html"],
            epoch(comment["postedAt"]),
            [],
            comment["parentCommentId"]]

    return gather_children(comments)

class HTMLToTextConverter(HTMLParser):
    text = ""
    def handle_data(self, data):
        self.text += data

    def handle_endtag(self, tag):
        if tag == "p":
            self.text += " "

def strip_tags(untrusted_html):
    """Returns html: the text of the input, escaped, with urls linked."""
    converter = HTMLToTextConverter()
    converter.feed(untrusted_html)
    converter.close()

    # Splitting on a group means the odd entries are the urls.
    parts = re.split(r"(https://[^\s,!;:<>\"]*[^\s.,!;:<>\"])",
                     converter.text.strip())
    return "".join(
        '<a href="%s">%s</a>' % (html.escape(part), html.escape(part))
        if i % 2 else html.escape(part)
        for i, part in enumerate(parts))

def m_style_service(token, host):
    if not re.match('^[0-9]+$', token):
        return []

    url = "%s/api/v1/statuses/%s/context" % (host, token)
    response = json.loads(slurp(url))

    comments = {} # id -> comment array

    for child in response["descendants"]:
        username = escape(child["account"]["display_name"] or
                          child["account"]["username"])
        permalink = escape(child["url"])
        comment_id = escape(child["id"])
        timestamp = epoch(child["created_at"])
        comment_html = strip_tags(child["content"])
        children = []
        parent_id = escape(child["in_reply_to_id"])  # temporary

        comments[comment_id] = [
            username, permalink, comment_id, comment_html,
            timestamp, children, parent_id]

    return gather_children(comments, token)

def bs_recursively_load_replies(post, comments):
    comment_id = escape(post["post"]["cid"])
    username = escape(post["post"]["author"]["displayName"] or
                      post["post"]["author"]["handle"])

    post_slug = os.path.basename(post["post"]["uri"])
    permalink = escape(
        "https://bsky.app/profile/%s/post/%s" % (
            post["post"]["author"]["handle"], post_slug))
    timestamp = epoch(post["post"]["record"]["createdAt"])
    comment_html = strip_tags(post["post"]["record"]["text"])
    children = []
    parent_id = escape(post["post"]["record"]["reply"]["parent"]["cid"])

    comments[comment_id] = [
        username, permalink, comment_id, comment_html,
        timestamp, children, parent_id]

    for child in post.get("replies", []):
        bs_recursively_load_replies(child, comments)

def bs_style_service(token, host):
    if not re.match('^[0-9a-z]+$', token):
        return []

    url = ("%s/xrpc/app.bsky.feed.getPostThread?uri="
           "at://jefftk.com/app.bsky.feed.post/%s" % (
               host, token))
    response = json.loads(slurp(url))

    comments = {} # id -> comment array

    for child in response["thread"].get("replies", []):
        bs_recursively_load_replies(child, comments)

    return gather_children(
        comments, escape(response["thread"]["post"]["cid"]))

def service_m1(token):
    return m_style_service(token, 'https://schelling.pt')

def service_m(token):
    return m_style_service(token, 'https://mastodon.mit.edu')

def service_bs(token):
    return bs_style_service(token, 'https://public.api.bsky.app')

def service_lw(token):
    return lw_style_service(token, 'lw', 'https://www.lesswrong.com')

def service_ea(token):
    return lw_style_service(token, 'ea', 'https://forum.effectivealtruism.org')

def service_r(token):
    m = re.match('^[a-zA-Z0-9]+/[a-zA-Z0-9]+$', token)
    if not m:
        return []

    subreddit, post_id = token.split('/')

    url = "http://www.reddit.com/r/%s/comments/%s.json" % (subreddit, post_id)
    return pull_reddit_style_json(url)

def service_hn(token):
    if not re.match('^[0-9]+$', token):
        return []

    # Use the API instead of scraping HN, whose markup keeps changing.
    url = "https://hn.algolia.com/api/v1/items/%s" % token
    return [parse_hn_comment(child)
            for child in json.loads(slurp(url))["children"]]

def cacher(cache_only, fn, service, arg):
    from pymemcache.client.base import Client
    import time

    mc = Client('127.0.0.1:11211')

    # Bump the version when changing sanitization, to drop old entries.
    key = "v2/%s/%s" % (service, arg)
    value = mc.get(key)
    t = 0
    fn_value = []
    if value:
        if type(value) == type(b''):
            value = value.decode('utf-8')
        t, fn_value = json.loads(value)

    if cache_only:
        return fn_value

    # cache is still fresh
    if time.time()-t < 5*60:
        return fn_value

    # check the filesystem
    this_dir = os.path.dirname(os.path.abspath(__file__))
    assert service.isalnum()
    service_dir = os.path.join(this_dir, "comment-archive", service)
    if not os.path.exists(service_dir):
        os.mkdir(service_dir)
    no_slash_arg = arg.replace("/", "_")
    assert no_slash_arg.replace("_","").isalnum()
    archive_fn = os.path.join(service_dir, no_slash_arg + ".json")
    if os.path.exists(archive_fn):
        with open(archive_fn) as inf:
            fn_value = json.loads(inf.read())
    else:
        # Fall back to pulling from the service.  Ideally we could
        # serve stale data while kicking off a background thread, but
        # we're not that sophisticated.
        save_fn = archive_fn + ".save"
        try:
            fn_value = fn(arg)
        except Exception:
            # The service is down or blocking us: serve the comments we got
            # last time it worked, if any.
            if not os.path.exists(save_fn):
                raise
            with open(save_fn) as inf:
                fn_value = json.loads(inf.read())
        else:
            # Save a backup, for when pulling from the service fails.
            if fn_value:  # Don't bother saving [].
                with open(save_fn, "w") as outf:
                    outf.write(json.dumps(fn_value))
                    outf.write("\n")

    fn_value = sanitize_comments(fn_value)
    mc.set(key, json.dumps([time.time(), fn_value]))

    return fn_value

def flatten(json_comments, parent_key=None):
    flattened = []
    for comment in json_comments:
        ts = comment[4]
        key = '%s %s' % (parent_key, ts) if parent_key else str(ts)
        if len(comment) == 5:
            flattened.append((key, comment))
        elif len(comment) == 6:
            flattened.append((key, comment[:-1]))
            flattened.extend(flatten(comment[-1], key))
        else:
            raise Exception('invalid comment %r' % comment)
    return flattened

def clean_text(s):
    s = re.sub('^(<[^>]*>)*', '', s, re.MULTILINE)
    s = s.replace('<p>', '<br><br>')
    s = s.replace('<br>', '{br}')
    s = re.sub('<[^>]*>', '', s)
    s = s.replace('{br}', '<br>')
    return s

def amp_comments(json_comments):
    return [(key,
             {'author': author,
              'source_link': source_link,
              'anchor': anchor,
              'service': anchor.split('-')[0],
              'text': '%s%s' % ('&rarr;&nbsp;' * key.count(' '),
                                clean_text(text)),
              'timestamp': timestamp})
            for key, (author, source_link, anchor, text, timestamp) in flatten(
                    json_comments)]

def service_archive(service):
    def service_helper(token):
        if token.startswith("note/"):
            token = token[len("note/"):]
        cwd = os.path.dirname(__file__)
        service_dir = os.path.join(cwd, service + '-comment-archive')
        for leaf in os.listdir(service_dir):
            if leaf.endswith('%s-%s.js' % (service, token)):
                with open(os.path.join(service_dir, leaf)) as inf:
                    return json.loads(inf.read())
        return []
    return service_helper

SERVICE_FNS = {
    'gp': service_archive('gp'),
    'fb': service_archive('fb'),
    'lw': service_lw,
    'ea': service_ea,
    'r': service_r,
    'm1': service_m1,
    'm': service_m,
    'bs': service_bs,
    'hn': service_hn}

# actually respond to the request
# raising errors here will give a 500 and put the traceback in the body
def start(environ, start_response):
    path = environ["PATH_INFO"]
    if path.startswith("/wsgi/"):
      path = path[len("/wsgi"):]

    if path.startswith("/json-comments"):
        _, path_initial, service, token = path.split("/", 3)

        service_fn = SERVICE_FNS.get(service, None)

        if path_initial == "json-comments-nocache":
            return json.dumps(sanitize_comments(service_fn(token)))

        cache_only = {"json-comments": False,
                      "json-comments-validator": False,
                      "json-comments-cached": True}[path_initial]

        if service_fn:
            response = cacher(cache_only, service_fn, service, token)
            if path_initial == 'json-comments-validator':
                status = '200 OK' if response else '404 Not Found'
                start_response(status, [('content-type', 'text/plain')])
                return ['already started', 'comments: %s' % len(response)]
            return json.dumps(cacher(cache_only, service_fn, service, token))

    elif path == "/amp-json-comments":
        query_string = environ["QUERY_STRING"]
        unsorted_comments = []
        for component in query_string.split('&'):
            service_abbr, service_token = component.split('=')
            if service_abbr not in SERVICE_FNS:
                continue
            unsorted_comments.extend(amp_comments(cacher(
                cache_only=False, fn=SERVICE_FNS[service_abbr],
                service=service_abbr, arg=service_token)))

        start_response('200 OK', [
            ('content-type', 'text/javascript'),
            ('Access-Control-Allow-Origin', '*'),
            ('AMP-Access-Control-Allow-Source-Origin',
             'https://www.jefftk.com'),
            ('Access-Control-Expose-Headers', '*')])
        return ['already started', json.dumps({'items': [
            comment for _, comment in sorted(unsorted_comments)]})]

    start_response('404 Not Found', [('content-type', 'text/plain')])
    return ['already started', 'not supported %r' % path]

def application(environ, start_response):
    raw = False
    try:
        output = start(environ, start_response)
        code = None
        if output is None:
            output = ''
        if type(output) == type([]):
          code, output = output
        if code == "already started":
          pass # nothing needs doing
        elif code == "html":
          start_response('200 OK', [('content-type', 'text/html')])
        elif code == "htmlraw":
          start_response('200 OK', [('content-type', 'text/html')])
          raw = True
        else:
          start_response('200 OK', [('content-type', 'text/javascript')])
    except Exception as e:
        output = die500(start_response, e)

    if not raw:
        output = output.encode('utf8')

    return (output, )

def server():
    from wsgiref.simple_server import make_server

    # run on port 8010
    make_server('',8010,application).serve_forever()

if __name__ == "__main__":
    #server()
    import pprint
    pprint.pprint(service_m("109320146331587306"))
