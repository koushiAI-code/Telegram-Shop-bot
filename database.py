from pathlib import Path
import sqlite3


DB_PATH = Path(__file__).resolve().parent / "shop.db"


def connect_db():
    connection = sqlite3.connect(
        DB_PATH,
        timeout=10
    )

    connection.execute("PRAGMA foreign_keys = ON")

    return connection


def get_database_version(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            applied_at TEXT NOT NULL
        )
    """)

    cursor.execute("""
        SELECT COALESCE(MAX(version), 0)
        FROM schema_migrations
    """)

    return cursor.fetchone()[0]



def apply_migration(
    connection,
    version,
    name,
    migration_function,
    requires_foreign_keys_off=False
):
    from datetime import datetime, timezone

    foreign_keys_enabled = connection.execute(
        "PRAGMA foreign_keys"
    ).fetchone()[0]

    try:
        if requires_foreign_keys_off and foreign_keys_enabled:
            connection.execute("PRAGMA foreign_keys = OFF")

        cursor = connection.cursor()

        cursor.execute("BEGIN IMMEDIATE")

        current_version = get_database_version(cursor)

        if version <= current_version:
            connection.rollback()
            return "already_applied"

        if version != current_version + 1:
            connection.rollback()
            return "invalid_migration_order"

        migration_function(cursor)

        if requires_foreign_keys_off:
            cursor.execute("PRAGMA foreign_key_check")
            violations = cursor.fetchall()

            if violations:
                raise RuntimeError(
                    f"Foreign key violations: {violations}"
                )

        cursor.execute("""
            INSERT INTO schema_migrations (
                version,
                name,
                applied_at
            )
            VALUES (?, ?, ?)
        """, (
            version,
            name,
            datetime.now(timezone.utc).isoformat()
        ))

        connection.commit()
        return "success"

    except Exception:
        connection.rollback()
        raise

    finally:
        if requires_foreign_keys_off and foreign_keys_enabled:
            connection.execute("PRAGMA foreign_keys = ON")


def migration_001_baseline(cursor):
    # Existing database schema.
    # No changes are required for this migration.
    pass



def migration_002_add_unknown_payment_status(cursor):

    cursor.execute("""
        CREATE TABLE payments_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL,
            amount INTEGER NOT NULL CHECK(amount > 0),
            currency TEXT NOT NULL,
            gateway TEXT NOT NULL,
            transaction_id TEXT UNIQUE,
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK(status IN (
                    'pending',
                    'paid',
                    'failed',
                    'unknown',
                    'cancelled',
                    'refund_pending',
                    'refunded'
                )),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            verified_at TEXT,
            last_checked_at TEXT,
            next_check_at TEXT,
            verification_attempts INTEGER NOT NULL DEFAULT 0,
            FOREIGN KEY(order_id) REFERENCES orders(id)
        )
    """)

    cursor.execute("""
        INSERT INTO payments_new (
            id,
            order_id,
            amount,
            currency,
            gateway,
            transaction_id,
            status,
            created_at,
            verified_at,
            last_checked_at,
            next_check_at,
            verification_attempts
        )
        SELECT
            id,
            order_id,
            amount,
            currency,
            gateway,
            transaction_id,
            status,
            created_at,
            verified_at,
            last_checked_at,
            next_check_at,
            verification_attempts
        FROM payments
    """)

    cursor.execute("DROP TABLE payments")

    cursor.execute("""
        ALTER TABLE payments_new
        RENAME TO payments
    """)

    cursor.execute("""
        CREATE INDEX idx_payments_order_id
        ON payments(order_id)
    """)


def migration_003_create_payment_attempts(cursor):

    cursor.execute("""
        CREATE TABLE payment_attempts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,

            payment_id INTEGER NOT NULL,

            operation TEXT NOT NULL
                CHECK(operation IN (
                    'create',
                    'verify',
                    'refund'
                )),

            attempt_number INTEGER NOT NULL
                CHECK(attempt_number > 0),

            idempotency_key TEXT,

            status TEXT NOT NULL
                CHECK(status IN (
                    'started',
                    'succeeded',
                    'failed',
                    'unknown',
                    'retryable'
                )),

            gateway_reference TEXT,

            http_status INTEGER
                CHECK(
                    http_status IS NULL
                    OR http_status BETWEEN 100 AND 599
                ),

            error_code TEXT,
            error_message TEXT,

            started_at TEXT NOT NULL,
            completed_at TEXT,
            next_retry_at TEXT,

            lease_token TEXT,
            lease_expires_at TEXT,

            UNIQUE(payment_id, operation, attempt_number),

            CHECK(
                (lease_token IS NULL AND lease_expires_at IS NULL)
                OR
                (lease_token IS NOT NULL AND lease_expires_at IS NOT NULL)
            ),

            FOREIGN KEY(payment_id)
                REFERENCES payments(id)
        )
    """)

    cursor.execute("""
        CREATE INDEX idx_payment_attempts_payment_id
        ON payment_attempts(payment_id)
    """)

    cursor.execute("""
        CREATE INDEX idx_payment_attempts_retry
        ON payment_attempts(status, next_retry_at)
        WHERE status IN ('unknown', 'retryable')
    """)

    cursor.execute("""
        CREATE INDEX idx_payment_attempts_lease
        ON payment_attempts(lease_expires_at)
        WHERE status = 'started'
    """)


def migration_004_add_payment_refunds(cursor):

    # 1. افزودن اطلاعات لینک پرداخت
    cursor.execute("""
        ALTER TABLE payments
        ADD COLUMN payment_url TEXT
    """)

    cursor.execute("""
        ALTER TABLE payments
        ADD COLUMN payment_url_expires_at TEXT
    """)

    # 2. ایجاد جدول مستقل بازپرداخت‌ها
    cursor.execute("""
        CREATE TABLE payment_refunds (
            id INTEGER PRIMARY KEY AUTOINCREMENT,

            payment_id INTEGER NOT NULL,

            amount INTEGER NOT NULL
                CHECK(amount > 0),

            currency TEXT NOT NULL
                CHECK(length(trim(currency)) > 0),

            status TEXT NOT NULL
                CHECK(status IN (
                    'pending',
                    'unknown',
                    'failed',
                    'succeeded'
                )),

            gateway_reference TEXT
                CHECK(
                     gateway_reference IS NULL
                     OR length(trim(gateway_reference)) > 0
                ),

            reason TEXT,

            created_at TEXT NOT NULL
                DEFAULT CURRENT_TIMESTAMP,

            updated_at TEXT NOT NULL
                DEFAULT CURRENT_TIMESTAMP,

            completed_at TEXT,

            FOREIGN KEY(payment_id)
                REFERENCES payments(id)
        )
    """)

    cursor.execute("""
        CREATE INDEX idx_payment_refunds_payment_id
        ON payment_refunds(payment_id)
    """)

    cursor.execute("""
        CREATE INDEX idx_payment_refunds_status
        ON payment_refunds(status)
    """)

    # 3. ساخت جدول جدید payment_attempts
    cursor.execute("""
        CREATE TABLE payment_attempts_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,

            payment_id INTEGER NOT NULL,

            refund_id INTEGER
                CHECK(refund_id IS NULL OR refund_id > 0),

            operation TEXT NOT NULL
                CHECK(operation IN ('create', 'verify', 'refund')),

            attempt_number INTEGER NOT NULL
                CHECK(attempt_number > 0),

            idempotency_key TEXT,

            status TEXT NOT NULL
                CHECK(status IN (
                    'started',
                    'succeeded',
                    'failed',
                    'unknown',
                    'retryable'
                )),

            gateway_reference TEXT,

            http_status INTEGER
                CHECK(
                    http_status IS NULL
                    OR http_status BETWEEN 100 AND 599
                ),

            error_code TEXT,

            error_message TEXT,

            started_at TEXT NOT NULL,

            completed_at TEXT,

            next_retry_at TEXT,

            lease_token TEXT,

            lease_expires_at TEXT,

            CHECK(
                (
                    operation = 'refund'
                    AND refund_id IS NOT NULL
                )
                OR
                (
                    operation IN ('create', 'verify')
                    AND refund_id IS NULL
                )
            ),

            CHECK(
                (lease_token IS NULL AND lease_expires_at IS NULL)
                OR
                (lease_token IS NOT NULL AND lease_expires_at IS NOT NULL)
            ),

            FOREIGN KEY(payment_id)
                REFERENCES payments(id),

            FOREIGN KEY(refund_id)
                REFERENCES payment_refunds(id)
        )
    """)

    # 4. انتقال تمام اطلاعات قبلی
    cursor.execute("""
        INSERT INTO payment_attempts_new (
            id,
            payment_id,
            refund_id,
            operation,
            attempt_number,
            idempotency_key,
            status,
            gateway_reference,
            http_status,
            error_code,
            error_message,
            started_at,
            completed_at,
            next_retry_at,
            lease_token,
            lease_expires_at
        )
        SELECT
            id,
            payment_id,
            NULL,
            operation,
            attempt_number,
            idempotency_key,
            status,
            gateway_reference,
            http_status,
            error_code,
            error_message,
            started_at,
            completed_at,
            next_retry_at,
            lease_token,
            lease_expires_at
        FROM payment_attempts
    """)

    # 5. جایگزینی جدول قدیمی با جدول جدید
    cursor.execute("""
        DROP TABLE payment_attempts
    """)

    cursor.execute("""
        ALTER TABLE payment_attempts_new
        RENAME TO payment_attempts
    """)

    # 6. ایجاد ایندکس‌های یکتای مستقل

    # Create و Verify
    cursor.execute("""
        CREATE UNIQUE INDEX
        idx_payment_attempts_operation_number
        ON payment_attempts(
            payment_id,
            operation,
            attempt_number
        )
        WHERE operation IN ('create', 'verify')
    """)

    # Refund
    cursor.execute("""
        CREATE UNIQUE INDEX
        idx_payment_attempts_refund_number
        ON payment_attempts(
            refund_id,
            attempt_number
        )
        WHERE operation = 'refund'
    """)

    # 7. بازسازی ایندکس‌های قبلی
    cursor.execute("""
        CREATE INDEX idx_payment_attempts_payment_id
        ON payment_attempts(payment_id)
    """)

    cursor.execute("""
        CREATE INDEX idx_payment_attempts_retry
        ON payment_attempts(status, next_retry_at)
        WHERE status IN ('unknown', 'retryable')
    """)

    cursor.execute("""
        CREATE INDEX idx_payment_attempts_lease
        ON payment_attempts(lease_expires_at)
        WHERE status = 'started'
    """)

    # 8. ایندکس جدید برای Refund
    cursor.execute("""
        CREATE INDEX idx_payment_attempts_refund_id
        ON payment_attempts(refund_id)
        WHERE refund_id IS NOT NULL
    """)

def migration_005_add_unique_refund_reference(cursor):

    cursor.execute("""
        CREATE UNIQUE INDEX
        idx_payment_refunds_gateway_reference_unique
        ON payment_refunds(gateway_reference)
        WHERE gateway_reference IS NOT NULL
    """)

MIGRATIONS = [
    (1, "baseline_existing_schema", migration_001_baseline),
    (2, "add_unknown_payment_status", migration_002_add_unknown_payment_status),
    (3, "create_payment_attempts", migration_003_create_payment_attempts),
    (4, "add_payment_refunds", migration_004_add_payment_refunds),
    (5, "add_unique_refund_reference", migration_005_add_unique_refund_reference),
]


def run_migrations(connection):
    for version, name, migration_function in MIGRATIONS:
        result = apply_migration(
            connection,
            version,
            name,
            migration_function,
            requires_foreign_keys_off=(version in (2, 4))
        )

        if result not in ("success", "already_applied"):
            raise RuntimeError(
                f"Migration {version} failed: {result}"
            )


def create_table():
    connection = connect_db()

    cursor = connection.cursor()

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            price INTEGER NOT NULL,
            stock INTEGER NOT NULL,
            model TEXT
        )
    """)

    connection.commit()
    connection.close()
    create_orders_table()  # Create the orders table when creating the products table

