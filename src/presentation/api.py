from fastapi import FastAPI, HTTPException, Depends, APIRouter, Request, Response, BackgroundTasks
import hmac
import hashlib
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field
import uuid
from decimal import Decimal
from typing import List, Optional, Callable
import structlog
from src.infrastructure.logging import setup_logging, set_correlation_id, generate_correlation_id

setup_logging()
logger = structlog.get_logger(__name__)


from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import redis
import json
from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    redis_url: str = "redis://localhost:6379/0"
    database_url: str = "postgresql://postgres:postgres@localhost:5432/payment_db"

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

settings = Settings()

from src.domain.models import PaymentType, PaymentStatus, PaymentError, ConcurrencyError, Money
from src.application.use_cases import PaymentUseCase, OutboxProcessor
from src.infrastructure.db_adapter import SqlAlchemyUnitOfWork, Base
from src.infrastructure.bank_adapter import HttpBankAPIClient
from src.domain.models import Order

# --- Idempotency Cache (Redis) ---
redis_client = redis.from_url(settings.redis_url, decode_responses=True)

class IdempotencyRoute(APIRoute):
    """
    Custom APIRoute для реализации паттерна Idempotency-Key.
    Перехватывает POST-запросы, проверяет заголовок и кэширует ответы в Redis.
    """
    def get_route_handler(self) -> Callable:
        original_route_handler = super().get_route_handler()

        async def custom_route_handler(request: Request) -> Response:
            if request.method == "POST":
                idem_key = request.headers.get("idempotency-key")
                if not idem_key:
                    return JSONResponse(
                        status_code=400, 
                        content={"detail": "Header 'Idempotency-Key' is required for POST requests"}
                    )
                
                # Если ключ уже есть в кэше, возвращаем сохраненный ответ
                cached_data = redis_client.get(f"idempotency:{idem_key}")
                if cached_data:
                    cached = json.loads(cached_data)
                    return Response(
                        content=cached["body"].encode('utf-8') if isinstance(cached["body"], str) else cached["body"], 
                        status_code=cached["status_code"], 
                        media_type=cached["media_type"]
                    )
                
                # Иначе выполняем реальный обработчик (Use Case)
                response: Response = await original_route_handler(request)
                
                # Сохраняем результат в кэш на 24 часа
                body_str = response.body.decode('utf-8') if isinstance(response.body, bytes) else response.body
                cache_payload = {
                    "body": body_str,
                    "status_code": response.status_code,
                    "media_type": response.media_type
                }
                redis_client.setex(
                    f"idempotency:{idem_key}", 
                    86400, # TTL 24 часа
                    json.dumps(cache_payload)
                )
                return response
                
            return await original_route_handler(request)

        return custom_route_handler

app = FastAPI(title="Clean Architecture Payment API")

@app.middleware("http")
async def correlation_id_middleware(request: Request, call_next):
    req_id = request.headers.get("X-Request-ID", generate_correlation_id())
    set_correlation_id(req_id)
    
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(correlation_id=req_id)
    
    response = await call_next(request)
    response.headers["X-Request-ID"] = req_id
    return response

# Создаем роутер с поддержкой идемпотентности для платежных операций
payments_router = APIRouter(route_class=IdempotencyRoute, tags=["Payments"])

import os

# --- Database Setup (PostgreSQL) ---
# Для локального запуска используем SQLite, но в проде это будет PostgreSQL
engine = create_engine(
    settings.database_url, 
    connect_args={"check_same_thread": False} if "sqlite" in settings.database_url else {}
)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

# Создаем таблицы (в проде использовать Alembic)
# В тестах мы не хотим создавать таблицы в основной БД, если это Postgres
if not os.getenv("TESTING"):
    try:
        Base.metadata.create_all(bind=engine)
    except Exception as e:
        print(f"Failed to create tables: {e}")

# --- Dependency Injection (DI) Container ---
def get_uow() -> SqlAlchemyUnitOfWork:
    return SqlAlchemyUnitOfWork(SessionLocal)

# Добавляем тестовый заказ для удобства при старте
# В тестах мы не хотим обращаться к основной БД, если это Postgres
TEST_ORDER_ID = uuid.UUID("12345678-1234-5678-1234-567812345678")
if not os.getenv("TESTING"):
    try:
        with get_uow() as uow:
            if not uow.orders.get_by_id(TEST_ORDER_ID):
                uow.orders.save(Order(amount=Money(amount=Decimal('1000.00'), currency="RUB"), id=TEST_ORDER_ID))
                uow.commit()
    except Exception as e:
        print(f"Failed to create test order: {e}")

bank_client = HttpBankAPIClient()

def get_use_case(uow: SqlAlchemyUnitOfWork = Depends(get_uow)) -> PaymentUseCase:
    return PaymentUseCase(uow=uow, bank_client=bank_client)

