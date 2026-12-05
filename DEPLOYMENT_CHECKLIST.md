# GitHub + Render upload checklist

1. Download and extract `damru.zip`.
2. Upload the **contents** of the extracted `Damru-v2` folder to the root of your GitHub repository. Do not upload the ZIP inside the repository and do not create an extra nested `Damru-v2/Damru-v2` directory.
3. Overwrite the broken PDF-backed files in GitHub. Verify that `main.py`, `config.py`, `dashboard.html`, `ai_chat.html`, `requirements.txt`, and `render.yaml` open as ordinary text files (not PDFs).
4. Confirm `.env` is not in the repository. Only `.env.example` with blank values is included.
5. In Render, use the repository root, build command `pip install -r requirements.txt`, and start command `python main.py`. The included `render.yaml` already describes these settings.
6. Add your own secrets in Render Environment Variables. At minimum, add `KITE_API_KEY` and `KITE_API_SECRET` for manual Kite login. Add `KITE_USER_ID`, `KITE_PASSWORD`, and `KITE_TOTP_SECRET` only if you want optional TOTP auto-login. Add AI gateway variables only if using AI analysis/chat. GitHub Gist and Telegram variables are optional.
7. Deploy and check `/health`, `/dashboard`, and `/ai`.

**Safety:** this project is deliberately read-only for broker orders. Do not add live order APIs or upload credentials to GitHub. Paper trading is simulated and does not submit broker orders.
