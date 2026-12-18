"""FastAPI application. Only a health check for now; later phases add the chat API."""

from fastapi import FastAPI

app = FastAPI(title="Banking Agent Demo API", version="0.1.0")


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}