def add_image_column():
    connection = connect_db()
    cursor = connection.cursor()

    try:
        cursor.execute("""
            ALTER TABLE products
            ADD COLUMN image_file_id TEXT
        """)
        connection.commit()

    except sqlite3.OperationalError:
        pass

    connection.close()

def add_description_column():
    connection = connect_db()

    try:
        cursor = connection.cursor()

        cursor.execute("PRAGMA table_info(products)")
        columns = [column[1] for column in cursor.fetchall()]

        if "description" not in columns:
            cursor.execute("""
                ALTER TABLE products
                ADD COLUMN description TEXT
            """)

            connection.commit()

    finally:
        connection.close()


def create_orders_table():
    connection = connect_db()

    try:
        cursor = connection.cursor()

        # جدول سفارش‌ها
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                product_id INTEGER NOT NULL,
                product_name TEXT NOT NULL,
                price INTEGER NOT NULL,
                quantity INTEGER NOT NULL,
                total_price INTEGER NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                status TEXT NOT NULL DEFAULT 'active'
            )
        """)

        # بررسی ستون‌های موجود برای مهاجرت امن
        cursor.execute("PRAGMA table_info(orders)")
        columns = [column[1] for column in cursor.fetchall()]

        new_columns = {
            "status": "TEXT NOT NULL DEFAULT 'active'",
            "unit_price_rial": "INTEGER NOT NULL DEFAULT 0",
            "total_amount": "INTEGER NOT NULL DEFAULT 0",
            "currency": "TEXT NOT NULL DEFAULT 'IRR'",
            "expires_at": "TEXT",
            "stock_released": "INTEGER NOT NULL DEFAULT 0"
        }

        for column_name, column_type in new_columns.items():
            if column_name not in columns:
                cursor.execute(
                    f"ALTER TABLE orders ADD COLUMN "
                    f"{column_name} {column_type}"
                )

        # جلوگیری از ثبت تأیید سفارش تکراری
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS processed_confirmations (
                confirmation_id TEXT PRIMARY KEY
            )
        """)

        # جدول تلاش‌های پرداخت
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS payments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL,
                amount INTEGER NOT NULL CHECK(amount > 0),
                currency TEXT NOT NULL,
                gateway TEXT NOT NULL,
                transaction_id TEXT UNIQUE,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK(status IN (
                        'pending',
                        'paid',
                        'failed',
                        'cancelled',
                        'refund_pending',
                        'refunded'
                    )),
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                verified_at TEXT,
                last_checked_at TEXT,
                next_check_at TEXT,
                verification_attempts INTEGER NOT NULL DEFAULT 0,
                FOREIGN KEY(order_id) REFERENCES orders(id)
            )
        """)

        # هر سفارش می‌تواند چند تلاش پرداخت داشته باشد
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_payments_order_id
            ON payments(order_id)
        """)


        # ذخیره نتیجه شبیه‌سازی پرداخت‌های آزمایشی
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS test_payment_results (
                payment_id INTEGER PRIMARY KEY,
                simulated_status TEXT NOT NULL
                    CHECK(simulated_status IN (
                        'paid',
                        'failed',
                        'pending'
                    )),
                updated_at TEXT NOT NULL,
                FOREIGN KEY(payment_id) REFERENCES payments(id)
            )
        """)

        # تاریخچه رویدادهای پرداخت
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS payment_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL,
                payment_id INTEGER,
                event_type TEXT NOT NULL,
                gateway_event_id TEXT,
                details TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(order_id) REFERENCES orders(id),
                FOREIGN KEY(payment_id) REFERENCES payments(id)
            )
        """)

        # جلوگیری از پردازش دوباره یک رویداد درگاه
        cursor.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS
            idx_payment_logs_gateway_event
            ON payment_logs(gateway_event_id)
            WHERE gateway_event_id IS NOT NULL
        """)

        connection.commit()

    except sqlite3.Error:
        connection.rollback()
        raise

    finally:
        connection.close()


def set_test_payment_result(payment_id, result):

    from datetime import datetime, timezone

    if type(payment_id) is not int or payment_id <= 0:
        return "invalid_payment_id"

    if result not in ("paid", "failed", "pending"):
        return "invalid_result"

    connection = connect_db()

    try:
        cursor = connection.cursor()

        cursor.execute("BEGIN IMMEDIATE")

        cursor.execute("""
            SELECT gateway, status
            FROM payments
            WHERE id = ?
        """, (payment_id,))

        payment = cursor.fetchone()

        if payment is None:
            connection.rollback()
            return "payment_not_found"

        gateway, payment_status = payment

        if gateway != "test":
            connection.rollback()
            return "not_test_payment"

        if payment_status != "pending":
            connection.rollback()
            return "payment_already_processed"

        updated_at = datetime.now(timezone.utc).isoformat()

        cursor.execute("""
            INSERT INTO test_payment_results (
                payment_id,
                simulated_status,
                updated_at
            )
            VALUES (?, ?, ?)
            ON CONFLICT(payment_id)
            DO UPDATE SET
                simulated_status = excluded.simulated_status,
                updated_at = excluded.updated_at
        """, (
            payment_id,
            result,
            updated_at
        ))

        connection.commit()
        return "success"

    except sqlite3.Error:
        connection.rollback()
        raise

    finally:
        connection.close()


def get_test_payment_result(payment_id):

    if type(payment_id) is not int or payment_id <= 0:
        return "invalid_payment_id"

    connection = connect_db()

    try:
        cursor = connection.cursor()

        cursor.execute("""
            SELECT simulated_status
            FROM test_payment_results
            WHERE payment_id = ?
        """, (payment_id,))

        result = cursor.fetchone()

        if result is None:
            return "not_found"

        return result[0]

    finally:
        connection.close()

def get_payment_by_id(payment_id):

    if type(payment_id) is not int or payment_id <= 0:
        return "invalid_payment_id"

    connection = connect_db()

    try:
        cursor = connection.cursor()

        cursor.execute("""
            SELECT
                id,
                order_id,
                amount,
                currency,
                gateway,
                transaction_id,
                status
            FROM payments
            WHERE id = ?
        """, (payment_id,))

        payment = cursor.fetchone()

        if payment is None:
            return "payment_not_found"

        return {
            "id": payment[0],
            "order_id": payment[1],
            "amount": payment[2],
            "currency": payment[3],
            "gateway": payment[4],
            "transaction_id": payment[5],
            "status": payment[6]
        }

    finally:
        connection.close()

def save_payment_transaction_id(payment_id, transaction_id):

    if type(payment_id) is not int or payment_id <= 0:
        return "invalid_payment_id"

    if (
        not isinstance(transaction_id, str)
        or not transaction_id.strip()
    ):
        return "invalid_transaction_id"

    transaction_id = transaction_id.strip()

    connection = connect_db()

    try:
        cursor = connection.cursor()

        cursor.execute("BEGIN IMMEDIATE")

        cursor.execute("""
            SELECT transaction_id, status
            FROM payments
            WHERE id = ?
        """, (payment_id,))

        payment = cursor.fetchone()

        if payment is None:
            connection.rollback()
            return "payment_not_found"

        current_transaction_id, status = payment

        if status != "pending":
            connection.rollback()
            return "payment_not_pending"

        if current_transaction_id == transaction_id:
            connection.rollback()
            return "already_saved"

        if current_transaction_id is not None:
            connection.rollback()
            return "transaction_id_conflict"

        cursor.execute("""
            UPDATE payments
            SET transaction_id = ?
            WHERE id = ?
            AND transaction_id IS NULL
            AND status = 'pending'
        """, (transaction_id, payment_id))

        if cursor.rowcount != 1:
            connection.rollback()
            return "transaction_id_conflict"

        connection.commit()
        return "success"

    except sqlite3.IntegrityError:
        connection.rollback()
        return "transaction_id_already_used"

    except sqlite3.Error:
        connection.rollback()
        raise

    finally:
        connection.close()

def process_payment_result(
    payment_id,
    result,
    gateway_event_id=None
):

    from datetime import datetime, timezone, timedelta

    if type(payment_id) is not int or payment_id <= 0:
        return "invalid_payment_id"

    if result not in ("paid", "failed", "pending"):
        return "invalid_result"

    if gateway_event_id is not None:
        if (
            not isinstance(gateway_event_id, str)
            or not gateway_event_id.strip()
            or len(gateway_event_id) > 255
        ):
            return "invalid_event_id"

    connection = connect_db()

    try:
        cursor = connection.cursor()

        cursor.execute("BEGIN IMMEDIATE")

        now = datetime.now(timezone.utc)
        now_text = now.isoformat()

        # بررسی تکراری نبودن رویداد درگاه
        if gateway_event_id is not None:

            cursor.execute("""
                SELECT id
                FROM payment_logs
                WHERE gateway_event_id = ?
            """, (gateway_event_id,))

            if cursor.fetchone() is not None:
                connection.rollback()
                return "duplicate_event"

        # دریافت اطلاعات پرداخت و سفارش
        cursor.execute("""
            SELECT
                p.order_id,
                p.status,
                o.status,
                o.expires_at,
                o.product_id,
                o.quantity,
                o.stock_released,
                p.verification_attempts
            FROM payments p
            JOIN orders o ON o.id = p.order_id
            WHERE p.id = ?
        """, (payment_id,))

        payment = cursor.fetchone()

        if payment is None:
            connection.rollback()
            return "payment_not_found"

        (
            order_id,
            payment_status,
            order_status,
            expires_at,
            product_id,
            quantity,
            stock_released,
            verification_attempts
        ) = payment

        # جلوگیری از پردازش دوباره پرداخت
        if payment_status != "pending":
            connection.rollback()
            return "already_processed"


        # نتیجه نامشخص
        if result == "pending":

            new_attempts = verification_attempts + 1

            backoff_minutes = {
                1: 1,
                2: 2,
                3: 5,
                4: 10
            }

            delay = backoff_minutes.get(new_attempts)

            # اگر هنوز فرصت بررسی مجدد وجود دارد
            if delay is not None:

                next_check = (
                    now + timedelta(minutes=delay)
                ).isoformat()

                cursor.execute("""
                    UPDATE payments
                    SET
                        last_checked_at = ?,
                        next_check_at = ?,
                        verification_attempts = ?
                    WHERE id = ? AND status = 'pending'
                """, (
                    now_text,
                    next_check,
                    new_attempts,
                    payment_id
                ))

                event_type = "payment_pending"

                details = (
                    f"Payment still pending. "
                    f"Next verification in {delay} minutes."
                )

            # پس از چهار نوبت بررسی مجدد، ارجاع به مدیر
            else:

                cursor.execute("""
                    UPDATE payments
                    SET
                        last_checked_at = ?,
                        next_check_at = NULL,
                        verification_attempts = ?
                    WHERE id = ? AND status = 'pending'
                """, (
                    now_text,
                    new_attempts,
                    payment_id
                ))

                cursor.execute("""
                    UPDATE orders
                    SET status = 'payment_review'
                    WHERE id = ?
                """, (order_id,))

                event_type = "payment_needs_admin_review"

                details = (
                    "Payment remains uncertain after "
                    "all verification retries. "
                    "Admin review required."
                )

            cursor.execute("""
                INSERT INTO payment_logs (
                    order_id,
                    payment_id,
                    event_type,
                    gateway_event_id,
                    details
                )
                VALUES (?, ?, ?, ?, ?)
            """, (
                order_id,
                payment_id,
                event_type,
                gateway_event_id,
                details
            ))

            connection.commit()

            if delay is not None:
                return "still_pending"

            return "payment_review"

        # پردازش پرداخت موفق
        if result == "paid":

            # فقط سفارش‌های پرداختی جدید مجاز هستند
            if order_status not in (
                "pending_payment",
                "payment_review",
                "cancelled"
            ):
                connection.rollback()
                return "invalid_order_status"

            is_on_time = False

            # فعال‌سازی فقط در صورتی مجاز است که:
            # سفارش در انتظار پرداخت باشد،
            # موجودی هنوز آزاد نشده باشد،
            # و مهلت پرداخت تمام نشده باشد.
            if (
                order_status == "pending_payment"
                and stock_released == 0
                and expires_at
            ):

                try:
                    expiry_time = datetime.fromisoformat(
                        expires_at
                    )

                    if expiry_time.tzinfo is None:
                        expiry_time = expiry_time.replace(
                            tzinfo=timezone.utc
                        )

                    is_on_time = now < expiry_time

                except ValueError:
                    is_on_time = False

            new_order_status = (
                "active" if is_on_time else "payment_review"
            )

            cursor.execute("""
                UPDATE payments
                SET
                    status = 'paid',
                    verified_at = ?,
                    last_checked_at = ?,
                    next_check_at = NULL
                WHERE id = ? AND status = 'pending'
            """, (
                now_text,
                now_text,
                payment_id
            ))

            if cursor.rowcount != 1:
                connection.rollback()
                return "error"

            cursor.execute("""
                UPDATE orders
                SET status = ?
                WHERE id = ?
            """, (new_order_status, order_id))

            event_type = (
                "payment_verified"
                if is_on_time
                else "late_payment_detected"
            )

            details = (
                "Payment verified successfully"
                if is_on_time
                else (
                    "Payment succeeded but order requires "
                    "admin review. Stock was not reactivated."
                )
            )

            cursor.execute("""
                INSERT INTO payment_logs (
                    order_id,
                    payment_id,
                    event_type,
                    gateway_event_id,
                    details
                )
                VALUES (?, ?, ?, ?, ?)
            """, (
                order_id,
                payment_id,
                event_type,
                gateway_event_id,
                details
            ))

            connection.commit()

            if is_on_time:
                return "success"

            return "payment_review"

        # پردازش پرداخت ناموفق
        if result == "failed":

            if order_status not in (
                "pending_payment",
                "payment_review",
            ):
                connection.rollback()
                return "invalid_order_status"

            cursor.execute("""
                UPDATE payments
                SET
                    status = 'failed',
                    verified_at = ?,
                    last_checked_at = ?,
                    next_check_at = NULL
                WHERE id = ? AND status = 'pending'
            """, (
                now_text,
                now_text,
                payment_id
            ))

            if cursor.rowcount != 1:
                connection.rollback()
                return "error"

            product_missing = False

            # آزادسازی موجودی فقط یک بار


            if stock_released == 0:

                cursor.execute("""
                    UPDATE products
                    SET stock = stock + ?
                    WHERE id = ?
                """, (quantity, product_id))

                product_missing = cursor.rowcount == 0

            cursor.execute("""
                UPDATE orders
                SET
                    status = 'cancelled',
                    stock_released = 1
                WHERE id = ?
                AND status IN ('pending_payment', 'payment_review')
            """, (order_id,))

            cursor.execute("""
                INSERT INTO payment_logs (
                    order_id,
                    payment_id,
                    event_type,
                    gateway_event_id,
                    details
                )
                VALUES (?, ?, ?, ?, ?)
            """, (
                order_id,
                payment_id,
                "payment_failed",
                gateway_event_id,
                "Payment definitively failed; order cancelled"
            ))

            connection.commit()

            if product_missing:
                return "success_product_missing"

            return "failed_and_cancelled"

    except sqlite3.Error:
        connection.rollback()
        raise

    finally:
        connection.close()



def create_payment_refund(payment_id, reason=None):

    from datetime import datetime, timezone

    if type(payment_id) is not int or payment_id <= 0:
        return {
            "success": False,
            "reason": "invalid_payment_id"
        }

    if reason is not None:
        if not isinstance(reason, str) or len(reason) > 500:
            return {
                "success": False,
                "reason": "invalid_reason"
            }

        reason = reason.strip() or None

    connection = connect_db()

    try:
        cursor = connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")

        cursor.execute("""
            SELECT amount, currency, status
            FROM payments
            WHERE id = ?
        """, (payment_id,))

        payment = cursor.fetchone()

        if payment is None:
            connection.rollback()
            return {
                "success": False,
                "reason": "payment_not_found"
            }

        amount, currency, payment_status = payment

        # بررسی Refundهای قبلی
        cursor.execute("""
            SELECT id, status
            FROM payment_refunds
            WHERE payment_id = ?
            ORDER BY id DESC
        """, (payment_id,))

        previous_refunds = cursor.fetchall()

        for previous_refund_id, previous_status in previous_refunds:

            if previous_status == "unknown":
                connection.rollback()
                return {
                    "success": False,
                    "reason": "reconciliation_required",
                    "refund_id": previous_refund_id,
                    "refund_status": previous_status
                }

            if previous_status == "succeeded":
                connection.rollback()
                return {
                    "success": False,
                    "reason": "refund_already_completed",
                    "refund_id": previous_refund_id,
                    "refund_status": previous_status
                }

            if previous_status == "pending":

                if payment_status != "refund_pending":
                    connection.rollback()
                    return {
                        "success": False,
                        "reason": "refund_payment_status_conflict",
                        "refund_id": previous_refund_id,
                        "refund_status": previous_status
                    }

                cursor.execute("""
                    SELECT amount, currency, reason
                    FROM payment_refunds
                    WHERE id = ?
                """, (previous_refund_id,))

                refund_data = cursor.fetchone()

                connection.commit()

                return {
                    "success": True,
                    "reason": "existing_refund_recovered",
                    "refund_id": previous_refund_id,
                    "payment_id": payment_id,
                    "amount": refund_data[0],
                    "currency": refund_data[1],
                    "status": "pending"
                }

        # اگر Refund فعال وجود ندارد، Payment باید paid باشد
        if payment_status != "paid":
            connection.rollback()
            return {
                "success": False,
                "reason": "payment_not_refundable"
            }

        now_text = datetime.now(timezone.utc).isoformat()

        cursor.execute("""
            INSERT INTO payment_refunds (
                payment_id,
                amount,
                currency,
                status,
                reason,
                created_at,
                updated_at
            )
            VALUES (?, ?, ?, 'pending', ?, ?, ?)
        """, (
            payment_id,
            amount,
            currency,
            reason,
            now_text,
            now_text
        ))

        refund_id = cursor.lastrowid

        cursor.execute("""
            UPDATE payments
            SET status = 'refund_pending'
            WHERE id = ?
              AND status = 'paid'
        """, (payment_id,))

        if cursor.rowcount != 1:
            connection.rollback()
            return {
                "success": False,
                "reason": "payment_update_conflict"
            }

        connection.commit()

        return {
            "success": True,
            "reason": "refund_created",
            "refund_id": refund_id,
            "payment_id": payment_id,
            "amount": amount,
            "currency": currency,
            "status": "pending"
        }

    except sqlite3.Error:
        connection.rollback()
        raise

    finally:
        connection.close()



def get_payment_refund_by_id(refund_id):

    if type(refund_id) is not int or refund_id <= 0:
        return "invalid_refund_id"

    connection = connect_db()

    try:
        cursor = connection.cursor()

        cursor.execute("""
            SELECT
                id,
                payment_id,
                amount,
                currency,
                status,
                gateway_reference,
                reason,
                created_at,
                updated_at
            FROM payment_refunds
            WHERE id = ?
        """, (refund_id,))

        refund = cursor.fetchone()

        if refund is None:
            return "refund_not_found"

        return {
            "id": refund[0],
            "payment_id": refund[1],
            "amount": refund[2],
            "currency": refund[3],
            "status": refund[4],
            "gateway_reference": refund[5],
            "reason": refund[6],
            "created_at": refund[7],
            "updated_at": refund[8]
        }

    except sqlite3.Error:
        raise

    finally:
        connection.close()


def create_payment_attempt(
    payment_id,
    operation,
    idempotency_key=None,
    lease_seconds=60,
    refund_id=None
):
    from datetime import datetime, timedelta, timezone
    import uuid

    if type(payment_id) is not int or payment_id <= 0:
        return {"success": False, "reason": "invalid_payment_id"}

    if not isinstance(operation, str) or operation not in (
        "create", "verify", "refund"
    ):
        return {"success": False, "reason": "invalid_operation"}

    if type(lease_seconds) is not int or not 10 <= lease_seconds <= 900:
        return {"success": False, "reason": "invalid_lease_seconds"}

    if operation == "refund":
        if type(refund_id) is not int or refund_id <= 0:
            return {"success": False, "reason": "invalid_refund_id"}
    elif refund_id is not None:
        return {"success": False, "reason": "unexpected_refund_id"}

    if idempotency_key is not None:
        if (
            not isinstance(idempotency_key, str)
            or not idempotency_key.strip()
            or len(idempotency_key) > 255
            or idempotency_key != idempotency_key.strip()
        ):
            return {"success": False, "reason": "invalid_idempotency_key"}

    if operation == "verify" and idempotency_key is not None:
        return {
            "success": False,
            "reason": "verify_does_not_use_idempotency_key"
        }

    connection = connect_db()

    try:
        cursor = connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")

        now = datetime.now(timezone.utc)
        now_text = now.isoformat()

        lease_expires_at = (
            now + timedelta(seconds=lease_seconds)
        ).isoformat()

        cursor.execute("""
            SELECT status
            FROM payments
            WHERE id = ?
        """, (payment_id,))

        payment = cursor.fetchone()

        if payment is None:
            connection.rollback()
            return {"success": False, "reason": "payment_not_found"}

        payment_status = payment[0]

        # پیدا کردن Attemptهای دارای Lease منقضی‌شده
        cursor.execute("""
            SELECT id, operation, refund_id
            FROM payment_attempts
            WHERE payment_id = ?
              AND status = 'started'
              AND (
                  lease_expires_at IS NULL
                  OR lease_expires_at <= ?
              )
        """, (payment_id, now_text))

        expired_attempts = cursor.fetchall()

        # مدیریت Attemptهای منقضی‌شده
        expired_operations = set()
        expired_refund_ids = set()

        for row in expired_attempts:
            expired_operation = row[1]
            expired_refund_id = row[2]

            expired_operations.add(expired_operation)

            if expired_refund_id is not None:
                expired_refund_ids.add(expired_refund_id)

        cursor.execute("""
            UPDATE payment_attempts
            SET
                status = 'unknown',
                completed_at = ?,
                lease_token = NULL,
                lease_expires_at = NULL
            WHERE payment_id = ?
            AND status = 'started'
            AND (
                lease_expires_at IS NULL
                OR lease_expires_at <= ?
            )
        """, (now_text, payment_id, now_text))

        # اگر Create یا Verify منقضی شده باشد،
        # وضعیت Payment باید unknown شود.
        if expired_operations.intersection({"create", "verify"}):
            cursor.execute("""
                UPDATE payments
                SET
                    status = 'unknown',
                    last_checked_at = ?,
                    next_check_at = NULL
                WHERE id = ?
                AND status IN ('pending', 'unknown')
            """, (now_text, payment_id))

            payment_status = "unknown"

        # Attemptهای Refund منقضی‌شده
        for expired_refund_id in expired_refund_ids:
            cursor.execute("""
                UPDATE payment_refunds
                SET
                    status = 'unknown',
                    updated_at = ?
                WHERE id = ?
                AND status = 'pending'
            """, (now_text, expired_refund_id))

            cursor.execute("""
                UPDATE payments
                SET status = 'refund_pending'
                WHERE id = ?
                AND status = 'refund_pending'
            """, (payment_id,))

        allowed_statuses = {
            "create": ("pending",),
            "verify": ("pending", "unknown"),
            "refund": ("refund_pending",)
        }

        if payment_status not in allowed_statuses[operation]:
            connection.commit()
            return {
                "success": False,
                "reason": "invalid_payment_status"
            }

        # بررسی مالکیت و وضعیت Refund
        if operation == "refund":
            cursor.execute("""
                SELECT status
                FROM payment_refunds
                WHERE id = ?
                  AND payment_id = ?
            """, (refund_id, payment_id))

            refund = cursor.fetchone()

            if refund is None:
                connection.commit()
                return {
                    "success": False,
                    "reason": "refund_not_found"
                }

            refund_status = refund[0]

            if refund_status == "unknown":
                connection.commit()
                return {
                    "success": False,
                    "reason": "reconciliation_required"
                }

            if refund_status != "pending":
                connection.commit()
                return {
                    "success": False,
                    "reason": "invalid_refund_status"
                }

        # جلوگیری از اجرای هم‌زمان عملیات روی یک Payment
        cursor.execute("""
            SELECT id
            FROM payment_attempts
            WHERE payment_id = ?
              AND status = 'started'
              AND lease_expires_at > ?
            LIMIT 1
        """, (payment_id, now_text))

        if cursor.fetchone() is not None:
            connection.commit()
            return {
                "success": False,
                "reason": "attempt_in_progress"
            }

        # دریافت آخرین Attempt در محدوده همان عملیات
        if operation == "refund":
            cursor.execute("""
                SELECT
                    attempt_number,
                    status,
                    idempotency_key,
                    next_retry_at
                FROM payment_attempts
                WHERE refund_id = ?
                  AND operation = 'refund'
                ORDER BY attempt_number DESC
                LIMIT 1
            """, (refund_id,))
        else:
            cursor.execute("""
                SELECT
                    attempt_number,
                    status,
                    idempotency_key,
                    next_retry_at
                FROM payment_attempts
                WHERE payment_id = ?
                  AND operation = ?
                ORDER BY attempt_number DESC
                LIMIT 1
            """, (payment_id, operation))

        previous_attempt = cursor.fetchone()
        previous_key = None

        if previous_attempt is not None:
            (
                previous_number,
                previous_status,
                previous_key,
                previous_retry_at
            ) = previous_attempt

            if (
                previous_status == "succeeded"
                and operation in ("create", "refund")
            ):
                connection.commit()
                return {
                    "success": False,
                    "reason": "operation_already_succeeded"
                }

            if (
                previous_status == "unknown"
                and operation in ("create", "refund")
            ):
                connection.commit()
                return {
                    "success": False,
                    "reason": "reconciliation_required"
                }

            if previous_status == "failed":
                connection.commit()
                return {
                    "success": False,
                    "reason": "previous_attempt_failed"
                }

            if previous_status == "retryable" and previous_retry_at is None:
                connection.commit()
                return {
                    "success": False,
                    "reason": "invalid_retry_time"
                }
            if previous_status == "retryable":
                if previous_retry_at is not None:
                    try:
                        retry_time = datetime.fromisoformat(
                            previous_retry_at
                        )

                        if retry_time.tzinfo is None:
                            retry_time = retry_time.replace(
                                tzinfo=timezone.utc
                            )

                        if retry_time > now:
                            connection.commit()
                            return {
                                "success": False,
                                "reason": "retry_not_due",
                                "next_retry_at": previous_retry_at
                            }

                    except ValueError:
                        connection.commit()
                        return {
                            "success": False,
                            "reason": "invalid_retry_time"
                        }

            if operation in ("create", "refund"):
                if previous_key is not None:
                    if (
                        idempotency_key is not None
                        and idempotency_key != previous_key
                    ):
                        connection.commit()
                        return {
                            "success": False,
                            "reason": "idempotency_key_mismatch"
                        }

                    idempotency_key = previous_key

                elif operation in ("create", "refund"):
                    connection.commit()
                    return {
                        "success": False,
                        "reason": "missing_previous_idempotency_key"
                    }

        elif operation in ("create", "refund"):
            if idempotency_key is None:
                idempotency_key = uuid.uuid4().hex

        # محاسبه شماره Attempt بعدی
        if operation == "refund":
            cursor.execute("""
                SELECT COALESCE(MAX(attempt_number), 0) + 1
                FROM payment_attempts
                WHERE refund_id = ?
                  AND operation = 'refund'
            """, (refund_id,))
        else:
            cursor.execute("""
                SELECT COALESCE(MAX(attempt_number), 0) + 1
                FROM payment_attempts
                WHERE payment_id = ?
                  AND operation = ?
            """, (payment_id, operation))

        attempt_number = cursor.fetchone()[0]

        lease_token = uuid.uuid4().hex

        cursor.execute("""
            INSERT INTO payment_attempts (
                payment_id,
                refund_id,
                operation,
                attempt_number,
                idempotency_key,
                status,
                started_at,
                lease_token,
                lease_expires_at
            )
            VALUES (?, ?, ?, ?, ?, 'started', ?, ?, ?)
        """, (
            payment_id,
            refund_id,
            operation,
            attempt_number,
            idempotency_key,
            now_text,
            lease_token,
            lease_expires_at
        ))

        attempt_id = cursor.lastrowid

        connection.commit()

        return {
            "success": True,
            "reason": "attempt_created",
            "attempt_id": attempt_id,
            "attempt_number": attempt_number,
            "refund_id": refund_id,
            "idempotency_key": idempotency_key,
            "lease_token": lease_token,
            "lease_expires_at": lease_expires_at
        }

    except sqlite3.Error:
        connection.rollback()
        raise

    finally:
        connection.close()


def _finalize_create(
    cursor,
    attempt,
    result_status,
    gateway_reference=None,
    payment_url=None,
    payment_url_expires_at=None,
    next_retry_at=None
):
    from datetime import datetime, timezone

    (
        attempt_id,
        payment_id,
        order_id,
        attempt_number,
        payment_status,
        order_status
    ) = attempt

    allowed_results = (
        "succeeded",
        "failed",
        "unknown",
        "retryable"
    )

    if result_status not in allowed_results:
        return {
            "success": False,
            "reason": "invalid_result_status"
        }

    if payment_status != "pending":
        return {
            "success": False,
            "reason": "invalid_payment_status"
        }

    if order_status != "pending_payment":
        return {
            "success": False,
            "reason": "invalid_order_status"
        }

    if result_status == "succeeded":
        if (
            not isinstance(gateway_reference, str)
            or not gateway_reference.strip()
            or len(gateway_reference) > 255
        ):
            return {
                "success": False,
                "reason": "invalid_gateway_reference"
            }

        if (
            not isinstance(payment_url, str)
            or not payment_url.strip()
            or len(payment_url) > 2048
        ):
            return {
                "success": False,
                "reason": "invalid_payment_url"
            }

        gateway_reference = gateway_reference.strip()
        payment_url = payment_url.strip()

        # جلوگیری از ثبت شناسه متعلق به Payment دیگر
        cursor.execute("""
            SELECT id
            FROM payments
            WHERE transaction_id = ?
              AND id != ?
        """, (gateway_reference, payment_id))

        if cursor.fetchone() is not None:
            return {
                "success": False,
                "reason": "duplicate_gateway_reference"
            }

    if result_status in ("unknown", "retryable"):
        if next_retry_at is not None:
            if not isinstance(next_retry_at, str):
                return {
                    "success": False,
                    "reason": "invalid_retry_time"
                }

            try:
                retry_time = datetime.fromisoformat(next_retry_at)

                if (
                    retry_time.tzinfo is None
                    or retry_time.utcoffset() is None
                ):
                    return {
                        "success": False,
                        "reason": "timezone_required_for_retry_time"
                    }

            except (ValueError, TypeError):
                return {"success": False, "reason": "invalid_retry_time"}


    if payment_url_expires_at is not None:
        if not isinstance(payment_url_expires_at, str):
            return {
                "success": False,
                "reason": "invalid_payment_url_expiry"
            }

        try:
            datetime.fromisoformat(
                payment_url_expires_at.replace("Z", "+00:00")
            )
        except ValueError:
            return {
                "success": False,
                "reason": "invalid_payment_url_expiry"
            }

    now_text = datetime.now(timezone.utc).isoformat()

    if result_status == "succeeded":

        cursor.execute("""
            UPDATE payments
            SET
                status = 'pending',
                transaction_id = ?,
                payment_url = ?,
                payment_url_expires_at = ?,
                last_checked_at = ?,
                next_check_at = NULL
            WHERE id = ?
              AND status = 'pending'
        """, (
            gateway_reference,
            payment_url,
            payment_url_expires_at,
            now_text,
            payment_id
        ))

        event_type = "payment_request_created"
        details = "Payment request created successfully."

    elif result_status == "failed":

        cursor.execute("""
            UPDATE payments
            SET
                status = 'failed',
                last_checked_at = ?,
                next_check_at = NULL
            WHERE id = ?
              AND status = 'pending'
        """, (now_text, payment_id))

        event_type = "payment_request_failed"
        details = "Payment request creation failed definitively."

    elif result_status == "unknown":

        cursor.execute("""
            UPDATE payments
            SET
                status = 'unknown',
                last_checked_at = ?,
                next_check_at = ?
            WHERE id = ?
              AND status = 'pending'
        """, (
            now_text,
            next_retry_at,
            payment_id
        ))

        event_type = "payment_request_unknown"
        details = "Payment request creation outcome is unknown."

    else:  # retryable

        cursor.execute("""
            UPDATE payments
            SET
                status = 'pending',
                last_checked_at = ?,
                next_check_at = ?
            WHERE id = ?
              AND status = 'pending'
        """, (
            now_text,
            next_retry_at,
            payment_id
        ))

        event_type = "payment_request_retryable"
        details = "Payment request creation can be retried."

    if cursor.rowcount != 1:
        return {
            "success": False,
            "reason": "payment_update_conflict"
        }

    cursor.execute("""
        INSERT INTO payment_logs (
            order_id,
            payment_id,
            event_type,
            details
        )
        VALUES (?, ?, ?, ?)
    """, (
        order_id,
        payment_id,
        event_type,
        details
    ))

    return {
        "success": True,
        "reason": "create_finalized",
        "attempt_id": attempt_id,
        "attempt_number": attempt_number,
        "payment_id": payment_id,
        "status": result_status
    }


def _finalize_verify(
    cursor,
    attempt,
    verification_result,
    next_retry_at=None
):
    from datetime import datetime, timezone

    (
        attempt_id,
        payment_id,
        order_id,
        attempt_number,
        payment_status,
        order_status,
        expires_at,
        product_id,
        quantity,
        stock_released
    ) = attempt

    allowed_results = ("paid", "failed", "pending")

    if verification_result not in allowed_results:
        return {
            "success": False,
            "reason": "invalid_verification_result"
        }

    if payment_status not in ("pending", "unknown"):
        return {
            "success": False,
            "reason": "invalid_payment_status"
        }

    if order_status not in (
        "pending_payment",
        "payment_review",
        "cancelled"
    ):
        return {
            "success": False,
            "reason": "invalid_order_status"
        }

    now = datetime.now(timezone.utc)
    now_text = now.isoformat()


    if verification_result == "pending":

        cursor.execute("""
            SELECT verification_attempts
            FROM payments
            WHERE id = ?
        """, (payment_id,))

        row = cursor.fetchone()

        if row is None:
            return {
                "success": False,
                "reason": "payment_not_found"
            }

        verification_attempts = row[0] + 1

        # سه بررسی اول باید زمان بررسی بعدی داشته باشند.
        if verification_attempts < 4:
            if not isinstance(next_retry_at, str):
                return {
                    "success": False,
                    "reason": "retry_time_required"
                }

            try:
                retry_time = datetime.fromisoformat(
                    next_retry_at.replace("Z", "+00:00")
                )
            except ValueError:
                return {
                    "success": False,
                    "reason": "invalid_retry_time"
                }

            if retry_time.tzinfo is None:
                return {
                    "success": False,
                    "reason": "retry_time_timezone_required"
                }

            result_reason = "still_pending"

        else:
            # پس از چهارمین بررسی، سفارش نیازمند بررسی دستی است.
            next_retry_at = None

            cursor.execute("""
                UPDATE orders
                SET status = 'payment_review'
                WHERE id = ?
                AND status = 'pending_payment'
            """, (order_id,))

            if order_status == "pending_payment" and cursor.rowcount != 1:
                return {
                    "success": False,
                    "reason": "order_update_conflict"
                }

            result_reason = "payment_review"

        cursor.execute("""
            UPDATE payments
            SET
                status = 'unknown',
                verification_attempts = ?,
                last_checked_at = ?,
                next_check_at = ?
            WHERE id = ?
            AND status IN ('pending', 'unknown')
        """, (
            verification_attempts,
            now_text,
            next_retry_at,
            payment_id
        ))

        if cursor.rowcount != 1:
            return {
                "success": False,
                "reason": "payment_update_conflict"
            }

        cursor.execute("""
            INSERT INTO payment_logs (
                order_id,
                payment_id,
                event_type,
                details
            )
            VALUES (?, ?, ?, ?)
        """, (
            order_id,
            payment_id,
            "payment_verification_pending",
            f"Verification attempt {verification_attempts} is still pending."
        ))

        return {
            "success": True,
            "reason": result_reason,
            "attempt_id": attempt_id,
            "attempt_number": attempt_number,
            "payment_id": payment_id,
            "verification_attempts": verification_attempts
        }


    if verification_result == "paid":
        should_activate_order = False

        if order_status == "pending_payment" and not stock_released:
            try:
                expiry = datetime.fromisoformat(
                    expires_at.replace("Z", "+00:00")
                )
                if expiry.tzinfo is None:
                    expiry = expiry.replace(tzinfo=timezone.utc)

                should_activate_order = now <= expiry
            except (ValueError, AttributeError):
                should_activate_order = False

        cursor.execute("""
            UPDATE payments
            SET
                status = 'paid',
                verified_at = ?,
                last_checked_at = ?,
                next_check_at = NULL
            WHERE id = ?
              AND status IN ('pending', 'unknown')
        """, (now_text, now_text, payment_id))

        if cursor.rowcount != 1:
            return {
                "success": False,
                "reason": "payment_update_conflict"
            }

        if should_activate_order:
            cursor.execute("""
                UPDATE orders
                SET status = 'active'
                WHERE id = ?
                  AND status = 'pending_payment'
                  AND stock_released = 0
            """, (order_id,))

            if cursor.rowcount != 1:
                return {
                    "success": False,
                    "reason": "order_update_conflict"
                }

            event_type = "payment_verified"
            result_reason = "payment_success"

        else:
            cursor.execute("""
                UPDATE orders
                SET status = 'payment_review'
                WHERE id = ?
                  AND status IN (
                      'pending_payment',
                      'cancelled',
                      'payment_review'
                  )
            """, (order_id,))

            if cursor.rowcount != 1:
                return {
                    "success": False,
                    "reason": "order_update_conflict"
                }

            event_type = "late_payment_received"
            result_reason = "payment_review"

        details = (
            "Payment verified successfully."
            if result_reason == "payment_success"
            else "Payment received but requires manual order review."
        )

        cursor.execute("""
            INSERT INTO payment_logs (
                order_id,
                payment_id,
                event_type,
                details
            )
            VALUES (?, ?, ?, ?)
        """, (
            order_id,
            payment_id,
            event_type,
            details
        ))

        return {
            "success": True,
            "reason": result_reason,
            "attempt_id": attempt_id,
            "attempt_number": attempt_number,
            "payment_id": payment_id
        }

    # نتیجه قطعی: پرداخت ناموفق
    cursor.execute("""
        UPDATE payments
        SET
            status = 'failed',
            last_checked_at = ?,
            next_check_at = NULL
        WHERE id = ?
          AND status IN ('pending', 'unknown')
    """, (now_text, payment_id))

    if cursor.rowcount != 1:
        return {
            "success": False,
            "reason": "payment_update_conflict"
        }

    if order_status in ("pending_payment", "payment_review") and not stock_released:
        cursor.execute("""
            UPDATE orders
            SET
                status = 'cancelled',
                stock_released = 1
            WHERE id = ?
              AND stock_released = 0
        """, (order_id,))

        if cursor.rowcount != 1:
            return {
                "success": False,
                "reason": "order_update_conflict"
            }

        cursor.execute("""
            UPDATE products
            SET stock = stock + ?
            WHERE id = ?
        """, (quantity, product_id))

        product_missing = cursor.rowcount == 0

    else:
        product_missing = False

    cursor.execute("""
        INSERT INTO payment_logs (
            order_id,
            payment_id,
            event_type,
            details
        )
        VALUES (?, ?, ?, ?)
    """, (
        order_id,
        payment_id,
        "payment_verification_failed",
        "Payment was definitively rejected by the gateway."
    ))

    return {
        "success": True,
        "reason": (
            "success_product_missing"
            if product_missing
            else "failed_and_cancelled"
        ),
        "attempt_id": attempt_id,
        "attempt_number": attempt_number,
        "payment_id": payment_id
    }


def _finalize_refund(
    cursor,
    payment_id,
    refund_id,
    order_id,
    payment_status,
    result_status,
    gateway_reference=None,
    next_retry_at=None
):
    from datetime import datetime, timezone

    if payment_status != "refund_pending":
        return {
            "success": False,
            "reason": "invalid_payment_status"
        }

    if result_status not in (
        "succeeded",
        "failed",
        "unknown",
        "retryable"
    ):
        return {
            "success": False,
            "reason": "invalid_result_status"
        }

    cursor.execute("""
        SELECT status
        FROM payment_refunds
        WHERE id = ?
          AND payment_id = ?
    """, (refund_id, payment_id))

    refund = cursor.fetchone()

    if refund is None:
        return {
            "success": False,
            "reason": "refund_not_found"
        }

    if refund[0] != "pending":
        return {
            "success": False,
            "reason": "invalid_refund_status"
        }

    now_text = datetime.now(timezone.utc).isoformat()

    if result_status == "succeeded":

        if (
            not isinstance(gateway_reference, str)
            or not gateway_reference.strip()
            or len(gateway_reference) > 255
        ):
            return {
                "success": False,
                "reason": "invalid_gateway_reference"
            }

        gateway_reference = gateway_reference.strip()

                # جلوگیری از ثبت شناسه بازپرداخت متعلق به Refund دیگر
        cursor.execute("""
            SELECT id
            FROM payment_refunds
            WHERE gateway_reference = ?
              AND id != ?
        """, (
            gateway_reference,
            refund_id
        ))

        if cursor.fetchone() is not None:
            return {
                "success": False,
                "reason": "duplicate_gateway_reference"
            }

        cursor.execute("""
            UPDATE payment_refunds
            SET
                status = 'succeeded',
                gateway_reference = ?,
                updated_at = ?,
                completed_at = ?
            WHERE id = ?
              AND payment_id = ?
              AND status = 'pending'
        """, (
            gateway_reference,
            now_text,
            now_text,
            refund_id,
            payment_id
        ))

        if cursor.rowcount != 1:
            return {
                "success": False,
                "reason": "refund_update_conflict"
            }

        cursor.execute("""
            UPDATE payments
            SET status = 'refunded'
            WHERE id = ?
              AND status = 'refund_pending'
        """, (payment_id,))

        event_type = "refund_succeeded"
        details = "Refund completed successfully."

        if cursor.rowcount != 1:
            return {
                "success": False,
                "reason": "payment_update_conflict"
            }

    elif result_status == "failed":

        cursor.execute("""
            UPDATE payment_refunds
            SET
                status = 'failed',
                updated_at = ?,
                completed_at = ?
            WHERE id = ?
              AND payment_id = ?
              AND status = 'pending'
        """, (
            now_text,
            now_text,
            refund_id,
            payment_id
        ))

        if cursor.rowcount != 1:
            return {
                "success": False,
                "reason": "refund_update_conflict"
            }

        cursor.execute("""
            UPDATE payments
            SET status = 'paid'
            WHERE id = ?
              AND status = 'refund_pending'
        """, (payment_id,))

        if cursor.rowcount != 1:
            return {
                "success": False,
                "reason": "payment_update_conflict"
            }

        event_type = "refund_failed"
        details = "Gateway definitively rejected the refund."

    elif result_status == "unknown":

        cursor.execute("""
            UPDATE payment_refunds
            SET
                status = 'unknown',
                updated_at = ?
            WHERE id = ?
              AND payment_id = ?
              AND status = 'pending'
        """, (
            now_text,
            refund_id,
            payment_id
        ))

        if cursor.rowcount != 1:
            return {
                "success": False,
                "reason": "refund_update_conflict"
            }

        event_type = "refund_unknown"
        details = "Refund outcome is unknown and requires reconciliation."

    else:  # retryable

        cursor.execute("""
            UPDATE payment_refunds
            SET updated_at = ?
            WHERE id = ?
              AND payment_id = ?
              AND status = 'pending'
        """, (
            now_text,
            refund_id,
            payment_id
        ))

        if cursor.rowcount != 1:
            return {
                "success": False,
                "reason": "refund_update_conflict"
            }

        event_type = "refund_retryable"
        details = "Refund operation can be retried."


    cursor.execute("""
        INSERT INTO payment_logs (
            order_id,
            payment_id,
            event_type,
            details
        )
        VALUES (?, ?, ?, ?)
    """, (
        order_id,
        payment_id,
        event_type,
        details
    ))

    return {
        "success": True,
        "reason": "refund_finalized",
        "refund_id": refund_id,
        "payment_id": payment_id,
        "status": result_status
    }


def finalize_payment_operation(
    attempt_id,
    lease_token,
    result_status,
    gateway_reference=None,
    payment_url=None,
    payment_url_expires_at=None,
    verification_result=None,
    next_retry_at=None,
    http_status=None,
    error_code=None,
    error_message=None
):
    from datetime import datetime, timezone

    if type(attempt_id) is not int or attempt_id <= 0:
        return {"success": False, "reason": "invalid_attempt_id"}

    if (
        not isinstance(lease_token, str)
        or not lease_token.strip()
        or len(lease_token) > 255
    ):
        return {"success": False, "reason": "invalid_lease_token"}

    allowed_statuses = ("succeeded", "failed", "unknown", "retryable")

    if result_status not in allowed_statuses:
        return {"success": False, "reason": "invalid_result_status"}

    if http_status is not None:
        if type(http_status) is not int or not 100 <= http_status <= 599:
            return {"success": False, "reason": "invalid_http_status"}

    if error_code is not None:
        if (
            not isinstance(error_code, str)
            or not error_code.strip()
            or len(error_code) > 100
        ):
            return {"success": False, "reason": "invalid_error_code"}
        error_code = error_code.strip()

    if error_message is not None:
        if not isinstance(error_message, str) or len(error_message) > 1000:
            return {"success": False, "reason": "invalid_error_message"}

    if result_status == "succeeded" and (
        error_code is not None or error_message is not None
    ):
        return {"success": False, "reason": "unexpected_error_details"}



    if next_retry_at is not None:
        if not isinstance(next_retry_at, str):
            return {"success": False, "reason": "invalid_retry_time"}

        try:
            retry_time = datetime.fromisoformat(next_retry_at)

            if retry_time.tzinfo is None or retry_time.utcoffset() is None:
                return {
                    "success": False,
                    "reason": "timezone_required_for_retry_time"
                }

        except (ValueError, TypeError):
            return {"success": False, "reason": "invalid_retry_time"}

    connection = connect_db()

    try:
        cursor = connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")

        cursor.execute("""
            SELECT
                pa.id,
                pa.payment_id,
                pa.refund_id,
                pa.operation,
                pa.attempt_number,
                pa.status,
                pa.lease_token,
                pa.lease_expires_at,
                p.order_id,
                p.status,
                o.status,
                o.expires_at,
                o.product_id,
                o.quantity,
                o.stock_released
            FROM payment_attempts AS pa
            LEFT JOIN payments AS p
                ON p.id = pa.payment_id
            LEFT JOIN orders AS o
                ON o.id = p.order_id
            WHERE pa.id = ?
        """, (attempt_id,))

        row = cursor.fetchone()

        if row is None:
            connection.rollback()
            return {"success": False, "reason": "attempt_not_found"}

        (
            db_attempt_id,
            payment_id,
            refund_id,
            operation,
            attempt_number,
            current_attempt_status,
            current_lease_token,
            current_lease_expires_at,
            order_id,
            payment_status,
            order_status,
            expires_at,
            product_id,
            quantity,
            stock_released
        ) = row

        if operation == "create":

            if verification_result is not None:
                connection.rollback()
                return {
                    "success": False,
                    "reason": "unexpected_verification_result"
                }

            if result_status == "retryable" and next_retry_at is None:
                connection.rollback()
                return {
                    "success": False,
                    "reason": "retry_time_required"
                }

            if result_status not in ("unknown", "retryable") and next_retry_at is not None:
                connection.rollback()
                return {
                    "success": False,
                    "reason": "unexpected_retry_time"
                }

        elif operation == "verify":

            if result_status == "succeeded":
                if verification_result not in ("paid", "failed", "pending"):
                    connection.rollback()
                    return {
                        "success": False,
                        "reason": "invalid_verification_result"
                    }

                if verification_result != "pending" and next_retry_at is not None:
                    connection.rollback()
                    return {
                        "success": False,
                        "reason": "unexpected_retry_time"
                    }

            else:
                if verification_result is not None:
                    connection.rollback()
                    return {
                        "success": False,
                        "reason": "unexpected_verification_result"
                    }

                if result_status == "retryable" and next_retry_at is None:
                    connection.rollback()
                    return {
                        "success": False,
                        "reason": "retry_time_required"
                    }

                if result_status != "retryable" and next_retry_at is not None:
                    connection.rollback()
                    return {
                        "success": False,
                        "reason": "unexpected_retry_time"
                    }

        elif operation == "refund":

            if verification_result is not None:
                connection.rollback()
                return {
                    "success": False,
                    "reason": "unexpected_verification_result"
                }

            if result_status == "retryable" and next_retry_at is None:
                connection.rollback()
                return {
                    "success": False,
                    "reason": "retry_time_required"
                }

            if result_status != "retryable" and next_retry_at is not None:
                connection.rollback()
                return {
                    "success": False,
                    "reason": "unexpected_retry_time"
                }

        else:
            connection.rollback()
            return {
                "success": False,
                "reason": "invalid_operation"
            }

        if current_attempt_status != "started":
            connection.rollback()
            return {"success": False, "reason": "attempt_not_active"}

        if current_lease_token != lease_token:
            connection.rollback()
            return {"success": False, "reason": "lease_token_mismatch"}

        if not isinstance(current_lease_expires_at, str):
            connection.rollback()
            return {
                "success": False,
                "reason": "invalid_lease_expiry"
            }

        try:
            lease_expiry = datetime.fromisoformat(
                current_lease_expires_at
            )

            if (
                lease_expiry.tzinfo is None
                or lease_expiry.utcoffset() is None
            ):
                connection.rollback()
                return {
                    "success": False,
                    "reason": "invalid_lease_expiry"
                }

            if lease_expiry <= datetime.now(timezone.utc):
                connection.rollback()
                return {
                    "success": False,
                    "reason": "lease_expired"
                }

        except (ValueError, TypeError):
            connection.rollback()
            return {
                "success": False,
                "reason": "invalid_lease_expiry"
            }

        if payment_id is None or order_id is None:
            connection.rollback()
            return {"success": False, "reason": "payment_or_order_not_found"}

        attempt = (
            db_attempt_id,
            payment_id,
            order_id,
            attempt_number,
            payment_status,
            order_status,
            expires_at,
            product_id,
            quantity,
            stock_released
        )

        if operation == "create":
            if result_status == "succeeded":
                if verification_result is not None:
                    connection.rollback()
                    return {
                        "success": False,
                        "reason": "unexpected_verification_result"
                    }

                final_result = _finalize_create(
                    cursor,
                    (
                        db_attempt_id,
                        payment_id,
                        order_id,
                        attempt_number,
                        payment_status,
                        order_status
                    ),
                    result_status,
                    gateway_reference=gateway_reference,
                    payment_url=payment_url,
                    payment_url_expires_at=payment_url_expires_at
                )
            else:
                final_result = _finalize_create(
                    cursor,
                    (
                        db_attempt_id,
                        payment_id,
                        order_id,
                        attempt_number,
                        payment_status,
                        order_status
                    ),
                    result_status,
                    next_retry_at=next_retry_at
                )

        elif operation == "verify":
            if result_status == "succeeded":
                if verification_result not in ("paid", "failed", "pending"):
                    connection.rollback()
                    return {
                        "success": False,
                        "reason": "invalid_verification_result"
                    }

                final_result = _finalize_verify(
                    cursor,
                    attempt,
                    verification_result,
                    next_retry_at=next_retry_at
                )
            else:
                if verification_result is not None:
                    connection.rollback()
                    return {
                        "success": False,
                        "reason": "unexpected_verification_result"
                    }

                now_text = datetime.now(timezone.utc).isoformat()

                # نتیجه نامشخص یا خطای قابل تکرار عملیات Verify
                cursor.execute("""
                    UPDATE payments
                    SET
                        status = ?,
                        last_checked_at = ?,
                        next_check_at = ?
                    WHERE id = ?
                      AND status IN ('pending', 'unknown')
                """, (
                    "unknown",
                    now_text,
                    next_retry_at,
                    payment_id
                ))

                if cursor.rowcount != 1:
                    connection.rollback()
                    return {
                        "success": False,
                        "reason": "payment_update_conflict"
                    }

                cursor.execute("""
                    INSERT INTO payment_logs (
                        order_id,
                        payment_id,
                        event_type,
                        details
                    )
                    VALUES (?, ?, ?, ?)
                """, (
                    order_id,
                    payment_id,
                    "payment_verification_inconclusive",
                    "Verification operation did not produce a definitive result."
                ))

                final_result = {
                    "success": True,
                    "reason": "verification_operation_incomplete"
                }

        elif operation == "refund":

            if refund_id is None:
                connection.rollback()
                return {
                    "success": False,
                    "reason": "refund_id_required"
                }

            final_result = _finalize_refund(
                cursor,
                payment_id,
                refund_id,
                order_id,
                payment_status,
                result_status,
                gateway_reference=gateway_reference,
                next_retry_at=next_retry_at
            )

        else:
            connection.rollback()
            return {"success": False, "reason": "invalid_operation"}

        if not final_result.get("success"):
            connection.rollback()
            return final_result

        completed_at = datetime.now(timezone.utc).isoformat()

        cursor.execute("""
            UPDATE payment_attempts
            SET
                status = ?,
                gateway_reference = COALESCE(?, gateway_reference),
                http_status = ?,
                error_code = ?,
                error_message = ?,
                completed_at = ?,
                next_retry_at = ?,
                lease_token = NULL,
                lease_expires_at = NULL
            WHERE id = ?
              AND status = 'started'
              AND lease_token = ?
        """, (
            result_status,
            gateway_reference,
            http_status,
            error_code,
            error_message,
            completed_at,
            next_retry_at,
            attempt_id,
            lease_token
        ))

        if cursor.rowcount != 1:
            connection.rollback()
            return {
                "success": False,
                "reason": "attempt_completion_conflict"
            }

        connection.commit()

        return {
            "success": True,
            "reason": "payment_operation_finalized",
            "attempt_id": attempt_id,
            "operation": operation,
            "attempt_status": result_status,
            "operation_result": final_result
        }

    except sqlite3.Error:
        connection.rollback()
        raise

    finally:
        connection.close()



def complete_payment_attempt(
    attempt_id,
    lease_token,
    result_status,
    gateway_reference=None,
    http_status=None,
    error_code=None,
    error_message=None,
    next_retry_at=None,
    payment_url=None,
    payment_url_expires_at=None,
    verification_result=None
):
    return finalize_payment_operation(
        attempt_id=attempt_id,
        lease_token=lease_token,
        result_status=result_status,
        gateway_reference=gateway_reference,
        payment_url=payment_url,
        payment_url_expires_at=payment_url_expires_at,
        verification_result=verification_result,
        next_retry_at=next_retry_at,
        http_status=http_status,
        error_code=error_code,
        error_message=error_message
    )


def add_product(
    name,
    model,
    price,
    stock,
    image_file_id=None,
    description=None
):
    connection = connect_db()
    cursor = connection.cursor()

    try:
        cursor.execute(
            """
            INSERT INTO products (
                name,
                model,
                price,
                stock,
                image_file_id,
                description
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                name,
                model,
                price,
                stock,
                image_file_id,
                description
            )
        )

        connection.commit()

    finally:
        connection.close()

