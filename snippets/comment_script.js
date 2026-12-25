var last_visit = document.cookie.replace(/(?:(?:^|.*;\s*)jtk_last_visit\s*\=\s*([^;]*).*$)|^.*$/, "$1");
var current_time = new Date().getTime();
var one_year_gmt_str = new Date(current_time + 31536000000).toGMTString();
document.cookie = "jtk_last_visit=" + current_time +
                          "; path=" + window.location.pathname +
                       "; expires=" + one_year_gmt_str;

function ajaxJsonRequest(url, callback) {
  function createRequestObject() {
    var tmpXmlHttpObject;
    if (window.XMLHttpRequest) {
        // Mozilla, Safari would use this method ...
        tmpXmlHttpObject = new XMLHttpRequest();
    } else if (window.ActiveXObject) {
        // IE would use this method ...
        tmpXmlHttpObject = new ActiveXObject("Microsoft.XMLHTTP");
    }
    return tmpXmlHttpObject;
  }
  var http = createRequestObject();

  //make a connection to the server ... specifying that you intend to make a GET request
  //to the server. Specifiy the page name and the URL parameters to send
  http.open('get', url);
  http.onreadystatechange = function() {
    // There's no response if they leave the page while it's loading.
    if(http.readyState == 4 && http.responseText){
      callback(JSON.parse(http.responseText));
    }
  }
  http.send(null);
}

all_comments = {};
quote_threshold = 8;
quoting= {}
dictionary = {}

function canonical_wordlist(s) {
  return (s.replace(/&[^ ;]+;/g, '')
           .replace(/<[^> ]+>/g, '')
           .toLowerCase()
           .replace(/\s+/g, ' ')
           .replace(/[^a-z0-9 ]/g, '')
           .trim()
           .split(" "));
}

function wordlist_phrases(words) {
  var phrases = [];
  for (var i = 0 ; i + quote_threshold <= words.length ; i++) {
    var phrase = [];
    for (var j = 0 ; j < quote_threshold ; j++) {
      phrase.push(words[i+j]);
    }
    phrases.push(phrase.join(" "));
  }
  return phrases;
}

// When I serialize a post into a thread on bluesky or mastodon my own
// replies come back as comments, which is silly: they're just the post you
// already read.  Identify them so we can leave them out.

// Only the services where I thread; add more if that changes.
var me_by_service = {
  'bluesky': 'Jeff Kaufman',
  'mastodon': 'Jeff Kaufman'};

function is_me(comment) {
  // name, ..., service
  return comment[0] == me_by_service[comment[6]];
}

var post_phrases = null;

// The post's phrases, as a hash, so echoes_post can just look them up.
function get_post_phrases() {
  if (post_phrases === null) {
    post_phrases = {};
    var pt = document.getElementsByClassName("pt")[0];
    if (pt) {
      var phrases = wordlist_phrases(canonical_wordlist(pt.textContent));
      for (var i = 0 ; i < phrases.length ; i++) {
        post_phrases[phrases[i]] = true;
      }
    }
  }
  return post_phrases;
}

// Is this comment (close to) a chunk of the post itself?
function echoes_post(text) {
  var in_post = get_post_phrases();
  var phrases = wordlist_phrases(canonical_wordlist(text));
  if (!phrases.length) {
    // Too short to say anything with confidence.
    return false;
  }
  var matches = 0;
  for (var i = 0 ; i < phrases.length ; i++) {
    if (in_post[phrases[i]]) {
      matches += 1;
    }
  }
  // Allow for light editing to fit the service's length limit.
  return matches * 2 >= phrases.length;
}

