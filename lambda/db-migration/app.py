import os
import json
import logging
from pathlib import Path

import boto3
import pymysql

logger = logging.getLogger()
logger.setLevel(logging.INFO)

ssm = boto3.client("ssm")
secretsmanager = boto3.client("secretsmanager")

ENVIRONMENT = os.environ.get("ENVIRONMENT", os.environ.get("ENV", "dev"))
SSM_PREFIX = os.environ.get("SSM_PREFIX", f"/medislot/{ENVIRONMENT}").rstrip("/")
PARAMETER_PREFIX = f"{SSM_PREFIX}/db"


def get_parameter(name):
    """Retrieve a database configuration parameter from SSM."""
    response = ssm.get_parameter(
        Name=f"{PARAMETER_PREFIX}/{name}",
        WithDecryption=True
    )
    return response["Parameter"]["Value"]


def get_db_connection():
    logger.info("Reading database endpoint")
    endpoint = get_parameter("endpoint")

    logger.info("Reading database port")
    port = int(get_parameter("port"))

    logger.info("Reading database username")
    username = get_parameter("username")

    logger.info("Reading secret ARN")
    secret_arn = get_parameter("secret-arn")

    logger.info("Retrieving database secret")
    secret_response = secretsmanager.get_secret_value(
        SecretId=secret_arn
    )
    secret = json.loads(secret_response["SecretString"])

    logger.info("Connecting to RDS")
    return pymysql.connect(
        host=endpoint,
        port=port,
        user=username,
        password=secret["password"],
        database=get_parameter("name"),
        cursorclass=pymysql.cursors.DictCursor,
        connect_timeout=10,
        read_timeout=30,
        write_timeout=30,
        autocommit=False
    )


def load_schema():
    """Read schema.sql included in the Lambda deployment package."""
    schema_path = Path(__file__).parent / "schema.sql"

    if not schema_path.exists():
        raise FileNotFoundError(
            f"schema.sql not found at {schema_path}"
        )

    return schema_path.read_text(encoding="utf-8")


