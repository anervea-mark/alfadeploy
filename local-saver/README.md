# Local Saver

Run this on the PC where you want messages saved locally.

## Start with Docker

```bash
cd local-saver
docker compose up --build -d
```

This starts a local API at `http://localhost:9000`.

## Optional API key

Set `LOCAL_SAVER_API_KEY` in `local-saver/.env` before starting:

```env
LOCAL_SAVER_API_KEY=change-me
```

## Backend configuration

On the deployed backend, set:

```env
LOCAL_SAVER_URL=http://<reachable-local-machine>:9000
LOCAL_SAVER_API_KEY=change-me
```

If the local machine is not publicly reachable, expose it with a tunnel such as Tailscale, `cloudflared`, or `ngrok`.

## Endpoints

- `GET /health`
- `GET /messages`
- `POST /save`