// Drop the comments that are just me reading the post out loud.  A chunk is
// only dropped if everyone from the top of the thread down to it is me, and
// nobody else replied to that specific chunk: if someone did reply to it we
// need to keep it as context for their reply.  Replies to a dropped chunk
// move up into its place.
function hide_serialized_post(comments) {
  function has_outside_reply(comment) {
    var children = comment[5];
    for (var i = 0 ; i < children.length ; i++) {
      if (!is_me(children[i])) {
        return true;
      }
    }
    return false;
  }

  function walk(comments, all_mine) {
    var kept = [];
    for (var i = 0 ; i < comments.length ; i++) {
      var comment = comments[i];
      var mine = all_mine && is_me(comment);
      // Check for replies before walking, since walking promotes replies to
      // deeper chunks up into this comment's children.
      var replied_to = has_outside_reply(comment);
      comment[5] = walk(comment[5], mine);

      if (mine && !replied_to && echoes_post(comment[3])) {
        kept = kept.concat(comment[5]);
      } else {
        kept.push(comment);
      }
    }
    return kept;
  }

  return walk(comments, true);
}

function build_phrase_dictionary_for_comment(comment, index) {
  var phrases = wordlist_phrases(canonical_wordlist(comment));
  for (var i = 0 ; i < phrases.length ; i++) {
    var phrase = phrases[i];
    if (!dictionary[phrase]) {
      dictionary[phrase] = [];
    }
    dictionary[phrase].push(index);
  }
}

function build_phrase_dictionary(comments) {
  dictionary = {}
  for (var i = 0 ; i < comments.length; i++) {
    build_phrase_dictionary_for_comment(comments[i][3], i);
  }
  for (var phrase in dictionary) {
    if (dictionary[phrase].length < 2) {
      delete dictionary[phrase];
    }
  }
}

function find_quotes(comments) {
  build_phrase_dictionary(comments);

  // hash from quoter index to hash from quotee index to first quoted phrase
  var found_quotes = {};

  for (var phrase in dictionary) {
    var indexes = dictionary[phrase];
    var first = indexes[0];
    for (var i = 1 ; i < indexes.length ; i++) {
      var index = indexes[i];
      if (index != first) {
        if (!found_quotes[index]) {
          found_quotes[index] = {};
        }
        if (!found_quotes[index][first]) {
          found_quotes[index][first] = phrase;
        }
      }
    }
  }
  quoting = {};
  not_quoting = {}
  for (var i = 0 ; i < comments.length ; i++) {
    if (found_quotes[i]) {
      var quoted_comments_count = 0;
      var earlier_index = -1;

      // only give comments that quote exactly one earlier comment
      for (var x in found_quotes[i]) {
        quoted_comments_count += 1;
        earlier_index = x;
      }
      if (quoted_comments_count == 1) {
        quoting[i] = earlier_index;
      } else {
        if (!not_quoting[i]) {
          not_quoting[i] = [];
        }
        not_quoting[i].push([earlier_index, quoted_comments_count, found_quotes[i]]);
      }
    }
  }
}

function add_space_for_children(comments) {
  var new_comments = [];
  for (var i = 0 ; i < comments.length ; i++) {
    new_comments[i] = [];
    for (var j = 0 ; j < comments[i].length; j++) {
      new_comments[i].push(comments[i][j]);
    }
    if (new_comments[i].length == 5) {
      // server didn't leave a space for children; add one
      new_comments[i].push([]);
    }
  }
  return new_comments;
}

function nest(comments) {
  find_quotes(comments);
  // iterate backwards to make deletions safe
  for (var i = comments.length - 1 ; i >= 0 ; i--) {
    if (quoting[i]) {
      var earlier_index = quoting[i];
      comments[earlier_index][5].splice(0, 0, comments[i]);
      comments.splice(i,1);
    }
  }

  return comments;
}

function display_posts(comments) {
  return display_posts_helper(nest(comments));
}

function google_plus_color(i) {
  if (i % 6 == 0) {
    return '#004bf5';
  } else if (i % 6 == 1) {
    return '#e61b31';
  } else if (i % 6 == 2) {
    return '#feb90d';
  } else if (i % 6 == 3) {
    return '#004bf5';
  } else if (i % 6 == 4) {
    return '#e61b31';
  } else {
    return '#00930e';
  }
}

