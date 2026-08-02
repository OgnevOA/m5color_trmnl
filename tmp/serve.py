"""Run the UI API + built SPA for a browser check (scratch)."""
import os
from pathlib import Path

DATA = Path("tmp/uicheck")
os.environ.update({
    "DATA_DIR": str(DATA),
    "DEVICE_ID": "test-device",
    "DEVICE_TOKEN": "test-token",
    "TELEGRAM_BOT_TOKEN": "",
    "TURNTABLE_ENTITY": "sensor.turntable_now_playing",
    "HOME_ASSISTANT_URL": "http://127.0.0.1:1",
    "HOME_ASSISTANT_TOKEN": "x",
    "MUSIC_HISTORY_ENABLED": "true",
})

import uvicorn
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from contextlib import asynccontextmanager

from app.api.ui import router
from app.runtime import shutdown, startup


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.ctx = await startup(run_worker=False, run_bot=False)
    yield
    await shutdown(app.state.ctx)


app = FastAPI(lifespan=lifespan)
app.include_router(router)
app.mount("/", StaticFiles(directory="web/dist", html=True), name="web")

uvicorn.run(app, host="0.0.0.0", port=8099, log_level="warning")
