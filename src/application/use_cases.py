import uuid
import json
import datetime
import structlog
from decimal import Decimal

from src.domain.models import Order, Payment, PaymentType, PaymentError, PaymentFactory, Money
from src.domain.events import AcquiringPaymentInitiatedEvent, CashPaymentInitiatedEvent
from src.application.interfaces import IUnitOfWork, IBankAPIClient, OutboxMessage

logger = structlog.get_logger(__name__)

class PaymentUseCase:
    """
    Application Service (Use Case).
    Оркестрирует доменные объекты.
    Использует Transactional Outbox: события сохраняются в БД вместе с заказом,
    вместо того чтобы делать синхронные (и опасные) HTTP-запросы в банк.
    """
    def __init__(self, uow: IUnitOfWork, bank_client: IBankAPIClient):
        self.uow = uow
        self.bank_client = bank_client

    def create_payment(self, order_id: uuid.UUID, amount: Money, payment_type: PaymentType) -> Payment:
        with self.uow:
            order = self.uow.orders.get_by_id(order_id)
            if not order:
                raise ValueError("Заказ не найден")

            # 1. Создаем платеж через фабрику
            payment = PaymentFactory.create(payment_type, amount)
            
            # 2. Добавляем платеж в заказ. Домен сам генерирует события.
            order.add_payment(payment)

            # 3. Сохраняем доменные события в Outbox (в той же транзакции!)
            for event in order.events:
                payload = json.dumps({
                    "order_id": str(event.order_id),
                    "payment_id": str(event.payment_id),
                    "amount": str(event.amount)
                })
                msg = OutboxMessage(
                    id=uuid.uuid4(),
                    event_type=event.__class__.__name__,
                    payload=payload,
                    created_at=datetime.datetime.now(datetime.timezone.utc)
                )
                self.uow.outbox.save(msg)
            order.events.clear()
            
            # 4. Сохраняем изменения и коммитим транзакцию
            self.uow.orders.save(order)
            self.uow.commit()
            return payment

    def process_webhook(self, external_id: str, status: str) -> None:
        with self.uow:
            order = self.uow.orders.get_by_payment_external_id(external_id)
            if not order:
                logger.warning(f"Webhook received for unknown external_id: {external_id}")
                return

            payment = next((p for p in order.payments if p.external_id == external_id), None)
            if not payment:
                return

            if status == "SUCCESS" and not payment.is_deposited:
                order.process_payment(payment)
            elif status in ("FAILED", "REFUNDED") and payment.is_deposited:
                order.refund_payment(payment)
                
            self.uow.orders.save(order)
            self.uow.commit()

    def sync_payment(self, order_id: uuid.UUID, payment_id: uuid.UUID) -> Payment:
        with self.uow:
            order = self.uow.orders.get_by_id(order_id)
            if not order:
                raise ValueError("Заказ не найден")

            payment = next((p for p in order.payments if p.id == payment_id), None)
            if not payment:
                raise ValueError("Платеж не найден")

            if payment.payment_type != PaymentType.ACQUIRING or not payment.external_id:
                return payment

            try:
                data = self.bank_client.acquiring_check(payment.external_id)
                status = data.get("status")
                
                if status == "SUCCESS" and not payment.is_deposited:
                    order.process_payment(payment)
                elif status in ("FAILED", "REFUNDED") and payment.is_deposited:
                    order.refund_payment(payment)
                    
                self.uow.orders.save(order)
                self.uow.commit()
                return payment
            except Exception as e:
                raise PaymentError(f"Ошибка синхронизации эквайринга: {e}")

    def refund_payment(self, order_id: uuid.UUID, payment_id: uuid.UUID) -> Payment:
        with self.uow:
            order = self.uow.orders.get_by_id(order_id)
            if not order:
                raise ValueError("Заказ не найден")
                
            payment = next((p for p in order.payments if p.id == payment_id), None)
            if not payment:
                raise ValueError("Платеж не найден")
                
            order.refund_payment(payment)
            self.uow.orders.save(order)
            self.uow.commit()
            return payment

class OutboxProcessor:
    """
    Фоновый воркер (Background Worker).
    Читает события из Outbox и асинхронно отправляет их во внешние системы (Банк).
    Гарантирует паттерн At-Least-Once delivery.
    """
    MAX_RETRIES = 3

    def __init__(self, uow: IUnitOfWork, bank_client: IBankAPIClient):
        self.uow = uow
        self.bank_client = bank_client

    def process_pending_messages(self) -> None:
        """Метод вызывается по крону или в бесконечном цикле (Celery/RabbitMQ)."""
        with self.uow:
            messages = self.uow.outbox.get_unprocessed()
        for msg in messages:
            if msg.error_count >= self.MAX_RETRIES:
                logger.error(f"Outbox сообщение {msg.id} превысило лимит попыток ({self.MAX_RETRIES}) и отправлено в DLQ (Dead Letter Queue).")
                continue

            try:
                self._process_message(msg)
            except Exception as e:
                logger.exception(f"Ошибка обработки outbox сообщения {msg.id}: {e}")
                # Сохраняем информацию об ошибке в БД, чтобы отслеживать ретраи
                with self.uow:
                    self.uow.outbox.mark_failed(msg.id, str(e))
                    self.uow.commit()

    def _process_message(self, msg: OutboxMessage) -> None:
        payload = json.loads(msg.payload)
        
        if msg.event_type == "AcquiringPaymentInitiatedEvent":
            order_id = uuid.UUID(payload["order_id"])
            payment_id = uuid.UUID(payload["payment_id"])
            amount = Decimal(payload["amount"])
            
            # 1. Делаем I/O запрос во внешнюю систему
            ext_id = self.bank_client.acquiring_start(str(order_id), amount)
            
            # 2. Сохраняем результат в БД в новой транзакции
            with self.uow:
                order = self.uow.orders.get_by_id(order_id)
                if order:
                    payment = next((p for p in order.payments if p.id == payment_id), None)
                    if payment:
                        payment.external_id = ext_id
                        self.uow.orders.save(order)
                
                # Помечаем событие как обработанное
                self.uow.outbox.mark_processed(msg.id)
                self.uow.commit()
                
        elif msg.event_type == "CashPaymentInitiatedEvent":
            # Наличные не требуют I/O, просто помечаем как обработанное
            with self.uow:
                self.uow.outbox.mark_processed(msg.id)
                self.uow.commit()
