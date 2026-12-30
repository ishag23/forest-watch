# Deploying the public demo on AWS

One small server, no card, no domain to buy. Anyone with the link can look and add areas; only
you, with the owner key, can delete, rebuild, review or change settings.

If AWS asks for a card, use the [Cloudflare tunnel](DEPLOY-CLOUDFLARE.md) from your Mac instead.

## What it costs

Nothing, while the free plan lasts: 6 months, or until the credits run out. This server uses about
US$22 of credits a month in Mumbai (December 2026), so US$100 lasts about 4½ months. AWS then
suspends the account, and erases it 90 days later. You are not charged unless you move to a paid plan.
Watch the credits under **Billing and Cost Management → Credits**.

## 1. Create the server (once)

In the AWS console, use the region your account opens in. New accounts can be limited to one (ours
is Mumbai, `ap-south-1`). Then EC2 → **Launch instance**:

| Setting | Value |
|---|---|
| Image | Ubuntu Server 24.04 LTS, 64-bit (x86) |
| Instance type | t3.small (2 GB) |
| Credit specification (Advanced details) | Standard, so busy periods cost nothing extra |
| Key pair | Create one named `forestwatch` (.pem) and keep the file |
| Network | SSH from **My IP**; HTTP and HTTPS from anywhere |
| Storage | 20 GB gp3 |

Copy its **Public IPv4 address**.

## 2. Choose the address (once)

At [duckdns.org](https://www.duckdns.org), sign in, add a name, and set its IP to the server's.

## 3. Install, or update

The same command does both. Run it from the project folder on your Mac:

```bash
./deploy/deploy.sh ~/.ssh/forestwatch.pem SERVER_IP NAME.duckdns.org
```

A 10 km area took about 3½ minutes to build in Mumbai, with a peak of 710 MB.

The first run also copies your analysed areas, and prints the **owner key** once. Save it, then
press **Owner** on the page and paste it in. Later runs never touch the server's areas or reviews.

## Looking after it

- **Limits for visitors:** 10 added areas in total, up to 10 x 10 km, yearly history, built one at
  a time. Delete old areas to make room (`VISITOR_MAX_…` in `forestwatch/areas.py`).
- **New satellite passes** are checked once a day.
- **Address stopped working?** Stopping and starting the server changes its IP. Put the new one in
  DuckDNS. A reboot does not change it.
- **SSH stopped working?** Your own IP probably changed. Update the SSH rule in the security group.
- **Alert links:** as owner, set the app's address under **Alerts**. Email and Telegram secrets go
  in `/etc/forestwatch.env` on the server (see the README), then restart.

Logs:

```bash
ssh -i ~/.ssh/forestwatch.pem ubuntu@SERVER_IP journalctl -u forestwatch -n 100
```

Lost the owner key: revoke it, then run the deploy command again for a new one.

```bash
ssh -i ~/.ssh/forestwatch.pem ubuntu@SERVER_IP "cd /opt/forestwatch/app && sudo -u forestwatch env FW_DATA_DIR=/opt/forestwatch/data .venv/bin/python -m forestwatch.auth revoke owner"
```

Backup, before the free plan ends:

```bash
rsync -az -e "ssh -i ~/.ssh/forestwatch.pem" --rsync-path="sudo rsync" ubuntu@SERVER_IP:/opt/forestwatch/data/ ~/forestwatch-backup/
```
