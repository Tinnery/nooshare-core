import logging

import typer

from nooshare_core.warehouse.config import LOG_LEVEL

logging.basicConfig(level=LOG_LEVEL, format="%(levelname)s: %(message)s")
logger = logging.getLogger(__name__)

app = typer.Typer(help="nooshare-warehouse command line application")


@app.command()
def run(name: str = "system") -> None:
    logger.info("Application started")
    print(f"Hello {name}")


@app.command()
def serve(host: str = "127.0.0.1", port: int = 8001) -> None:
    """Start the Warehouse HTTP API server."""
    import uvicorn
    from nooshare_core.warehouse.api.app import app as fastapi_app

    logger.info(f"Starting Warehouse API on {host}:{port}")
    uvicorn.run(fastapi_app, host=host, port=port)