function service_abbr(service) {
  if (service == "google plus") {
    return 'g+';
  } else if (service == "lesswrong") {
    return 'lw';
  } else if (service == "the EA Forum") {
    return 'ea';
  } else if (service == "hacker news") {
    return 'hn';
  } else if (service == "facebook") {
    return 'fb';
  } else {
    return service;
  }
}

function friendly_ts(ts) {
  var now = Date.now() / 1000;
  var delta = now - ts;
  if (delta <= 60) {
    return Math.round(delta) + "s";
  }
  delta /= 60;
  if (delta <= 60) {
    return Math.round(delta) + "m";
  }
  delta /= 60;
  if (delta <= 24) {
    return Math.round(delta) + "h";
  }
  delta /= 24;
  if (delta <= 365) {
    if (delta < 45) {
      return Math.round(delta) + "d";
    } else {
      return Math.round(delta/30) + "m";
    }
  }
  delta /= 365;
  if (delta <= 100) {
    return Math.round(delta) + "y";
  }
  delta /= 100;
  return Math.round(delta) + "c";
}

function display_posts_helper(comments) {
  var h = ""
  for (var i = 0; i < comments.length; i++) {
    // h += "<hr>";
    // name, user_link, anchor, message, children
    var name = comments[i][0];
    var user_link = comments[i][1];
    var anchor = comments[i][2];
    var message = comments[i][3];
    var ts = comments[i][4];
    var children = comments[i][5];
    var service = comments[i][6];

    if (message.includes('https://') && !message.includes('<')) {
      message = message.replace(
        /https:\/\/([^ ,!;:]*[^.,!;:])/g,
        '<a href="https://$1">$1</a>');
    }

    h += "<div class=comment id='" + anchor + "' ts=" + ts +
      " data-service='" + service + "'>";
    if (service == native_service) {
      h += native_header(anchor, name, ts);
    } else {
      h += "<a href='" + user_link + "'>" + name + "</a> (";
      if (ts > 1) {
        h += friendly_ts(ts) + ", ";
      }
      h += "via " +  service_abbr(service) + "):";
    }
    h += "<a href='#" + anchor + "' class=commentlink>link</a>";
    h += comment_actions(anchor, service);
    h += "<div";
    if (last_visit.length > 0 && ts > last_visit/1000) {
      h += " class=newcomment";
    }
    h += ">";
    h += "<p>" + message + "</p>";
    h += "</div></div>";

    if (children.length > 0) {
      h += "<div class=\"comment-thread\">";
      h += display_posts_helper(children);
      h += "</div>";
    }
  }
  return h;
}

function gotComments(serviceName, response) {
  all_comments[serviceName] = add_space_for_children(response);
  redrawComments();
  if (window.location.hash && window.location.hash.length > 0) {
    var s = window.location.hash;
    var highlighted_comment = document.getElementById(s.replace('#', ''));
    // Links to #comments are for the comment box, which doesn't move.
    if (s != "#comments") {
      window.location.hash = "";
      window.location.hash = s;
      if (highlighted_comment) {
        highlighted_comment.className += " highlighted";
      }
    }
  }
}

function deep_copy(x) {
  return JSON.parse(JSON.stringify(x));
}

function recursively_add_service(c, service) {
  c.push(service);
  var children = c[5];
  for (var i = 0 ; i < children.length ; i++) {
    recursively_add_service(children[i], service);
  }
}

function all_comments_sorted() {
  var comments = [];
  for (var service in all_comments) {
    for (var i = 0 ; i < all_comments[service].length ; i++) {
      var comment_copy = deep_copy(all_comments[service][i]);
      recursively_add_service(comment_copy, service);
      comments.push(comment_copy);
    }
  }
  comments = drop_deleted(attach_native_replies(comments));
  comments = hide_serialized_post(comments);

  var ts_comment = [];
  for (var i = 0 ; i < comments.length ; i++) {
    ts_comment.push([comments[i][4], comments[i]]);
  }
  ts_comment = ts_comment.sort();
  var c = [];
  for (var i = 0 ; i < ts_comment.length ; i++) {
    c.push(ts_comment[i][1]);
  }
  return c;
}

