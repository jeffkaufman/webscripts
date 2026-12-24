#!/usr/bin/env python3
"""Check that comments from other services are still showing up on the blog.

Run daily from cron with MAILTO set.  Prints only when there's something worth
an email: a service that has failed two runs in a row, a monthly reminder while
it stays broken, or a recovery.

Usage: comment_canary.py STATE_FILE
"""

import json
import os
import sys
import urllib.error
import urllib.request

URL = "https://www.jefftk.com/wsgi/json-comments-nocache/%s/%s"

# Old posts that should always have comments.  Not included, because they're
# known not to work: reddit (r) blocks us, and schelling.pt (m1) is down.
CANARIES = {
    "bs": "3mu6uq3gpkk2l",
    "ea": "rqg7PRYTvCf74TRyG",
    "fb": "819765171902",
    "gp": "TJ8VgTzBKCD",
    "hn": "50642977",
    "lw": "posts/eNzJeudMaGZZ9KpQ9",
    "m": "109651304057433868",
}

ALERT_AFTER = 2
REMIND_EVERY = 30


def check(service, token):
    """Returns a description of what's wrong, or None if all is well."""
    try:
        with urllib.request.urlopen(URL % (service, token), timeout=90) as r:
            comments = json.load(r)
    except urllib.error.HTTPError as e:
        # The comment server puts the exception on the first line.
        body = e.read().decode("utf-8", "replace")
        return "%s: %s" % (e, body.split("\n")[0][:200])
    except Exception as e:
        return repr(e)
    return None if comments else "no comments returned"


def update(failures, results):
    """Updates failures, consecutive counts by service; returns messages."""
    messages = []
    for service, problem in sorted(results.items()):
        count = failures.get(service, 0)
        if problem:
            count += 1
            failures[service] = count
            if count >= ALERT_AFTER and (
                    count - ALERT_AFTER) % REMIND_EVERY == 0:
                messages.append("%s: failing for %s runs: %s\n  %s" % (
                    service, count, problem,
                    URL % (service, CANARIES[service])))
        else:
            if count >= ALERT_AFTER:
                messages.append("%s: working again" % service)
            failures.pop(service, None)
    return messages


def start(state_fname):
    failures = {}
    if os.path.exists(state_fname):
        with open(state_fname) as inf:
            failures = json.load(inf)

    messages = update(failures, {
        service: check(service, token)
        for service, token in CANARIES.items()})

    # Before saving, so if the disk is full we still hear about problems.
    if messages:
        print("Blog comment import status:\n\n%s" % "\n".join(messages))

    with open(state_fname + ".tmp", "w") as outf:
        json.dump(failures, outf)
    os.replace(state_fname + ".tmp", state_fname)


if __name__ == "__main__":
    start(*sys.argv[1:])
