from typing import Protocol, Optional, Dict, Any, Type, List
import uuid
from decimal import Decimal
import datetime
from dataclasses import dataclass

from src.domain.models import Order, Money

@dataclass
class OutboxMessage:
    """DTO для сообщения паттерна Transactional Outbox."""
    id: uuid.UUID
    event_type: str
    payload: str  # JSON строка
    created_at: datetime.datetime
    processed_at: Optional[datetime.datetime] = None
    error_count: int = 0
    last_error: Optional[str] = None

class IOutboxRepository(Protocol):
    """Port для хранилища исходящих событий (Outbox)."""
    def save(self, message: OutboxMessage) -> None:
        ...

    def get_unprocessed(self) -> List[OutboxMessage]:
        ...

    def mark_processed(self, message_id: uuid.UUID) -> None:
        ...

    def mark_failed(self, message_id: uuid.UUID, error: str) -> None:
        ...

class IBankAPIClient(Protocol):
    """
    Port (Интерфейс) для работы с внешним банком.
    Application слой не знает, как именно банк реализован (HTTP, gRPC, Mock).
    """
    def acquiring_start(self, order_id: str, amount: Money) -> str:
        ...

    def acquiring_check(self, bank_payment_id: str) -> Dict[str, Any]:
        ...

class IOrderRepository(Protocol):
    """
    Port (Интерфейс) для работы с хранилищем заказов.
    Application слой не знает про PostgreSQL, SQLAlchemy или In-Memory словари.
    """
    def get_by_id(self, order_id: uuid.UUID) -> Optional[Order]:
        ...

    def get_by_payment_external_id(self, external_id: str) -> Optional[Order]:
        ...

    def save(self, order: Order) -> None:
        ...

class IUnitOfWork(Protocol):
    """
    Port (Интерфейс) для паттерна Unit of Work.
    Обеспечивает атомарность транзакций и доступ к репозиториям.
    """
    orders: IOrderRepository
    outbox: IOutboxRepository

    def __enter__(self) -> 'IUnitOfWork':
        ...

    def __exit__(self, exc_type: Optional[Type[BaseException]], exc_val: Optional[BaseException], exc_tb: Optional[Any]) -> None:
        ...

    def commit(self) -> None:
        ...

    def rollback(self) -> None:
        ...
