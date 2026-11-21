# Secure C++ IDE — Raspberry Pi Deployment Guide

This guide covers production deployment on a Raspberry Pi (4 or 5 recommended, 64-bit OS) with:
- Docker-based isolated execution
- systemd auto-restart on crash/reboot
- nginx reverse proxy with Let's Encrypt TLS
- Minimal attack surface and secure defaults

---

## 1. Prerequisites

### Hardware
- Raspberry Pi 4/5 (2 GB+ RAM recommended)
- 16 GB+ microSD (A2 class)
- Reliable power supply (official 5V/3A for Pi 4, 5V/5A for Pi 5)

### OS
```bash
# Use Raspberry Pi OS Lite (64-bit) — no desktop, smaller attack surface
# Flash with Raspberry Pi Imager, enable SSH, set hostname, user, locale, wifi
```

---

## 2. System Hardening (run once)

```bash
sudo apt update && sudo apt full-upgrade -y
sudo apt install -y \
    docker.io docker-compose-plugin \
    nginx certbot python3-certbot-nginx \
    python3-venv python3-pip \
    unattended-upgrades apt-listchanges \
    fail2ban logrotate rsyslog

# Enable automatic security updates
sudo dpkg-reconfigure -plow unattended-upgrades

# Harden SSH
sudo sed -i 's/^#\?PermitRootLogin.*/PermitRootLogin no/' /etc/ssh/sshd_config
sudo sed -i 's/^#\?PasswordAuthentication.*/PasswordAuthentication no/' /etc/ssh/sshd_config
sudo sed -i 's/^#\?PubkeyAuthentication.*/PubkeyAuthentication yes/' /etc/ssh/sshd_config
sudo systemctl reload ssh

# Add your user to docker group (logout/login after)
sudo usermod -aG docker $USER
```

---

## 3. Application Deployment

```bash
# Clone or copy your project
cd /opt
sudo git clone <your-repo> cpp-ide
sudo chown -R $USER:$USER cpp-ide
cd cpp-ide

# Python virtual environment
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt

# Verify Docker works
docker info
docker pull gcc:14
```

### Environment Configuration

Create `/opt/cpp-ide/.env.production` (mode 600):

```bash
# --- REQUIRED ---
APP_ENV=production
CPP_IDE_SESSION_SECRET=$(openssl rand -hex 32)  # generate once, keep secret
CPP_IDE_HOST=127.0.0.1
CPP_IDE_PORT=6502

# --- OPTIONAL TUNING ---
# CPP_IDE_MAX_USER_SAVE_BYTES=52428800    # 50 MiB per user
# CPP_IDE_MAX_PERSISTENT_RUNNERS=25       # max docker containers
# CPP_IDE_MAX_CONCURRENT_RUNNERS=8        # simultaneous executions
# CPP_RUNNER_IMAGE=gcc:14
# TRUST_PROXY=true                         # if behind nginx
```

Load it for the current shell:
```bash
set -a; source /opt/cpp-ide/.env.production; set +a
```

---

## 4. systemd Service (auto-restart, logging, sandboxing)

Create `/etc/systemd/system/cpp-ide.service`:

```ini
[Unit]
Description=Secure C++ IDE
After=network-online.target docker.service
Wants=network-online.target docker.service
StartLimitIntervalSec=60
StartLimitBurst=3

[Service]
Type=exec
User=chris
Group=chris
WorkingDirectory=/opt/cpp-ide
EnvironmentFile=/opt/cpp-ide/.env.production
ExecStart=/opt/cpp-ide/.venv/bin/python backend/server.py
Restart=always
RestartSec=5
TimeoutStopSec=30

# Hardening
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths=/opt/cpp-ide/data /opt/cpp-ide/backend
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
RestrictNamespaces=yes
LockPersonality=yes
MemoryDenyWriteExecute=yes
SystemCallFilter=@system-service
SystemCallErrorNumber=EPERM

# Logging
StandardOutput=journal
StandardError=journal
SyslogIdentifier=cpp-ide

[Install]
WantedBy=multi-user.target
```

Enable and start:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now cpp-ide
sudo systemctl status cpp-ide
journalctl -u cpp-ide -f
```

---

## 5. nginx Reverse Proxy + HTTPS

Create `/etc/nginx/sites-available/cpp-ide`:

```nginx
# HTTP → HTTPS redirect
server {
    listen 80;
    listen [::]:80;
    server_name cpp.yourdomain.com;
    location /.well-known/acme-challenge/ {
        root /var/www/html;
    }
    location / {
        return 301 https://$host$request_uri;
    }
}

