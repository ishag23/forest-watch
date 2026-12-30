# Sharing Forest Watch through Cloudflare

The app keeps running on your Mac. Cloudflare Tunnel gives it a public HTTPS address.
Cloudflare does not run the app itself. Free-plan limits below are from memory, so check
them when you sign up.

| | A. Demo | B. Fixed address |
|---|---|---|
| Cost | free | a domain, about US$10-15 a year; tunnel and login free |
| Address | random `*.trycloudflare.com`, new at each start | `watch.yourdomain.com` |
| Login | one shared password (Caddy) | email code, per person (Cloudflare Access, up to 50 users) |
| Live updates | **do not work**: reload the page to see changes | work |

Both work only while the Mac is on, awake, online and running the app.

**Never start a tunnel without the login in place.** The app trusts connections from your
own Mac, and the tunnel is one. Anyone reaching it could change settings and delete areas.

## Before either option

Back up `data/`, then install the tools:

```bash
brew install cloudflared caddy
```

## A. Demo

1. Start the app as usual:

```bash
.venv/bin/python -m forestwatch.api
```

2. Make a password hash (it asks for the password):

```bash
caddy hash-password
```

3. Save this as `Caddyfile` outside the project, with your hash:

```
:8080 {
    bind 127.0.0.1
    basic_auth {
        team PASTE_THE_HASH_HERE
    }
    reverse_proxy 127.0.0.1:8000 {
        header_up Host localhost
    }
}
```

4. In a second terminal, from the folder holding the `Caddyfile`:

```bash
caddy run --config Caddyfile
```

5. In a third terminal. Point it at **8080**, the password, never 8000:

```bash
cloudflared tunnel --url http://localhost:8080
```

6. Open the printed address. It must ask for the password. Press Ctrl-C to stop sharing.

## B. Fixed address

1. Create a free Cloudflare account and add a domain (buying it from Cloudflare is easiest).
2. **Login first.** In Zero Trust, under Access, add a self-hosted application for
   `watch.yourdomain.com` with a policy allowing only the listed email addresses. It may
   ask for a payment card even on the free plan.
3. Create the tunnel:

```bash
cloudflared tunnel login
```

```bash
cloudflared tunnel create forestwatch
```

```bash
cloudflared tunnel route dns forestwatch watch.yourdomain.com
```

4. Save `~/.cloudflared/config.yml`, using the ID and file that `create` printed:

```yaml
tunnel: TUNNEL_ID
credentials-file: /Users/YOU/.cloudflared/TUNNEL_ID.json
ingress:
  - hostname: watch.yourdomain.com
    service: http://localhost:8000
  - service: http_status:404
```

5. Start the app so it accepts that name:

```bash
FW_ALLOWED_HOSTS=watch.yourdomain.com,localhost,127.0.0.1 .venv/bin/python -m forestwatch.api
```

6. Start the tunnel:

```bash
cloudflared tunnel run forestwatch
```

7. In a private browser window, confirm the email login appears and that an address not on
   the list is refused.
8. In the app's alert settings, set the public address to `https://watch.yourdomain.com`.

## Keeping it up

- Keep the Mac plugged in. This stops it sleeping while plugged in:

```bash
caffeinate -s
```

- The app and tunnel stop at restart unless set up as services. Do that once B works.
- Back up `data/` regularly. Reviews and photos cannot be rebuilt.
- To stop all public access, stop `cloudflared`.