def get_products():
    connection = connect_db()
    cursor = connection.cursor()

    cursor.execute("SELECT * FROM products")

    products = cursor.fetchall()

    connection.close()

    return products


def get_available_products():
    connection = connect_db()
    cursor = connection.cursor()

    cursor.execute("""
        SELECT * FROM products
        WHERE stock > 0
    """)

    products = cursor.fetchall()

    connection.close()

    return products


def update_stock(product_id, new_stock):

    if type(product_id) is not int or product_id <= 0:
        return "invalid_product_id"

    if type(new_stock) is not int or new_stock < 0:
        return "invalid_stock"

    connection = connect_db()

    try:
        cursor = connection.cursor()

        cursor.execute("BEGIN IMMEDIATE")

        cursor.execute("""
            UPDATE products
            SET stock = ?
            WHERE id = ?
        """, (new_stock, product_id))

        updated = cursor.rowcount

        connection.commit()

        return updated

    except sqlite3.Error:
        connection.rollback()
        raise

    finally:
        connection.close()


def get_product_by_id(product_id):
    connection = connect_db()
    cursor = connection.cursor()

    cursor.execute("""
        SELECT * FROM products
        WHERE id = ?
    """, (product_id,))

    product = cursor.fetchone()

    connection.close()

    return product

def delete_product(product_id):
    if type(product_id) is not int or product_id <= 0:
        return "invalid_product_id"

    connection = connect_db()

    try:
        cursor = connection.cursor()

        cursor.execute("BEGIN IMMEDIATE")

        cursor.execute("""
            SELECT id
            FROM orders
            WHERE product_id = ?
            LIMIT 1
        """, (product_id,))

        order = cursor.fetchone()

        if order:
            connection.rollback()
            return "has_orders"

        cursor.execute("""
            DELETE FROM products
            WHERE id = ?
        """, (product_id,))

        deleted = cursor.rowcount

        connection.commit()

        return deleted

    except sqlite3.Error:
        connection.rollback()
        raise

    finally:
        connection.close()

