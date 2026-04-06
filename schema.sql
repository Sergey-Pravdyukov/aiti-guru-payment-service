-- Схема базы данных для сервиса платежей (PostgreSQL)

-- 1. Типы данных (Enums)
CREATE TYPE payment_status AS ENUM ('unpaid', 'partially_paid', 'paid');
CREATE TYPE payment_type AS ENUM ('cash', 'acquiring');

-- 2. Таблица заказов (Aggregate Root)
CREATE TABLE orders (
    id UUID PRIMARY KEY,
    amount DECIMAL(12, 2) NOT NULL CHECK (amount > 0),
    status payment_status NOT NULL DEFAULT 'unpaid',
    
    -- Для оптимистичной блокировки (Optimistic Locking) при конкурентных запросах
    version INTEGER NOT NULL DEFAULT 1, 
    
    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
);

-- 3. Таблица платежей (Entities внутри Aggregate)
CREATE TABLE payments (
    id UUID PRIMARY KEY,
    order_id UUID NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    amount DECIMAL(12, 2) NOT NULL CHECK (amount > 0),
    payment_type payment_type NOT NULL,
    is_deposited BOOLEAN NOT NULL DEFAULT FALSE,
    external_id VARCHAR(255),
    
    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
);

-- 4. Индексы
-- Ускоряет загрузку агрегата (заказа вместе со всеми его платежами)
CREATE INDEX idx_payments_order_id ON payments(order_id);

-- Гарантия идемпотентности на уровне БД: 
-- Нельзя привязать два платежа с одинаковым external_id к одному заказу
CREATE UNIQUE INDEX idx_unique_order_external_id 
ON payments(order_id, external_id) 
WHERE external_id IS NOT NULL;
