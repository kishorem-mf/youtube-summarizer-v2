# Public deployment plan

Goal: get the Flask app live on the public internet, simplest path, on AWS.

## ⚠️ Blocker before any exposure: no authentication

The app currently has **no login**. Public exposure means anyone with the URL can:
- Spend our API keys (Azure/Anthropic, YouTube, Apify) by running searches/summaries.
- Read everything in DynamoDB.
- **Delete data** — `/reading/remove` and `/inbox/decline` are unauthenticated POSTs.

So "go live" = **deploy + a login**. Add the login first; do not expose without it.

## Recommended: containerize → AWS App Runner

App Runner gives a managed HTTPS public URL, autoscaling, health checks, and no
servers to patch. It fits this app better than Lambda, whose cold starts and
package-size limits fight the in-memory bge model + 444-vector cache + the
long-running process.

### Why it's the least work
- Push one Docker image to ECR → App Runner runs it. No OS, no TLS, no nginx.
- Attach an **IAM role** so it reaches DynamoDB with no AWS keys in the image
  (drop `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` from `.env`).
- Put remaining secrets (Azure Foundry, Apify, YouTube) in App Runner env vars /
  **Secrets Manager**, not baked into the image.

### Container changes needed
1. `Dockerfile` on **python:3.12-slim** (also retires the EOL Python 3.8).
2. Real WSGI server — **gunicorn, 1–2 workers** (each worker loads its own copy
   of the bge model + vector cache, so keep workers low; use threads for
   concurrency). Replace the `app.run(debug=True)` dev server.
3. Bake the bge model into the image (or let it download on first boot) so cold
   starts don't stall.
4. `verify=False` Azure calls still work; the corporate CA bundle is not needed
   in AWS.

### Auth (pick before exposure)
- **HTTP Basic Auth, single shared password** — ~10 lines in Flask or at the
  proxy. Fastest safe gate for a personal tool.
- **Cognito / Cloudflare Access** — proper per-user auth in front of the app;
  more setup, right if multiple users or stronger control is needed.

## Budget / control alternative: one small box
A single **Lightsail or EC2 (t3.small)** + **Caddy** (automatic HTTPS) +
gunicorn + Basic Auth is cheaper (~a few $/mo) and conceptually simpler, but we
own OS updates, restarts (systemd), and keeping the process alive. Choose only
if cost/control matters more than "no ops."

## Recommendation
**App Runner + Basic Auth + IAM role for DynamoDB + Secrets Manager for keys.**
Least ongoing ops, proper HTTPS, secrets off disk, handles the in-memory model
cleanly.

## Open decisions
- Deploy target: App Runner (recommended) vs single box.
- Auth: Basic Auth (fast) vs Cognito/Cloudflare Access.
