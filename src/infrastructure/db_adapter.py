import uuid
import datetime
from typing import Optional, List

from sqlalchemy import Column, String, Numeric, Enum as SQLEnum, Boolean, ForeignKey, Integer, DateTime, Text
from sqlalchemy.orm import declarative_base, relationship, Session
from sqlalchemy.orm.exc import StaleDataError

from src.domain.models import Order, Payment, CashPayment, AcquiringPayment, PaymentType, PaymentStatus, ConcurrencyError, Money
from src.application.interfaces import IOrderRepository, IUnitOfWork, IOutboxRepository, OutboxMessage

Base = declarative_base()

# --- SQLAlchemy Models (Data Mapper) ---

class OrderModel(Base):
    __tablename__ = 'orders'
    
    id = Column(String, primary_key=True)
    amount = Column(Numeric(12, 2), nullable=False)
    currency = Column(String(3), nullable=False, default="RUB")
    status = Column(SQLEnum(PaymentStatus), nullable=False, default=PaymentStatus.UNPAID)
    version = Column(Integer, nullable=False, default=1)
    
    # SQLAlchemy встроенная оптимистичная блокировка
    __mapper_args__ = {
        "version_id_col": version
    }
    
    payments = relationship("PaymentModel", back_populates="order", cascade="all, delete-orphan")

class PaymentModel(Base):
    __tablename__ = 'payments'
    
    id = Column(String, primary_key=True)
    order_id = Column(String, ForeignKey('orders.id'), nullable=False)
    amount = Column(Numeric(12, 2), nullable=False)
    currency = Column(String(3), nullable=False, default="RUB")
    payment_type = Column(SQLEnum(PaymentType), nullable=False)
    is_deposited = Column(Boolean, nullable=False, default=False)
    external_id = Column(String, nullable=True, unique=True)
    
    order = relationship("OrderModel", back_populates="payments")

class OutboxModel(Base):
    __tablename__ = 'outbox_events'
    
    id = Column(String, primary_key=True)
    event_type = Column(String, nullable=False)
    payload = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False)
    processed_at = Column(DateTime(timezone=True), nullable=True)
    error_count = Column(Integer, nullable=False, default=0)
    last_error = Column(Text, nullable=True)

# --- Repositories ---

class SqlAlchemyOrderRepository(IOrderRepository):
    def __init__(self, session: Session):
        self.session = session

    def _map_to_domain(self, model: OrderModel) -> Order:
        order_amount = Money(amount=model.amount, currency=model.currency)
        order = Order(amount=order_amount, id=uuid.UUID(model.id), status=model.status, version=model.version)
        
        for p_model in model.payments:
            p_amount = Money(amount=p_model.amount, currency=p_model.currency)
            if p_model.payment_type == PaymentType.CASH:
                payment = CashPayment(amount=p_amount, id=uuid.UUID(p_model.id))
            else:
                payment = AcquiringPayment(amount=p_amount, id=uuid.UUID(p_model.id))
                
            payment.is_deposited = p_model.is_deposited
            payment.external_id = p_model.external_id
            order.payments.append(payment)
            
        return order

    def get_by_id(self, order_id: uuid.UUID) -> Optional[Order]:
        model = self.session.query(OrderModel).filter_by(id=str(order_id)).first()
        if not model:
            return None
        return self._map_to_domain(model)

    def get_by_payment_external_id(self, external_id: str) -> Optional[Order]:
        model = self.session.query(OrderModel).join(PaymentModel).filter(PaymentModel.external_id == external_id).first()
        if not model:
            return None
        return self._map_to_domain(model)

    def save(self, order: Order) -> None:
        model = self.session.query(OrderModel).filter_by(id=str(order.id)).first()
        
        if not model:
            model = OrderModel(id=str(order.id), amount=order.amount.amount, currency=order.amount.currency, status=order.status, version=order.version)
            self.session.add(model)
        else:
            # Ручная проверка версии, если не полагаемся только на __mapper_args__
            if model.version != order.version:
                raise ConcurrencyError("Состояние гонки: заказ был изменен в другой транзакции.")
            model.status = order.status
            
        # Upsert платежей
        existing_payment_ids = {p.id for p in model.payments}
        for p in order.payments:
            if str(p.id) not in existing_payment_ids:
                p_model = PaymentModel(
                    id=str(p.id),
                    order_id=str(order.id),
                    amount=p.amount.amount,
                    currency=p.amount.currency,
                    payment_type=p.payment_type,
                    is_deposited=p.is_deposited,
                    external_id=p.external_id
                )
                self.session.add(p_model)
            else:
                p_model = next(pm for pm in model.payments if pm.id == str(p.id))
                p_model.is_deposited = p.is_deposited
                p_model.external_id = p.external_id

class SqlAlchemyOutboxRepository(IOutboxRepository):
    def __init__(self, session: Session):
        self.session = session

    def save(self, message: OutboxMessage) -> None:
        model = OutboxModel(
            id=str(message.id),
            event_type=message.event_type,
            payload=message.payload,
            created_at=message.created_at,
            processed_at=message.processed_at,
            error_count=message.error_count,
            last_error=message.last_error
        )
        self.session.add(model)

    def get_unprocessed(self) -> List[OutboxMessage]:
        models = self.session.query(OutboxModel).filter(OutboxModel.processed_at.is_(None)).all()
        return [
            OutboxMessage(
                id=uuid.UUID(m.id),
                event_type=m.event_type,
                payload=m.payload,
                created_at=m.created_at,
                processed_at=m.processed_at,
                error_count=m.error_count,
                last_error=m.last_error
            ) for m in models
        ]

    def mark_processed(self, message_id: uuid.UUID) -> None:
        model = self.session.query(OutboxModel).filter_by(id=str(message_id)).first()
        if model:
            model.processed_at = datetime.datetime.now(datetime.timezone.utc)

    def mark_failed(self, message_id: uuid.UUID, error: str) -> None:
        model = self.session.query(OutboxModel).filter_by(id=str(message_id)).first()
        if model:
            model.error_count += 1
            model.last_error = error

# --- Unit of Work ---

class SqlAlchemyUnitOfWork(IUnitOfWork):
    def __init__(self, session_factory):
        self.session_factory = session_factory

    def __enter__(self) -> 'SqlAlchemyUnitOfWork':
        self.session = self.session_factory()
        self.orders = SqlAlchemyOrderRepository(self.session)
        self.outbox = SqlAlchemyOutboxRepository(self.session)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type is not None:
            self.rollback()
        self.session.close()

    def commit(self) -> None:
        try:
            self.session.commit()
        except StaleDataError:
            self.session.rollback()
            raise ConcurrencyError("Состояние гонки: заказ был изменен в другой транзакции.")
        except Exception:
            self.session.rollback()
            raise

    def rollback(self) -> None:
        self.session.rollback()
