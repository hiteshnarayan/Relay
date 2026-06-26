"""Entrypoint: `uvicorn relay.main:app` or `python -m relay.main`."""
from .api import app

if __name__ == "__main__":
    import uvicorn

    uvicorn.run("relay.main:app", host="0.0.0.0", port=8000, reload=True)