function redrawComments() {
  var d = document.getElementById("comments");
  var h = "<div class=\"comment-thread\">";
  h += display_posts(all_comments_sorted());
  window.acs = all_comments_sorted();
  window.dictionary = dictionary;
  window.quoting = quoting;
  h += "</div>";
  var focus = save_form_focus();
  d.innerHTML=h;
  place_comment_forms(d, focus);
}

function pullComments(wsgiUrl, serviceName) {
  service_ids[serviceName] = wsgiUrl.split("/")[3];
  ajaxJsonRequest(wsgiUrl.replace("json-comments", "json-comments-cached"), function(response) {
    gotComments(serviceName, response);
    ajaxJsonRequest(wsgiUrl, function(response) {
      gotComments(serviceName, response);
    });
  });
}

// Comments left directly on the blog.  Reading them is just fetching a static
// file; see blog_comments.py for the server side.

var native_service = "jt";
var native_slug = null;    // which post this is, once setupNativeComments runs
var native_comments = {};  // anchor -> comment as sent by the server
var service_ids = {};      // "hacker news" -> "hn"
var me = {};               // who's logged in, if anyone
var top_form = null;       // always there, once we know who's logged in
var reply_forms = {};      // anchor of parent -> open reply form
var edit_forms = {};       // anchor of comment -> open form for editing it