def get_outbox_processor(uow: SqlAlchemyUnitOfWork = Depends(get_uow)) -> OutboxProcessor:
    return OutboxProcessor(uow=uow, bank_client=bank_client)

# --- Pydantic Схемы (DTO) ---

class MoneyDTO(BaseModel):
    amount: Decimal = Field(..., ge=0)
    currency: str = "RUB"

class PaymentCreateRequest(BaseModel):
    amount: MoneyDTO
    payment_type: PaymentType

class PaymentResponse(BaseModel):
    id: uuid.UUID
    amount: MoneyDTO
    payment_type: PaymentType
    is_deposited: bool
    external_id: Optional[str] = None

class OrderResponse(BaseModel):
    id: uuid.UUID
    amount: MoneyDTO
    status: PaymentStatus
    paid_amount: MoneyDTO
    payments: List[PaymentResponse]

# --- RESTful Ручки (Endpoints) ---

@app.get("/orders/{order_id}", response_model=OrderResponse, tags=["Orders"])
def get_order(order_id: uuid.UUID, use_case: PaymentUseCase = Depends(get_use_case)):
    with use_case.uow:
        order = use_case.uow.orders.get_by_id(order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Заказ не найден")
    return order

# Используем payments_router для ручек, меняющих состояние
@payments_router.post("/orders/{order_id}/payments", response_model=PaymentResponse)
def create_payment(
    order_id: uuid.UUID, 
    request: PaymentCreateRequest, 
    use_case: PaymentUseCase = Depends(get_use_case)
):
    logger.info("Creating payment", order_id=str(order_id), amount=float(request.amount.amount), currency=request.amount.currency)
    try:
        payment = use_case.create_payment(
            order_id=order_id, 
            amount=Money(amount=request.amount.amount, currency=request.amount.currency), 
            payment_type=request.payment_type
        )
        return payment
    except ValueError as e:
        raise HTTPException(status_code=404 if "не найден" in str(e) else 400, detail=str(e))
    except PaymentError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except ConcurrencyError as e:
        raise HTTPException(status_code=409, detail=str(e))

@payments_router.post("/orders/{order_id}/payments/{payment_id}/refund", response_model=PaymentResponse)
def refund_payment(
    order_id: uuid.UUID, 
    payment_id: uuid.UUID, 
    use_case: PaymentUseCase = Depends(get_use_case)
):
    try:
        payment = use_case.refund_payment(order_id=order_id, payment_id=payment_id)
        return payment
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except PaymentError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except ConcurrencyError as e:
        raise HTTPException(status_code=409, detail=str(e))

@payments_router.post("/orders/{order_id}/payments/{payment_id}/sync", response_model=PaymentResponse)
def sync_payment(
    order_id: uuid.UUID, 
    payment_id: uuid.UUID, 
    use_case: PaymentUseCase = Depends(get_use_case)
):
    try:
        payment = use_case.sync_payment(order_id=order_id, payment_id=payment_id)
        return payment
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except PaymentError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except ConcurrencyError as e:
        raise HTTPException(status_code=409, detail=str(e))

@app.post("/system/process-outbox", tags=["System"])
def process_outbox(processor: OutboxProcessor = Depends(get_outbox_processor)):
    """
    Эндпоинт для эмуляции работы фонового воркера (Celery/Cron).
    (Не требует идемпотентности, так как это системная ручка)
    """
    processor.process_pending_messages()
    return {"status": "ok"}

BANK_SECRET_KEY = "super_secret_key"

def verify_bank_signature(payload_bytes: bytes, signature: str) -> bool:
    expected_signature = hmac.new(
        BANK_SECRET_KEY.encode(),
        payload_bytes,
        hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected_signature, signature)

def process_bank_webhook_task(data: dict):
    uow = get_uow()
    use_case = PaymentUseCase(uow=uow, bank_client=bank_client)
    bank_payment_id = data.get("bank_payment_id")
    status = data.get("status")
    if bank_payment_id and status:
        use_case.process_webhook(external_id=bank_payment_id, status=status)

@app.post("/webhooks/bank", tags=["Webhooks"])
async def bank_webhook(
    request: Request,
    background_tasks: BackgroundTasks
):
    payload_bytes = await request.body()
    signature = request.headers.get("X-Signature")
    if not signature or not verify_bank_signature(payload_bytes, signature):
        raise HTTPException(status_code=400, detail="Invalid signature")
    
    try:
        data = json.loads(payload_bytes)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Invalid JSON")
        
    # Ставим задачу в очередь (в данном случае используем BackgroundTasks FastAPI, 
    # в реальном проекте здесь был бы вызов celery_app.send_task)
    background_tasks.add_task(process_bank_webhook_task, data)
    
    return {"status": "accepted"}

# Подключаем роутер к приложению
app.include_router(payments_router)
