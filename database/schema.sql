
CREATE TABLE IF NOT EXISTS specialisations (
    specialisation_id  INT AUTO_INCREMENT PRIMARY KEY,
    name               VARCHAR(255) NOT NULL,
    INDEX idx_specialisations_name (name)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS language (
    language_id  INT AUTO_INCREMENT PRIMARY KEY,
    name         VARCHAR(100) NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS hospitals (
    hospital_id  INT AUTO_INCREMENT PRIMARY KEY,
    name         VARCHAR(255) NOT NULL,
    INDEX idx_hospitals_name (name)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS department (
    department_id  INT AUTO_INCREMENT PRIMARY KEY,
    name           VARCHAR(255) NOT NULL,
    INDEX idx_department_name (name)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS consultation_type (
    id            INT AUTO_INCREMENT PRIMARY KEY,
    name          VARCHAR(255) NOT NULL,
    duration_min  DECIMAL(6,2) NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS slot_template (
    template_id  INT AUTO_INCREMENT PRIMARY KEY,
    name         VARCHAR(255) NOT NULL,
    is_active    BOOLEAN NOT NULL DEFAULT TRUE,
    working_start_time TIME NOT NULL DEFAULT '09:00:00',
    working_end_time TIME NOT NULL DEFAULT '16:00:00',
    CONSTRAINT chk_template_times
       CHECK (working_end_time > working_start_time),
    CONSTRAINT uq_slot_template_name UNIQUE (name)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
INSERT INTO slot_template (
    name,
    is_active,
    working_start_time,
    working_end_time
)
VALUES
    ('Early Shift',   TRUE, '08:00:00', '16:00:00'),
    ('Morning Shift', TRUE, '09:00:00', '17:00:00'),
    ('Late Shift',    TRUE, '12:00:00', '20:00:00'),
    ('Half-Day Shift', TRUE, '09:00:00', '13:00:00')
ON DUPLICATE KEY UPDATE
    template_id = LAST_INSERT_ID(template_id);


CREATE TABLE IF NOT EXISTS doctor (
    doctor_id         VARCHAR(36) PRIMARY KEY,
    email             VARCHAR(255) NOT NULL UNIQUE,
    password_hash     VARCHAR(255) NOT NULL,
    name              VARCHAR(255) NOT NULL,
    phone             VARCHAR(30),
    years_experience  INT,
    photo_key         VARCHAR(512),
    created_at        TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    INDEX idx_doctor_name (name)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS doctor_shift (
    doctor_shift_id BIGINT AUTO_INCREMENT PRIMARY KEY,
    doctor_id       VARCHAR(36) NOT NULL,
    template_id     INT NOT NULL,
    day_of_week     TINYINT NOT NULL, -- Monday=1 through Friday=5
    start_time      TIME NOT NULL,
    end_time        TIME NOT NULL,
    created_at      TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT uq_doctor_shift_weekday
        UNIQUE (doctor_id, day_of_week),

    CONSTRAINT fk_doctor_shift_doctor
        FOREIGN KEY (doctor_id) REFERENCES doctor(doctor_id)
        ON DELETE CASCADE,

    CONSTRAINT fk_doctor_shift_template
        FOREIGN KEY (template_id) REFERENCES slot_template(template_id)
        ON DELETE RESTRICT,

    CONSTRAINT chk_doctor_shift_weekday
        CHECK (day_of_week BETWEEN 1 AND 5),

    CONSTRAINT chk_doctor_shift_time
        CHECK (end_time > start_time)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS doctor_break (
    break_id       BIGINT AUTO_INCREMENT PRIMARY KEY,
    doctor_shift_id BIGINT NOT NULL,
    starts_at      DATETIME NOT NULL,
    ends_at        DATETIME NOT NULL,
    created_at     TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT fk_doctor_break_shift
        FOREIGN KEY (doctor_shift_id)
        REFERENCES doctor_shift(doctor_shift_id)
        ON DELETE CASCADE,

    CONSTRAINT chk_doctor_break_time
        CHECK (ends_at > starts_at),

    INDEX idx_doctor_break_shift_time (doctor_shift_id, starts_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS doctor_licence (
    doctor_id            VARCHAR(36) NOT NULL,
    licence_no           VARCHAR(100) NOT NULL UNIQUE,
    authority            VARCHAR(255),
    dates                VARCHAR(100),
    verification_status  VARCHAR(50) NOT NULL DEFAULT 'PENDING',
    FOREIGN KEY (doctor_id) REFERENCES doctor(doctor_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS doctor_address (
    id              INT AUTO_INCREMENT PRIMARY KEY,
    doctor_id       VARCHAR(36) NOT NULL,
    address_line_1  VARCHAR(255) NOT NULL,
    address_line_2  VARCHAR(255),
    city            VARCHAR(100) NOT NULL,
    postal_code     VARCHAR(20),
    INDEX idx_doctor_address_city (city, doctor_id),
    FOREIGN KEY (doctor_id) REFERENCES doctor(doctor_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS doctor_specialisation (
    doctor_id          VARCHAR(36) NOT NULL,
    specialisation_id  INT NOT NULL,
    PRIMARY KEY (doctor_id, specialisation_id),
    INDEX idx_doctor_specialisation_lookup (specialisation_id, doctor_id),
    FOREIGN KEY (doctor_id) REFERENCES doctor(doctor_id) ON DELETE CASCADE,
    FOREIGN KEY (specialisation_id) REFERENCES specialisations(specialisation_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS doctor_qualification (
    id           INT AUTO_INCREMENT PRIMARY KEY,
    doctor_id    VARCHAR(36) NOT NULL,
    degree       VARCHAR(255) NOT NULL,
    institution  VARCHAR(255),
    year         INT,
    FOREIGN KEY (doctor_id) REFERENCES doctor(doctor_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS blackout (
    id INT AUTO_INCREMENT PRIMARY KEY,
    doctor_id VARCHAR(36) NOT NULL,
    blackout_date DATE NOT NULL,

    CONSTRAINT fk_blackout_doctor
        FOREIGN KEY (doctor_id)
        REFERENCES doctor(doctor_id)
        ON DELETE CASCADE,

    CONSTRAINT unique_doctor_blackout
        UNIQUE (doctor_id, blackout_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS doctor_language (
    doctor_id    VARCHAR(36) NOT NULL,
    language_id  INT NOT NULL,
    PRIMARY KEY (doctor_id, language_id),
    FOREIGN KEY (doctor_id) REFERENCES doctor(doctor_id) ON DELETE CASCADE,
    FOREIGN KEY (language_id) REFERENCES language(language_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS doctor_hospital (
    doctor_id      VARCHAR(36) NOT NULL,
    hospital_id    INT NOT NULL,
    department_id  INT NOT NULL,
    PRIMARY KEY (doctor_id, hospital_id, department_id),
    INDEX idx_doctor_hospital_lookup (hospital_id, doctor_id),
    FOREIGN KEY (doctor_id) REFERENCES doctor(doctor_id) ON DELETE CASCADE,
    FOREIGN KEY (hospital_id) REFERENCES hospitals(hospital_id),
    FOREIGN KEY (department_id) REFERENCES department(department_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS doctor_consultation_type (
    doctor_id             VARCHAR(36) NOT NULL,
    consultation_type_id  INT NOT NULL,
    fee                   DECIMAL(10,2) NOT NULL,
    capacity              INT NOT NULL DEFAULT 1,
    active                BOOLEAN NOT NULL DEFAULT TRUE,
    PRIMARY KEY (doctor_id, consultation_type_id),
    FOREIGN KEY (doctor_id) REFERENCES doctor(doctor_id) ON DELETE CASCADE,
    FOREIGN KEY (consultation_type_id) REFERENCES consultation_type(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS doctor_schedule_shift (
    schedule_shift_id BIGINT AUTO_INCREMENT PRIMARY KEY,
    doctor_id         VARCHAR(36) NOT NULL,
    day_of_week       TINYINT NOT NULL,
    start_time        TIME NOT NULL,
    end_time          TIME NOT NULL,
    is_active         BOOLEAN NOT NULL DEFAULT TRUE,
    is_deleted        BOOLEAN NOT NULL DEFAULT FALSE,
    schedule_version  BIGINT UNSIGNED NOT NULL DEFAULT 1,
    created_at        TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at        TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
                      ON UPDATE CURRENT_TIMESTAMP,

    CONSTRAINT fk_schedule_shift_doctor
        FOREIGN KEY (doctor_id) REFERENCES doctor(doctor_id)
        ON DELETE CASCADE,

    CONSTRAINT chk_schedule_shift_day
        CHECK (day_of_week BETWEEN 1 AND 7),

    CONSTRAINT chk_schedule_shift_time
        CHECK (end_time > start_time),

    INDEX idx_schedule_shift_doctor_day
        (doctor_id, day_of_week, is_deleted, is_active)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS doctor_schedule_shift_consultation_type (
    schedule_shift_id   BIGINT NOT NULL,
    consultation_type_id INT NOT NULL,
    sort_order          INT NOT NULL DEFAULT 0,

    PRIMARY KEY (schedule_shift_id, consultation_type_id),

    CONSTRAINT fk_schedule_shift_type_shift
        FOREIGN KEY (schedule_shift_id)
        REFERENCES doctor_schedule_shift(schedule_shift_id)
        ON DELETE CASCADE,

    CONSTRAINT fk_schedule_shift_type_consultation
        FOREIGN KEY (consultation_type_id)
        REFERENCES consultation_type(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;


CREATE TABLE IF NOT EXISTS template_consultation_rule (
    rule_id BIGINT AUTO_INCREMENT PRIMARY KEY,
    template_id INT NOT NULL,
    day_of_week TINYINT NOT NULL,
    consultation_type_id INT NOT NULL,
    allocation_weight INT NOT NULL DEFAULT 1,
    time_period ENUM('MORNING', 'AFTERNOON', 'ANY')
        NOT NULL DEFAULT 'ANY',
    is_active BOOLEAN NOT NULL DEFAULT TRUE,

    CONSTRAINT fk_rule_template
        FOREIGN KEY (template_id)
        REFERENCES slot_template(template_id)
        ON DELETE CASCADE,

    CONSTRAINT fk_rule_consultation_type
        FOREIGN KEY (consultation_type_id)
        REFERENCES consultation_type(id),

    CONSTRAINT chk_rule_weekday
        CHECK (day_of_week BETWEEN 1 AND 7),

    CONSTRAINT chk_rule_weight
        CHECK (allocation_weight > 0),

    UNIQUE (
        template_id,
        day_of_week,
        consultation_type_id,
        time_period
    )
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;


CREATE TABLE IF NOT EXISTS patients (
    patient_id     VARCHAR(36) PRIMARY KEY,
    name           VARCHAR(255) NOT NULL,
    phone          VARCHAR(30),
    email          VARCHAR(255) NOT NULL UNIQUE,
    password_hash  VARCHAR(255) NOT NULL,
    city           VARCHAR(100),
    emergency_contact VARCHAR(30),
    date_of_birth  DATE,
    gender         VARCHAR(20),
    created_at     TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at     TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS appointment_slot (
    slot_id BIGINT AUTO_INCREMENT PRIMARY KEY,
    doctor_id VARCHAR(36) NOT NULL,
    schedule_shift_id BIGINT NOT NULL DEFAULT 0,
    schedule_version BIGINT UNSIGNED NOT NULL DEFAULT 0,
    consultation_type_id INT NOT NULL,
    slot_date DATE NOT NULL,
    start_time TIME NOT NULL,
    end_time TIME NOT NULL,
    status VARCHAR(30) NOT NULL DEFAULT 'AVAILABLE',
    hold_expires_at DATETIME NULL,
    capacity INT NOT NULL DEFAULT 1,
    booked_count INT NOT NULL DEFAULT 0,
    held_count INT NOT NULL DEFAULT 0,
    version BIGINT UNSIGNED NOT NULL DEFAULT 0,

    CONSTRAINT fk_slot_doctor
        FOREIGN KEY (doctor_id)
        REFERENCES doctor(doctor_id),

    CONSTRAINT fk_slot_consultation_type
        FOREIGN KEY (consultation_type_id)
        REFERENCES consultation_type(id),

    CONSTRAINT chk_slot_time
        CHECK (end_time > start_time),

    CONSTRAINT chk_slot_capacity
        CHECK (
            capacity > 0
            AND booked_count >= 0
            AND booked_count <= capacity
            AND held_count >= 0
            AND booked_count + held_count <= capacity
        ),

    CONSTRAINT uq_slot_schedule_revision
        UNIQUE (
            doctor_id,
            slot_date,
            start_time,
            end_time,
            schedule_shift_id,
            schedule_version
        ),

    INDEX idx_slot_availability
        (doctor_id, slot_date, status),
    INDEX idx_slot_schedule_shift
        (schedule_shift_id, schedule_version, slot_date, status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS appointment_slot_holds (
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
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS appointments (
    appointment_id    BIGINT AUTO_INCREMENT PRIMARY KEY,
    slot_id           BIGINT NOT NULL,
    patient_id        VARCHAR(36) NOT NULL,
    booking_reference CHAR(36) NULL,
    status            VARCHAR(30) NOT NULL DEFAULT 'BOOKED',
    hidden_from_patient BOOLEAN NOT NULL DEFAULT FALSE,
    created_at        TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at        TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    reschedule_count  INT NOT NULL DEFAULT 0,
    CONSTRAINT uq_appointments_booking_reference
        UNIQUE (booking_reference),

    FOREIGN KEY (slot_id) REFERENCES appointment_slot(slot_id),
    FOREIGN KEY (patient_id) REFERENCES patients(patient_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS refund_ledger (
    refund_id       BIGINT AUTO_INCREMENT PRIMARY KEY,
    appointment_id  BIGINT NOT NULL UNIQUE,
    patient_id      VARCHAR(36) NOT NULL,
    refund_percent  INT NOT NULL,
    refund_amount   DECIMAL(10,2) NOT NULL,
    reason          VARCHAR(500),
    created_at      TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (appointment_id) REFERENCES appointments(appointment_id),
    FOREIGN KEY (patient_id) REFERENCES patients(patient_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
CREATE TABLE IF NOT EXISTS event_outbox (
    event_id     CHAR(36) PRIMARY KEY,
    source       VARCHAR(100) NOT NULL,
    detail_type  VARCHAR(100) NOT NULL,
    detail_json  JSON NOT NULL,
    created_at   TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    published_at TIMESTAMP NULL,
    INDEX idx_event_outbox_pending (published_at, created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;