def upgrade_dynamic_schedule_schema(connection):
    """Apply additive schedule columns and revise slot uniqueness without backfilling data."""
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT column_name AS column_name
            FROM information_schema.columns
            WHERE table_schema = DATABASE()
              AND table_name = 'appointment_slot'
            """
        )
        columns = {row["column_name"] for row in cursor.fetchall()}

        if "schedule_shift_id" not in columns:
            cursor.execute(
                """
                ALTER TABLE appointment_slot
                ADD COLUMN schedule_shift_id BIGINT NOT NULL DEFAULT 0
                    AFTER doctor_id
                """
            )

        if "schedule_version" not in columns:
            cursor.execute(
                """
                ALTER TABLE appointment_slot
                ADD COLUMN schedule_version BIGINT UNSIGNED NOT NULL
                    DEFAULT 0 AFTER schedule_shift_id
                """
            )

        cursor.execute(
            """
            SELECT
                index_name AS index_name,
                GROUP_CONCAT(column_name ORDER BY seq_in_index) AS columns_in_index
            FROM information_schema.statistics
            WHERE table_schema = DATABASE()
              AND table_name = 'appointment_slot'
              AND non_unique = 0
            GROUP BY index_name
            """
        )
        for index in cursor.fetchall():
            indexed_columns = (index["columns_in_index"] or "").split(",")
            if indexed_columns == [
                "doctor_id",
                "slot_date",
                "start_time",
                "end_time",
            ]:
                index_name = index["index_name"].replace("`", "``")
                cursor.execute(
                    f"ALTER TABLE appointment_slot DROP INDEX `{index_name}`"
                )

        cursor.execute(
            """
            SELECT COUNT(*) AS n
            FROM information_schema.statistics
            WHERE table_schema = DATABASE()
              AND table_name = 'appointment_slot'
              AND index_name = 'uq_slot_schedule_revision'
            """
        )
        if cursor.fetchone()["n"] == 0:
            cursor.execute(
                """
                CREATE UNIQUE INDEX uq_slot_schedule_revision
                ON appointment_slot (
                    doctor_id,
                    slot_date,
                    start_time,
                    end_time,
                    schedule_shift_id,
                    schedule_version
                )
                """
            )

def lambda_handler(event, context):
    connection = None

    try:
        schema = load_schema()
        connection = get_db_connection()

        with connection.cursor() as cursor:
            statements = [
                statement.strip()
                for statement in schema.split(";")
                if statement.strip()
            ]

            for i, statement in enumerate(statements, start=1):
                try:
                    logger.error("Error executing statement # %s:\n%s", i, statement)
                    cursor.execute(statement)
                except Exception as e:
                    logger.error("Failed statement #%s: %r", i, statement)
                    logger.exception(e)
                    raise

        upgrade_dynamic_schedule_schema(connection)

        # Waitlist offer seat reservations: additive and safe for existing databases.
        with connection.cursor() as cursor:
            cursor.execute("""SELECT COUNT(*) AS n FROM information_schema.columns
                WHERE table_schema=DATABASE() AND table_name='appointment_slot'
                AND column_name='held_count'""")
            if cursor.fetchone()["n"] == 0:
                cursor.execute("ALTER TABLE appointment_slot ADD COLUMN held_count INT NOT NULL DEFAULT 0 AFTER booked_count")

        with connection.cursor() as cursor:
            cursor.execute("""CREATE TABLE IF NOT EXISTS appointment_slot_holds (
                offer_id VARCHAR(64) PRIMARY KEY,
                slot_id BIGINT NOT NULL,
                patient_id VARCHAR(36) NOT NULL,
                status VARCHAR(20) NOT NULL DEFAULT 'ACTIVE',
                expires_at DATETIME NOT NULL,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                INDEX idx_slot_hold_status (slot_id, status),
                INDEX idx_hold_expiry (status, expires_at),
                CONSTRAINT fk_slot_hold_slot FOREIGN KEY (slot_id) REFERENCES appointment_slot(slot_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")

        with connection.cursor() as cursor:
            cursor.execute("""SELECT COUNT(*) AS n FROM information_schema.columns
                WHERE table_schema=DATABASE() AND table_name='appointments'
                AND column_name='hidden_from_patient'""")
            if cursor.fetchone()["n"] == 0:
                cursor.execute("""ALTER TABLE appointments
                    ADD COLUMN hidden_from_patient BOOLEAN NOT NULL DEFAULT FALSE
                    AFTER status""")

        # Additive, idempotent upgrades for databases created before Milestone 4.
        with connection.cursor() as cursor:
            cursor.execute("""SELECT COUNT(*) AS n FROM information_schema.columns
                WHERE table_schema=DATABASE() AND table_name='patients'
                AND column_name='emergency_contact'""")
            if cursor.fetchone()["n"] == 0:
                cursor.execute("ALTER TABLE patients ADD COLUMN emergency_contact VARCHAR(30) NULL AFTER city")

            index_specs = {
                "doctor": [("idx_doctor_name", "(name)")],
                "doctor_address": [("idx_doctor_address_city", "(city, doctor_id)")],
                "hospitals": [("idx_hospitals_name", "(name)")],
                "specialisations": [("idx_specialisations_name", "(name)")],
                "doctor_hospital": [("idx_doctor_hospital_lookup", "(hospital_id, doctor_id)")],
                "doctor_specialisation": [("idx_doctor_specialisation_lookup", "(specialisation_id, doctor_id)")],
            }
            for table, indexes in index_specs.items():
                for index_name, columns in indexes:
                    cursor.execute("""SELECT COUNT(*) AS n FROM information_schema.statistics
                        WHERE table_schema=DATABASE() AND table_name=%s AND index_name=%s""",
                        (table, index_name))
                    if cursor.fetchone()["n"] == 0:
                        cursor.execute(f"CREATE INDEX {index_name} ON {table} {columns}")

        connection.commit()

        logger.info("Database schema migration completed successfully.")

        return {
            "statusCode": 200,
            "body": "Database tables created successfully."
        }

    except Exception:
        if connection:
            connection.rollback()

        logger.exception("Database migration failed.")
        raise

    finally:
        if connection:
            connection.close()