function escape_html(s) {
  return s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
          .replace(/"/g, '&quot;').replace(/'/g, '&#x27;');
}

function native_header(anchor, name, ts) {
  var comment = native_comments[anchor];
  var h = "<b>" + name + "</b> (" + (comment.author ? "author, " : "") +
      friendly_ts(ts) + (comment.edited ? ", edited" : "") + "):";
  if (comment.detached) {
    // We couldn't find what this is replying to, so say what it was.
    var parent_name = escape_html(comment.parent.name);
    h += "<br><i>replying to " + (comment.parent.link ?
      "<a rel=nofollow href='" + escape_html(comment.parent.link) + "'>" +
      parent_name + "</a>" : parent_name) + "</i> ";
  }
  return h;
}

function writing_reply_to(anchor) {
  return !!(reply_forms[anchor] || (me.uid && load_drafts()[anchor]));
}

function comment_actions(anchor, service) {
  if (!native_slug) {
    return "";
  }
  var comment = service == native_service ? native_comments[anchor] : null;
  if (comment && comment.deleted && !writing_reply_to(anchor)) {
    return "";  // deleted, so don't invite new replies
  }
  var actions = ["reply"];
  var mine = comment && (me.mine || []).indexOf(comment.id) != -1;
  if (mine && !comment.deleted) {
    actions.push("edit", "delete");
  }
  var h = actions.map(function(action) {
    return " <a href='#' class=commentaction data-action=" + action + ">" +
      action + "</a>";
  }).join("");
  if (comment && !comment.deleted && me.admin && !mine) {
    h += " <a class=commentaction href='" + escape_html(
      me.admin + "/moderate?post=" + encodeURIComponent(native_slug) +
      "&id=" + comment.id) + "'>moderate</a>";
  }
  return h;
}

// Move replies under what they're replying to, whatever service that's on.
function attach_native_replies(comments) {
  var by_key = {};
  function index(comment) {
    by_key[(service_ids[comment[6]] || comment[6]) + "/" +
           comment[2]] = comment;
    comment[5].forEach(index);
  }
  comments.forEach(index);

  return comments.filter(function(comment) {
    if (comment[6] != native_service) {
      return true;
    }
    var native_comment = native_comments[comment[2]];
    var parent = native_comment.parent;
    if (!parent) {
      return true;
    }
    var found = by_key[parent.service + "/" +
                       (parent.service == native_service ? "jt-" : "") +
                       parent.id];
    native_comment.detached = !found && parent.service != native_service;
    if (found) {
      found[5].push(comment);
    }
    return !found;
  });
}

// Deleted comments are only worth showing if there's something under them:
// replies, their own reply that's waiting for review, or one being written.
function drop_deleted(comments) {
  return comments.filter(function(comment) {
    comment[5] = drop_deleted(comment[5]);
    var native_comment = comment[6] == native_service &&
        native_comments[comment[2]];
    return !native_comment || !native_comment.deleted || comment[5].length ||
      writing_reply_to(comment[2]) ||
      (me.held && me.held.parent &&
       me.held.parent.service == native_service &&
       me.held.parent.id == native_comment.id);
  });
}

function pull_native_comments(callback) {
  // no-cache means revalidate, so people see their own comment immediately.
  fetch("/comments/data/" + native_slug + ".json", {cache: "no-cache"})
    .then(function(response) { return response.json(); })
    .then(function(comments) {
      native_comments = {};
      gotComments(native_service, comments.map(function(comment) {
        var anchor = "jt-" + comment.id;
        native_comments[anchor] = comment;
        return [escape_html(comment.name), "#" + anchor, anchor, comment.html,
                comment.ts, []];
      }));
      if (callback) {
        callback();
      }
    });
}

// Calls back with the response, which has .error if anything went wrong.
function comments_api(path, data, callback) {
  fetch("/comments/" + path, {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(data)
  }).then(function(response) {
    return response.json();
  }).catch(function() {
    return {error: "Couldn't reach the server."};
  }).then(callback);
}

function pull_me(callback) {
  if (document.cookie.indexOf("jt_commenter=1") == -1) {
    callback();  // not logged in, so don't bother the server
    return;
  }
  fetch("/comments/me?post=" + encodeURIComponent(native_slug))
    .then(function(response) { return response.json(); })
    .catch(function() { return {}; })
    .then(function(response) {
      me = response;
      callback();
    });
}

// Drafts survive closing the tab, and anything going wrong.  Each post has a
// hash from what's being replied to ("" for the top of the page) to its draft.
function load_drafts() {
  try {
    return JSON.parse(localStorage.getItem("jt_drafts:" + native_slug)) || {};
  } catch (e) {
    return {};
  }
}

function save_draft(parent, draft) {
  var drafts = load_drafts();
  var key = parent ? parent.anchor : "";
  if (draft) {
    drafts[key] = draft;
  } else {
    delete drafts[key];
  }
  try {
    localStorage.setItem("jt_drafts:" + native_slug, JSON.stringify(drafts));
  } catch (e) {
    // Private browsing or full; drafts are only a convenience.
  }
}

// Remember which form they were using, to bring them back to it.
function log_in(parent) {
  try {
    sessionStorage.setItem("jt_login", JSON.stringify(
      {slug: native_slug, parent: parent}));
  } catch (e) {
    // They'll have to find their place again.
  }
  window.location = "/comments/login?post=" + encodeURIComponent(native_slug);
}

// If they've just logged in, which form they were using.
function take_login() {
  try {
    var login = JSON.parse(sessionStorage.getItem("jt_login"));
    sessionStorage.removeItem("jt_login");
    return login && login.slug == native_slug && me.uid ? login : null;
  } catch (e) {
    return null;
  }
}

function make_element(tag, properties, children) {
  var element = document.createElement(tag);
  for (var key in properties) {
    element[key] = properties[key];
  }
  (children || []).forEach(function(child) {
    element.append(child);
  });
  return element;
}

// Lets people choose whether to show their full name.  We always show what
// that will look like, since the first word might not be what they expect.
function make_name_choice(checked) {
  var first = me.name ? me.name.split(" ")[0] : "";
  var name = make_element("span");
  function update() {
    name.textContent = checkbox.checked ? first : me.name;
  }
  var checkbox = make_element("input", {
    type: "checkbox", checked: !!checked && first != me.name,
    onchange: update});
  update();
  return {checkbox: checkbox, name: name, row: make_element(
    "div", {hidden: first == me.name}, [make_element("label", {}, [
      checkbox, " only show my first name"])])};
}

// parent is null, or {service, id, anchor, name, service_name, link}
// draft is null, or {text, started, first_name_only}
function make_comment_form(parent, draft) {
  var started = draft ? draft.started : Date.now();
  // The server only holds one comment per person.  While that's waiting don't
  // invite them to write another, but do keep showing anything they've started.
  var can_write = me.uid && (!me.held || (draft && draft.text.trim()));

  var text = make_element("textarea", {
    rows: 6, maxLength: 10000, value: draft ? draft.text : ""});
  text.setAttribute("aria-label", parent ? "Reply" : "Comment");
  var notify = make_element("input", {type: "checkbox", checked: me.notify});
  var name_choice = make_name_choice(
    draft && draft.first_name_only !== undefined ?
      draft.first_name_only : me.first_name_only);
  // Hidden from people; bots fill it in.
  var website = make_element("input", {
    name: "website", tabIndex: -1, autocomplete: "off"});
  var trap = make_element("div", {className: "commenttrap"}, [website]);
  trap.setAttribute("aria-hidden", "true");
  var submit = make_element("button", {
    textContent: me.uid ? "Post" : "Log in with Google to " +
      (parent ? "reply" : "comment"), disabled: !!me.held});
  var message = make_element("p", {className: "commentmessage"});
  message.setAttribute("role", "status");

  var log_out_link = make_element("small", {}, [make_element("a", {
    href: "#", textContent: "log out", onclick: log_out})]);

  var parts = [];
  if (parent && parent.service != native_service) {
    parts.push(make_element("small", {}, [
      "If you want " + parent.name + " to see this, reply ",
      make_element("a", {href: parent.link, textContent: "on " +
                         parent.service_name}),
      " instead."]));
  }
  if (can_write) {
    parts.push(
      text, trap,
      make_element("div", {}, ["Posting as ", name_choice.name, " ",
                                log_out_link]),
      name_choice.row,
      make_element("div", {}, [make_element("label", {}, [
        notify, " email me about replies"])]));
    if (me.held) {
      parts.push(make_element("div", {}, [make_element("small", {}, [
        "Your first comment is still waiting for review.  Once it's " +
        "approved you can post this; until then it's saved in this browser."
      ])]));
    } else if (!me.approved) {
      parts.push(make_element("div", {}, [make_element("small", {}, [
        "Since you haven't commented before, your comment will be held for " +
        "review before it shows up.  I usually get to these within a day."
      ])]));
    }
  } else if (me.uid) {
    parts.push(make_element("div", {}, [make_element("small", {}, [
      "Your first comment is still waiting for review; once it's approved " +
      "you can post more. ", log_out_link])]));
  }
  if (can_write || !me.uid) {
    parts.push(submit, " ");
  }
  if (parent) {
    parts.push(make_element("button", {
      type: "button", textContent: "Close", onclick: function() {
        // Any draft is still saved, for if they reopen it.
        delete reply_forms[parent.anchor];
        redrawComments();
      }}), " ");
  }
  parts.push(message);

  function remember() {
    save_draft(parent, text.value.trim() ? {
      parent: parent, text: text.value, started: started,
      first_name_only: name_choice.checkbox.checked} : null);
  }

  var element = make_element("form", {
    className: "commentform",
    oninput: remember,
    onsubmit: function() {
      if (!me.uid) {
        log_in(parent);
        return false;
      }
      remember();
      submit.disabled = true;
      message.textContent = "Posting...";
      comments_api("post", {
        slug: native_slug,
        parent: parent && {service: parent.service, id: parent.id},
        text: text.value,
        notify: notify.checked,
        first_name_only: name_choice.checkbox.checked,
        website: website.value,
        seconds: (Date.now() - started) / 1000
      }, function(response) {
        submit.disabled = false;
        if (response.error) {
          message.textContent = response.error;
          return;
        }
        save_draft(parent, null);
        if (parent) {
          delete reply_forms[parent.anchor];
        } else {
          top_form = null;
        }
        pull_me(function() {
          remake_comment_forms();
          pull_native_comments(function() {
            var posted = document.getElementById("jt-" + response.id);
            if (posted) {
              posted.className += " highlighted";
            } else {
              posted = document.getElementById("comment-held");
            }
            if (posted) {
              posted.scrollIntoView({block: "nearest"});
            }
          });
        });
      });
      return false;
    }}, parts);

  return {element: element, text: text, parent: parent, started: started,
          name_choice: name_choice};
}

// The server makes comments' html from plain text; this gets the text back.
function native_comment_text(comment) {
  var element = make_element("div", {innerHTML: comment.html});
  element.querySelectorAll("br").forEach(function(br) {
    br.replaceWith("\n");
  });
  return Array.from(element.children).map(function(paragraph) {
    return paragraph.textContent;
  }).join("\n\n");
}

function open_edit_form(anchor) {
  if (!edit_forms[anchor]) {
    edit_forms[anchor] = make_edit_form(anchor);
    redrawComments();
  }
  edit_forms[anchor].text.focus();
}

function make_edit_form(anchor) {
  var comment = native_comments[anchor];
  var text = make_element("textarea", {
    rows: 6, maxLength: 10000, value: native_comment_text(comment)});
  text.setAttribute("aria-label", "Edit comment");
  var name_choice = make_name_choice(
    comment.name != me.name && comment.name == me.name.split(" ")[0]);
  var submit = make_element("button", {textContent: "Save"});
  var message = make_element("p", {className: "commentmessage"});
  message.setAttribute("role", "status");

  function close() {
    delete edit_forms[anchor];
    redrawComments();
  }

  var element = make_element("form", {
    className: "commentform",
    onsubmit: function() {
      submit.disabled = true;
      message.textContent = "Saving...";
      comments_api("edit", {
        slug: native_slug, id: comment.id, text: text.value,
        first_name_only: name_choice.checkbox.checked
      }, function(response) {
        submit.disabled = false;
        message.textContent = response.error || "";
        if (!response.error) {
          pull_native_comments(close);
        }
      });
      return false;
    }}, [
      text, make_element("div", {}, ["Shown as ", name_choice.name]),
      name_choice.row, submit, " ",
      make_element("button", {
        type: "button", textContent: "Cancel", onclick: close}),
      message]);
  return {element: element, text: text};
}

// What the forms look like depends on who's logged in, so make them again when
// that changes, keeping what's been written.
function remake_comment_forms() {
  function remake(form) {
    return make_comment_form(form.parent, {
      text: form.text.value, started: form.started,
      // Without anything written, start from their usual choice.
      first_name_only: form.text.value.trim() ?
        form.name_choice.checkbox.checked : undefined});
  }
  top_form = top_form ? remake(top_form) :
    make_comment_form(null, load_drafts()[""]);
  for (var anchor in reply_forms) {
    reply_forms[anchor] = remake(reply_forms[anchor]);
  }
  redrawComments();
}

function open_reply_form(parent) {
  if (!reply_forms[parent.anchor]) {
    reply_forms[parent.anchor] = make_comment_form(
      parent, load_drafts()[parent.anchor]);
    redrawComments();
  }
  reply_forms[parent.anchor].text.focus();
}

function log_out() {
  comments_api("logout", {}, function() {
    me = {};
    edit_forms = {};
    reply_forms = {};  // any drafts are still saved for when they're back
    remake_comment_forms();
  });
  return false;
}

// Comments get redrawn whenever a service responds, which can be while
// someone is typing.  We move the same forms into the new page, so what's in
// them is safe, but we need to put the cursor back.
function save_form_focus() {
  var active = document.activeElement;
  if (!active || !active.closest(".commentform")) {
    return null;
  }
  return {element: active, start: active.selectionStart,
          end: active.selectionEnd, scroll: active.scrollTop};
}

// Their comment that's waiting for review goes where it will be once it's
// approved, if it's a reply, and otherwise at the top.
function place_held_comment(top, held) {
  var element = make_element("div", {id: "comment-held", className: "comment"}, [
    make_element("b", {textContent: held.name}),
    " (" + friendly_ts(held.ts) + "): ",
    make_element("small", {}, [make_element("i", {
      textContent: "only you can see this until it's been reviewed"})]),
    make_element("div", {innerHTML: held.html})]);
  var parent = held.parent && document.getElementById(
    (held.parent.service == native_service ? "jt-" : "") + held.parent.id);
  if (!parent) {
    top.append(element);
    return;
  }
  var replies = parent.nextElementSibling;
  if (!replies || !replies.classList.contains("comment-thread")) {
    replies = make_element("div", {className: "comment-thread"});
    parent.after(replies);
  }
  replies.append(element);
}

function place_comment_forms(d, focus) {
  if (!top_form) {
    return;
  }
  var top = make_element("div", {}, [top_form.element]);
  d.prepend(top);

  if (me.held && me.held.slug == native_slug) {
    place_held_comment(top, me.held);
  }
  for (var anchor in edit_forms) {
    var comment = document.getElementById(anchor);
    if (comment) {
      // In place of what it says now.
      comment.querySelector(":scope > div").replaceWith(
        edit_forms[anchor].element);
    }
  }
  for (var anchor in reply_forms) {
    var form = reply_forms[anchor];
    var target = document.getElementById(anchor);
    if (target) {
      target.append(form.element);
    } else if (all_comments[form.parent.service_name]) {
      // What they're replying to has gone away.  Don't lose what they wrote.
      top.append(make_element("div", {}, [
        "Your reply to " + form.parent.name + ", whose comment is gone:",
        form.element]));
    }  // otherwise it's still loading
  }
  if (focus) {
    focus.element.focus({preventScroll: true});
    if (typeof focus.start == "number") {
      focus.element.setSelectionRange(focus.start, focus.end);
    }
    focus.element.scrollTop = focus.scroll;
  }
  if (form_to_show) {
    form_to_show.element.scrollIntoView({block: "center"});
    form_to_show.text.focus({preventScroll: true});
  }
}

// After logging in, bring people back to the form they were using.  Loading
// other comments moves it around, so keep it in view until they do something.
var form_to_show = null;
["wheel", "touchstart", "mousedown", "keydown"].forEach(function(type) {
  window.addEventListener(type, function() {
    form_to_show = null;
  }, {passive: true});
});

function handle_comment_click(e) {
  var action = e.target.dataset && e.target.dataset.action;
  if (!action) {
    return;
  }
  e.preventDefault();
  var element = e.target.closest(".comment");
  var anchor = element.id;
  var service_name = element.dataset.service;
  var comment = native_comments[anchor];
  if (action == "reply") {
    var name = element.querySelector("a, b");
    open_reply_form({
      service: service_ids[service_name] || service_name,
      id: comment ? comment.id : anchor,
      anchor: anchor,
      name: comment ? comment.name : name.textContent,
      service_name: service_name,
      link: comment ? "#" + anchor : name.href});
    return;
  }

  if (action == "edit") {
    open_edit_form(anchor);
    return;
  }

  if (confirm("Delete this comment?")) {
    delete edit_forms[anchor];
    comments_api("delete", {
      slug: native_slug, id: comment.id
    }, function(response) {
      if (response.error) {
        alert(response.error);
      }
      pull_native_comments();
    });
  }
}

function setupNativeComments(slug) {
  native_slug = slug;
  document.getElementById("comments").addEventListener(
    "click", handle_comment_click);
  pull_me(function() {
    var login = take_login();
    var drafts = load_drafts();
    top_form = make_comment_form(null, drafts[""]);
    if (me.uid) {
      for (var anchor in drafts) {
        if (anchor) {
          reply_forms[anchor] = make_comment_form(
            drafts[anchor].parent, drafts[anchor]);
        }
      }
    }
    if (login) {
      var parent = login.parent;
      if (parent && !reply_forms[parent.anchor]) {
        reply_forms[parent.anchor] = make_comment_form(parent, null);
      }
      form_to_show = parent ? reply_forms[parent.anchor] : top_form;
    }
    redrawComments();
    pull_native_comments();
  });
}