def update_product_price(product_id, new_price):
    if type(product_id) is not int or product_id <= 0:
        return "invalid_product_id"

    if type(new_price) is not int or new_price < 0:
        return "invalid_price"

    connection = connect_db()

    try:
        cursor = connection.cursor()

        cursor.execute("BEGIN IMMEDIATE")

        cursor.execute("""
            UPDATE products
            SET price = ?
            WHERE id = ?
        """, (new_price, product_id))

        updated = cursor.rowcount

        connection.commit()

        return updated

    except sqlite3.Error:
        connection.rollback()
        raise

    finally:
        connection.close()


def update_product_info(product_id, new_name, new_model, new_description):
    if type(product_id) is not int or product_id <= 0:
        return "invalid_product_id"

    if not isinstance(new_name, str) or not new_name.strip():
        return "invalid_name"

    if not isinstance(new_model, str) or not new_model.strip():
        return "invalid_model"


    connection = connect_db()

    try:
        cursor = connection.cursor()

        cursor.execute("BEGIN IMMEDIATE")

        cursor.execute("""
            UPDATE products
            SET name = ?, model = ?, description = ?
            WHERE id = ?
        """, (
            new_name.strip(),
            new_model.strip(),
            new_description.strip() if new_description is not None else None,
            product_id
        ))

        updated = cursor.rowcount

        connection.commit()

        return updated

    except sqlite3.Error:
        connection.rollback()
        raise

    finally:
        connection.close()


