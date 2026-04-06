import logging
import structlog
from contextvars import ContextVar
import uuid

# Context variable for correlation ID
correlation_id: ContextVar[str] = ContextVar("correlation_id", default="")

def get_correlation_id() -> str:
    return correlation_id.get()

def set_correlation_id(value: str) -> None:
    correlation_id.set(value)

def generate_correlation_id() -> str:
    return str(uuid.uuid4())

def add_correlation_id(logger, log_method, event_dict):
    """
    Add correlation ID to the log event.
    """
    req_id = get_correlation_id()
    if req_id:
        event_dict["correlation_id"] = req_id
    return event_dict

def setup_logging():
    """
    Configure structlog and standard logging.
    """
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            add_correlation_id,
            structlog.stdlib.add_log_level,
            structlog.stdlib.add_logger_name,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.JSONRenderer()
        ],
        wrapper_class=structlog.stdlib.BoundLogger,
        context_class=dict,
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )

    logging.basicConfig(
        format="%(message)s",
        level=logging.INFO,
    )
