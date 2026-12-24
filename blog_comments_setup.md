# Setting up blog comments on a server

How `blog_comments.py` is set up on `ps`, in case it needs to be recreated.
How it works is described at the top of that file.  Copied from the server on
2026-12-24: if you change something there, change it here too.

Not included, because this is public:

* `config.json`, which has the Google client secret
* the SES username and password

## Data and user

`~/blog-comments` has everything: comments, people, `config.json`, and the
secret that signs logins.  Restore it from a backup of the home directory if
there is one.  Otherwise create `config.json` with the keys listed at the top
of `blog_comments.py`; the rest is created when it's needed.

It runs as its own user, and jefftk's group can read everything, for backups:

```
sudo apt install uwsgi-plugin-python3 postfix certbot python3-certbot-nginx
sudo useradd --system --no-create-home --home-dir ~jefftk/blog-comments \
    --shell /usr/sbin/nologin blogcomments

mkdir -p ~jefftk/blog-comments
cd ~jefftk/blog-comments
sudo mkdir -p posts users held banned public
sudo chown -R blogcomments:jefftk .
sudo find . -type f -exec chmod 640 {} +
sudo find public -type f -exec chmod 644 {} +
sudo chmod 2751 .
sudo chmod 2750 posts users held banned
sudo chmod 2755 public
```

nginx serves `public/` itself, so `~jefftk` needs to be mode 755 or 711.

## Google

https://console.cloud.google.com, project `jefftk-com-comments`.  The OAuth
client needs both of these redirect URIs:

* `https://www.jefftk.com/comments/callback`
* `https://comments-admin.jefftk.com/callback`

If you lose the client secret, make a new one there and put it in
`config.json`.

## Service

`/etc/systemd/system/uwsgi-blog-comments.service`:

```
# Comments left directly on the blog.  See ~jefftk/webscripts/blog_comments.py
[Unit]
Description=uWSGI blog comments
After=network.target postfix.service

[Service]
User=blogcomments
Group=blogcomments
UMask=0022
Environment=BLOG_COMMENTS_DIR=/home/jefftk/blog-comments
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=/usr/bin/uwsgi_python3 --socket 127.0.0.1:7097 --wsgi-file /home/jefftk/webscripts/blog_comments.py --threads 8 --disable-logging --need-app
Restart=always
RestartSec=5
KillSignal=SIGQUIT
Type=notify
NotifyAccess=all

# It can only see what it needs.
NoNewPrivileges=yes
CapabilityBoundingSet=
ProtectSystem=strict
ProtectHome=tmpfs
BindPaths=/home/jefftk/blog-comments
BindReadOnlyPaths=/home/jefftk/webscripts
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
MemoryMax=300M

[Install]
WantedBy=multi-user.target
```

```
sudo systemctl daemon-reload
sudo systemctl enable --now uwsgi-blog-comments
```

After pulling a new version of `blog_comments.py` into `~/webscripts`:

```
sudo systemctl restart uwsgi-blog-comments
```

## nginx

In the `http` block:

```
# For /comments/ on www.jefftk.com.
limit_req_zone $binary_remote_addr zone=blog_comments:1m rate=2r/s;
```

In the `server` block for `www.jefftk.com`:

```
# Comments left directly on the blog.  Reading them is a static file;
# posting and moderating go to webscripts/blog_comments.py
location ^~ /comments/data/ {
    alias /home/jefftk/blog-comments/public/;
    error_page 404 = @no_comments;
}
location @no_comments {
    default_type application/json;
    return 200 "[]";
}
location = /comments {
    limit_req zone=blog_comments burst=20 nodelay;
    limit_req_status 429;
    include uwsgi_params;
    uwsgi_pass 127.0.0.1:7097;
}
location ^~ /comments/ {
    limit_req zone=blog_comments burst=20 nodelay;
    limit_req_status 429;
    client_max_body_size 128k;
    include uwsgi_params;
    uwsgi_pass 127.0.0.1:7097;
}
```

`comments-admin.jefftk.com` needs a DNS A record for this server.  Start with
only its port 80 block, because the other needs a certificate:

```
sudo certbot certonly --nginx -d comments-admin.jefftk.com \
    --cert-name comments-admin.jefftk.com \
    --deploy-hook "systemctl reload nginx"
```

Then, also in the `http` block:

```
# Moderating blog comments: webscripts/blog_comments.py.  Separate from www
# so that nothing running there can do it.
server {
    server_name comments-admin.jefftk.com;
    listen 443 ssl;
    ssl_certificate /etc/letsencrypt/live/comments-admin.jefftk.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/comments-admin.jefftk.com/privkey.pem;
    include /etc/letsencrypt/options-ssl-nginx.conf;
    ssl_dhparam /etc/letsencrypt/ssl-dhparams.pem;

    location / {
        limit_req zone=blog_comments burst=20 nodelay;
        limit_req_status 429;
        client_max_body_size 128k;
        include uwsgi_params;
        uwsgi_pass 127.0.0.1:7097;
    }
}
server {
    server_name comments-admin.jefftk.com;
    listen 80;
    location / {
        return 301 https://$host$request_uri;
    }
}
```

Check it with `sudo nginx -t`, then `sudo systemctl reload nginx`.

## Email

Postfix sends through Amazon SES, us-east-1, where `comments.jefftk.com` is a
verified domain.  These are the settings in `/etc/postfix/main.cf` that matter.
SES_HOST is the SMTP endpoint from the SES console:

```
inet_interfaces = loopback-only
relayhost = [SES_HOST]:587
smtp_generic_maps = regexp:/etc/postfix/generic
smtp_sasl_auth_enable = yes
smtp_sasl_password_maps = texthash:/etc/postfix/sasl_passwd
smtp_sasl_security_options = noanonymous
smtp_tls_CAfile = /etc/ssl/certs/ca-certificates.crt
smtp_tls_security_level = secure
```

`/etc/postfix/sasl_passwd`, owned by root and mode 600.  If you lose the
password, create new SMTP credentials in the SES console:

```
[SES_HOST]:587 USERNAME:PASSWORD
```

`/etc/postfix/generic`:

```
# SES only accepts mail from comments.jefftk.com, so rewrite this machine's
# own addresses (ex: cron mail from root) on the way out.
/@(ip-[0-9-]+\.ec2\.internal|localhost(\.ec2\.internal)?)$/ ps@comments.jefftk.com
```

Then `sudo systemctl restart postfix`.

## Daily job

In jefftk's crontab, which also needs a `MAILTO` so that errors get noticed:

```
# Reminder about blog comments waiting for review, and drop ones over 30 days old.
15 14 * * * sudo -n -u blogcomments BLOG_COMMENTS_DIR=/home/jefftk/blog-comments /home/jefftk/webscripts/blog_comments.py daily
```

## Turning it on

Set `native_comments` to `True` in `makerss.py` and rebuild the site.  This
also writes `comment_posts.json`, the list of posts people can comment on.
Commenting won't work until that exists.

To check it, log in at https://www.jefftk.com/comments, which should send you
to the admin site, and then leave a comment on a post.

## Turning it off

To stop new comments and logins on the blog right away:

```
sudo -u blogcomments touch ~jefftk/blog-comments/readonly
```

Delete that file to allow them again.  To remove commenting from the pages, set
`native_comments` to `False` and rebuild.
