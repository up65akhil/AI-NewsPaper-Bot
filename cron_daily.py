import os
from fastapi import FastAPI, Header, HTTPException

from bot import run_daily_digest_batch

app = FastAPI()


@app.get("/api/cron_daily")
async def cron_daily(authorization: str | None = Header(default=None)):
    cron_secret = os.environ.get("CRON_SECRET")
    if cron_secret and authorization != f"Bearer {cron_secret}":
        raise HTTPException(status_code=401, detail="Unauthorized")

    summary = await run_daily_digest_batch()
    return {"ok": True, **summary}
