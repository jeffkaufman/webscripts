#!/bin/bash

set -o pipefail

jgit() { git --git-dir="$HOME/jtk.git" --work-tree="$HOME/jtk" "$@"; }

RSS_SOURCES="
  -s https://juliawise.net/feed/
  -s https://www.lilywise.com/posts.rss
  -s https://www.annawise.net/posts.rss
  -s https://www.norawise.com/posts.rss
  -s https://www.benkuhn.net/index.xml
  -s https://danluu.com/post/atom.xml
  -s https://www.lincolnquirk.com/feed.xml
  -s https://thingofthings.substack.com/feed.rss
  -s https://vkrakovna.wordpress.com/feed/
  -s https://chromamine.com/feeds/posts.xml
  -s https://blog.rossry.net/rss/
  -s https://evanfields.net/feed.xml
  -s https://www.cold-takes.com/rss/"

# usage: run_openring TEMPLATE OUTPUT [OPENRING_ARGS...]
#
# Writes to a temporary file and renames it into place, so that makerss.py
# never sees a partial file and we keep the old one if openring fails.
run_openring() {
  local template="$1"
  local output="$2"
  shift 2
  /home/jefftk/code/openring/openring "$@" $RSS_SOURCES < "$template" \
    | sed 's~https://danluu.com/post/atom/index.xml~https://danluu.com~g' \
    > "$output.tmp" && mv "$output.tmp" "$output"
}

# Pushing and openring spend most of their time waiting on the network,
# so run them in the background while we build the site.  This means
# makerss.py uses the current-openring.html from the previous run.
news_raw_changed=false
if ! jgit diff --quiet HEAD -- news_raw.html; then
  news_raw_changed=true
  (jgit commit -q -m "Update news_raw.html" -- news_raw.html && jgit push --quiet) &
fi
run_openring /home/jefftk/code/openring/in-small.html \
  /home/jefftk/jtk/current-openring.html &
run_openring /home/jefftk/code/openring/in-big.html \
  /home/jefftk/jtk/ring.html -n 100 -p 5 -l 500 &

/home/jefftk/code/webscripts/makerss.py && echo "rss made" && \
  /home/jefftk/bin/reverserss.py && echo "done"
status=$?

wait

# This is all cpu, so there's no benefit to running it in the background.
if $news_raw_changed; then
  jgit gc --quiet
fi

exit $status
