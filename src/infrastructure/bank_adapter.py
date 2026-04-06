import json
import urllib.request
import urllib.error
from decimal import Decimal
from typing import Dict, Any
import structlog

from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type
import pybreaker

from src.application.interfaces import IBankAPIClient
from src.infrastructure.logging import get_correlation_id

logger = structlog.get_logger(__name__)

class BankAPIError(Exception):
    pass

from src.domain.models import Money

# Предохранитель: открывается после 3 ошибок подряд, ждет 60 секунд перед новой попыткой
bank_circuit_breaker = pybreaker.CircuitBreaker(
    fail_max=3, 
    reset_timeout=60, 
    exclude=[json.JSONDecodeError] # Исключаем ошибки парсинга, так как это не сетевая проблема
)

class HttpBankAPIClient(IBankAPIClient):
    """
    Adapter (Инфраструктура).
    Реализует интерфейс IBankAPIClient для работы с реальным HTTP API.
    """
    def __init__(self, base_url: str = "https://bank.api"):
        self.base_url = base_url
        self.timeout = 5

    @bank_circuit_breaker
    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=10),
        retry=retry_if_exception_type((urllib.error.URLError, BankAPIError))
    )
    def acquiring_start(self, order_id: str, amount: Money) -> str:
        url = f"{self.base_url}/acquiring_start"
        payload = json.dumps({
            "order_id": order_id,
            "amount": str(amount.amount),
            "currency": amount.currency
        }).encode('utf-8')
        
        headers = {'Content-Type': 'application/json'}
        req_id = get_correlation_id()
        if req_id:
            headers['X-Request-ID'] = req_id
            
        req = urllib.request.Request(url, data=payload, headers=headers)
        
        logger.info("Sending acquiring_start to bank", order_id=order_id, amount=str(amount.amount))
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as response:
                data = json.loads(response.read().decode('utf-8'))
                if "error" in data:
                    raise BankAPIError(data["error"])
                return data.get("bank_payment_id")
        except urllib.error.URLError as e:
            raise BankAPIError(f"Ошибка сети при обращении к банку (start): {e}")
        except json.JSONDecodeError:
            raise BankAPIError("Некорректный ответ от банка (не JSON)")

    @bank_circuit_breaker
    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=10),
        retry=retry_if_exception_type((urllib.error.URLError, BankAPIError))
    )
    def acquiring_check(self, bank_payment_id: str) -> Dict[str, Any]:
        url = f"{self.base_url}/acquiring_check?bank_payment_id={bank_payment_id}"
        
        headers = {}
        req_id = get_correlation_id()
        if req_id:
            headers['X-Request-ID'] = req_id
            
        req = urllib.request.Request(url, headers=headers)
        
        logger.info("Sending acquiring_check to bank", bank_payment_id=bank_payment_id)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as response:
                data = json.loads(response.read().decode('utf-8'))
                if "error" in data:
                    raise BankAPIError(data["error"])
                return data
        except urllib.error.URLError as e:
            raise BankAPIError(f"Ошибка сети при проверке платежа (check): {e}")
        except json.JSONDecodeError:
            raise BankAPIError("Некорректный ответ от банка (не JSON)")
