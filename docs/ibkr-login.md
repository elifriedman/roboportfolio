# IBKR iframe sign-in

Set `SESSION_SECRET` and `APP_ACCESS_TOKEN` in your local `.env`. Run `openssl rand -hex 32` separately for each value. Use `APP_ACCESS_TOKEN` in the Roboportfolio **Connect to IBKR** form. The app token grants access to this single-user app, and `SESSION_SECRET` signs its browser sessions.

```bash
docker compose up --build -d
```

Open `http://localhost:8000`, enter the app access token, then choose **Open IBKR in a new tab** and complete IBKR sign-in and phone approval. Roboportfolio detects the gateway session automatically. **Show embedded sign-in** is available when your browser and gateway deployment permit framing. The new-tab option works with the gateway's local certificate prompt and browser restrictions on local frames.

`IBKR_LOGIN_URL` sets the gateway page the browser opens. Its default is `https://localhost:5000/`. The FastAPI container reaches the gateway separately using `IBKR_GATEWAY_URL`.
