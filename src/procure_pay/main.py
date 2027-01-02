"""The Clearbuy API: the FastAPI application and its routes."""

from fastapi import FastAPI
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

from procure_pay.errors import install_error_handlers
from procure_pay.policy import load_policy
from procure_pay.purchases import router as purchases_router
from procure_pay.role_assignments import router as role_assignments_router
from procure_pay.streams import read_stream_cap
from procure_pay.task_routes import router as task_router
from procure_pay.tracing import setup_tracing

setup_tracing()

app = FastAPI(title="Clearbuy")
# Loaded now: a bad policy stops the api before it serves anything (item 159).
app.state.policy = load_policy()
# Read now too: a missing or bad STREAM_CAP stops the api at start (item 197).
app.state.stream_cap = read_stream_cap()
install_error_handlers(app)
app.include_router(purchases_router)
app.include_router(role_assignments_router)
app.include_router(task_router)
FastAPIInstrumentor.instrument_app(app)


@app.get("/health")
def health() -> dict[str, str]:
    """Report that the API is running.

    Returns:
        A dictionary with "status" set to "ok".
    """
    return {"status": "ok"}