def create_order(user_id, product_id, quantity, confirmation_id):

    from datetime import datetime, timedelta, timezone

    if type(user_id) is not int or user_id <= 0:
        return "invalid_user_id"

    if type(product_id) is not int or product_id <= 0:
        return "invalid_product_id"

    if type(quantity) is not int or quantity <= 0:
        return "invalid_quantity"

    if (
        not isinstance(confirmation_id, str)
        or len(confirmation_id) != 32
        or any(char not in "0123456789abcdef" for char in confirmation_id)
    ):
        return "invalid_confirmation_id"

    connection = connect_db()

    try:
        cursor = connection.cursor()

        cursor.execute("BEGIN IMMEDIATE")

        # جلوگیری از ثبت سفارش تکراری
        try:
            cursor.execute("""
                INSERT INTO processed_confirmations (confirmation_id)
                VALUES (?)
            """, (confirmation_id,))

        except sqlite3.IntegrityError:
            connection.rollback()
            return "duplicate"

        # دریافت اطلاعات محصول
        cursor.execute("""
            SELECT name, price, stock
            FROM products
            WHERE id = ?
        """, (product_id,))

        product = cursor.fetchone()

        if product is None:
            connection.rollback()
            return "unavailable"

        product_name, price, stock = product

        if stock < quantity:
            connection.rollback()
            return "unavailable"

        if price <= 0:
            connection.rollback()
            return "invalid_price"

        # محاسبه مبلغ‌ها
        total_price = price * quantity
        unit_price_rial = price * 10
        total_amount = total_price * 10

        # تعیین مهلت ۱۵ دقیقه‌ای پرداخت
        now = datetime.now(timezone.utc)
        expires_at = (
            now + timedelta(minutes=15)
        ).isoformat()

        # ثبت سفارش در انتظار پرداخت
        cursor.execute("""
            INSERT INTO orders (
                user_id,
                product_id,
                product_name,
                price,
                quantity,
                total_price,
                status,
                unit_price_rial,
                total_amount,
                currency,
                expires_at,
                stock_released
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            user_id,
            product_id,
            product_name,
            price,
            quantity,
            total_price,
            "pending_payment",
            unit_price_rial,
            total_amount,
            "IRR",
            expires_at,
            0
        ))

        order_id = cursor.lastrowid

        # رزرو موجودی محصول
        cursor.execute("""
            UPDATE products
            SET stock = stock - ?
            WHERE id = ? AND stock >= ?
        """, (quantity, product_id, quantity))

        if cursor.rowcount != 1:
            connection.rollback()
            return "unavailable"

        # ایجاد تلاش پرداخت آزمایشی
        cursor.execute("""
            INSERT INTO payments (
                order_id,
                amount,
                currency,
                gateway,
                status
            )
            VALUES (?, ?, ?, ?, ?)
        """, (
            order_id,
            total_amount,
            "IRR",
            "test",
            "pending"
        ))

        payment_id = cursor.lastrowid

        connection.commit()

        return ("payment_pending", order_id, payment_id)

    except sqlite3.Error:
        connection.rollback()
        raise

    finally:
        connection.close()



def cancel_order(order_id, user_id=None):

    if type(order_id) is not int or order_id <= 0:
        return "invalid_order_id"

    if user_id is not None:
        if type(user_id) is not int or user_id <= 0:
            return "invalid_user_id"

    connection = connect_db()

    try:
        cursor = connection.cursor()

        cursor.execute("BEGIN IMMEDIATE")

        cursor.execute("""
            SELECT
                product_id,
                quantity,
                status,
                user_id,
                stock_released
            FROM orders
            WHERE id = ?
        """, (order_id,))

        order = cursor.fetchone()

        if order is None:
            connection.rollback()
            return "not_found"

        (
            product_id,
            quantity,
            status,
            order_user_id,
            stock_released
        ) = order

        # بررسی مالکیت سفارش
        if user_id is not None and order_user_id != user_id:
            connection.rollback()
            return "unauthorized"

        if not isinstance(quantity, int) or quantity <= 0:
            connection.rollback()
            return "invalid_quantity"

        if status == "cancelled":
            connection.rollback()
            return "already_cancelled"

        # سفارش نیازمند بررسی را نمی‌توان عادی لغو کرد
        if status == "payment_review":
            connection.rollback()
            return "payment_review"

        # بررسی وضعیت پرداخت سفارش
        cursor.execute("""
            SELECT status
            FROM payments
            WHERE order_id = ?
            ORDER BY id DESC
            LIMIT 1
        """, (order_id,))

        payment = cursor.fetchone()

        # سفارش‌های قدیمی ممکن است رکورد پرداخت نداشته باشند
        if payment is None:

            if status == "pending_payment":
                connection.rollback()
                return "payment_not_found"

            if status != "active":
                connection.rollback()
                return "invalid_status"

        else:

            payment_status = payment[0]

            if status == "pending_payment":

                if payment_status in (
                    "paid",
                    "refund_pending",
                    "refunded"
                ):
                    connection.rollback()
                    return "payment_already_paid"

                if payment_status == "pending":
                    connection.rollback()
                    return "payment_uncertain"

                if payment_status not in ("failed", "cancelled"):
                    connection.rollback()
                    return "invalid_payment_status"

            elif status == "active":

                if payment_status in ("paid", "refund_pending"):
                    connection.rollback()
                    return "payment_already_paid"

                if payment_status == "refunded":
                    connection.rollback()
                    return "payment_refunded"

                if payment_status == "pending":
                    connection.rollback()
                    return "payment_uncertain"

                if payment_status in ("failed", "cancelled"):
                    connection.rollback()
                    return "invalid_payment_order_state"

                connection.rollback()
                return "invalid_payment_status"

            else:
                connection.rollback()
                return "invalid_status"

        # آزادسازی موجودی فقط در صورت آزاد نشدن قبلی
        product_missing = False

        if stock_released == 0:

            cursor.execute("""
                UPDATE products
                SET stock = stock + ?
                WHERE id = ?
            """, (quantity, product_id))

            product_missing = cursor.rowcount == 0

        # ثبت نهایی لغو سفارش
        cursor.execute("""
            UPDATE orders
            SET
                status = 'cancelled',
                stock_released = 1
            WHERE id = ?
            AND status = ?
            AND stock_released = ?
        """, (
            order_id,
            status,
            stock_released
        ))

        if cursor.rowcount != 1:
            connection.rollback()
            return "error"

        connection.commit()

        if product_missing:
            return "success_product_missing"

        return "success"

    except sqlite3.Error:
        connection.rollback()
        raise

    finally:
        connection.close()


def get_user_orders(user_id, status=None):
    connection = connect_db()

    try:
        cursor = connection.cursor()

        if status is None:
            cursor.execute("""
                SELECT id, product_name, price, quantity,
                       total_price, created_at, status
                FROM orders
                WHERE user_id = ?
                ORDER BY id DESC
            """, (user_id,))

        elif status == "active":
            cursor.execute("""
                SELECT id, product_name, price, quantity,
                       total_price, created_at, status
                FROM orders
                WHERE user_id = ?
                AND status IN ('active', 'pending_payment')
                ORDER BY id DESC
            """, (user_id,))

        else:
            cursor.execute("""
                SELECT id, product_name, price, quantity,
                       total_price, created_at, status
                FROM orders
                WHERE user_id = ? AND status = ?
                ORDER BY id DESC
            """, (user_id, status))

        return cursor.fetchall()

    finally:
        connection.close()


def get_all_orders():
    connection = connect_db()

    try:
        cursor = connection.cursor()

        cursor.execute("""
            SELECT id, user_id, product_name, price, quantity,
                   total_price, created_at, status
            FROM orders
            ORDER BY id DESC
        """)

        return cursor.fetchall()

    finally:
        connection.close()


def test_orders_table():
    connection = connect_db()
    cursor = connection.cursor()

    cursor.execute("PRAGMA table_info(orders)")
    columns = cursor.fetchall()

    for column in columns:
        print(column[1])

    connection.close()


    connection = connect_db()
    cursor = connection.cursor()

    cursor.execute("SELECT * FROM orders")
    print(cursor.fetchall())

    cursor.execute("SELECT * FROM products")
    print(cursor.fetchall())

    connection.close()