# HTTPS
server {
    listen 443 ssl http2;
    listen [::]:443 ssl http2;
    server_name cpp.yourdomain.com;

    # TLS (certbot will manage these paths)
    ssl_certificate /etc/letsencrypt/live/cpp.yourdomain.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/cpp.yourdomain.com/privkey.pem;
    include /etc/letsencrypt/options-ssl-nginx.conf;
    ssl_dhparam /etc/letsencrypt/ssl-dhparams.pem;

    # Security headers (app also sets them; defense in depth)
    add_header X-Content-Type-Options nosniff;
    add_header X-Frame-Options DENY;
    add_header Referrer-Policy no-referrer;
    add_header Permissions-Policy "camera=(), microphone=(), geolocation=()";

    # Proxy to Flask
    location / {
        proxy_pass http://127.0.0.1:6502;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 30s;
        proxy_send_timeout 30s;
        client_max_body_size 250k;
    }

    # Static files (optional — served by Flask, but nginx is faster)
    location /static/ {
        alias /opt/cpp-ide/static/;
        expires 1y;
        add_header Cache-Control "public, immutable";
    }
}
```

Enable and obtain certificate:

```bash
sudo ln -s /etc/nginx/sites-available/cpp-ide /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
sudo certbot --nginx -d cpp.yourdomain.com --redirect --hsts --staple-ocsp --must-staple
```

Certbot adds a systemd timer for auto-renewal.

---

## 6. fail2ban (protect auth endpoints)

Create `/etc/fail2ban/jail.d/cpp-ide.local`:

```ini
[cpp-ide-auth]
enabled = true
port = https,http
filter = cpp-ide-auth
logpath = /var/log/nginx/access.log
maxretry = 5
findtime = 300
bantime = 3600
```

Create `/etc/fail2ban/filter.d/cpp-ide-auth.conf`:

```ini
[Definition]
failregex = ^<HOST> .* "(POST|GET) /auth/(login|signup) HTTP.*" 401
ignoreregex =
```

```bash
sudo systemctl restart fail2ban
```

---

## 7. Log Rotation

Create `/etc/logrotate.d/cpp-ide`:

```
/var/log/nginx/cpp-ide-*.log {
    daily
    missingok
    rotate 14
    compress
    delaycompress
    notifempty
    create 640 root adm
    sharedscripts
    postrotate
        systemctl reload nginx > /dev/null
    endscript
}
```

---

## 8. Monitoring & Alerting (lightweight)

```bash
# Systemd watchdog (restart if process hangs)
# Add to [Service] in cpp-ide.service:
# WatchdogSec=30

# Simple uptime check via cron (every 5 min)
(crontab -l 2>/dev/null; echo "*/5 * * * * curl -fsS https://cpp.yourdomain.com/api/me >/dev/null || systemctl restart cpp-ide") | crontab -
```

---

## 9. Backup Strategy

```bash
#!/bin/bash
# /usr/local/bin/cpp-ide-backup
set -euo pipefail
DEST="/mnt/backup/cpp-ide/$(date +%F_%H-%M)"
mkdir -p "$DEST"
rsync -a /opt/cpp-ide/data/ "$DEST/data/"
# Keep last 30 daily backups
find /mnt/backup/cpp-ide -mindepth 1 -maxdepth 1 -type d -mtime +30 -exec rm -rf {} +
```

Add to root crontab: `0 3 * * * /usr/local/bin/cpp-ide-backup`

---

## 10. Firewall (ufw)

```bash
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw allow ssh
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
sudo ufw enable
```

---

## 11. Verification Checklist

| Check | Command |
|-------|---------|
| Service running | `systemctl status cpp-ide` |
| HTTPS grade | `curl -I https://cpp.yourdomain.com` → `Strict-Transport-Security` |
| CSP present | `curl -sI https://cpp.yourdomain.com/ | grep -i content-security-policy` |
| Unauth `/run` blocked | `curl -X POST https://cpp.yourdomain.com/run -d '{"code":""}'` → `401` |
| Docker runner recreated | `docker ps --filter name=cpp-ide-v2-` after restart |
| Cert auto-renewal | `systemctl list-timers | grep certbot` |
| Backup restorable | `tar -tzf /mnt/backup/cpp-ide/latest.tar.gz` |

---

## 12. Upgrading

```bash
cd /opt/cpp-ide
git pull
source .venv/bin/activate
pip install -r requirements.txt
docker pull gcc:14   # or new CPP_RUNNER_IMAGE
sudo systemctl restart cpp-ide
```

---

## Security Notes

- **Never** run the Flask dev server directly on port 80/443.
- **Never** commit `.env.production` or `data/` to git.
- Keep the Pi OS updated: `unattended-upgrades` handles this.
- Monitor `journalctl -u cpp-ide -f` for anomalies.
- Rotate `CPP_IDE_SESSION_SECRET` annually (invalidates all sessions).

---

## File Layout on Pi

```
/opt/cpp-ide/
├── .env.production          # 600, secrets
├── .venv/                   # Python env
├── backend/server.py
├── static/ + templates/
├── data/
│   ├── app.db               # SQLite (users, rate limits, audit)
│   └── users/<uuid>/saves/  # per-user C++ files
└── tests/
```

That's it — the IDE will now survive reboots, crashes, and certificate renewals automatically.