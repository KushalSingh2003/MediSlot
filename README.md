<div align="center">

<img src="https://capsule-render.vercel.app/api?type=waving&color=0:0ea5e9,100:6366f1&height=200&section=header&text=MediSlot&fontSize=64&fontColor=ffffff&animation=fadeIn&fontAlignY=38&desc=Doctor%20appointment%20booking%20that%20stays%20correct%20under%20load&descSize=17&descAlignY=60" alt="MediSlot banner" />

<a href="https://github.com/<ORG>/<REPO>">
  <img src="https://readme-typing-svg.demolab.com?font=Fira+Code&weight=600&size=20&pause=1200&color=0EA5E9&center=true&vCenter=true&width=640&lines=No+overbooking.+Ever.;Idempotent+bookings+%7C+Safe+reschedules;Fair+waitlist+with+15-minute+holds;AWS-native+%C2%B7+Event-driven+%C2%B7+Python" alt="Typing animation" />
</a>

<br/>

![AWS](https://img.shields.io/badge/AWS-Serverless-FF9900?style=for-the-badge&logo=amazonaws&logoColor=white)
![Python](https://img.shields.io/badge/Python-3.12-3776AB?style=for-the-badge&logo=python&logoColor=white)
![CloudFormation](https://img.shields.io/badge/IaC-CloudFormation-E7157B?style=for-the-badge&logo=amazonaws&logoColor=white)
![Flask](https://img.shields.io/badge/Frontend-Flask-000000?style=for-the-badge&logo=flask&logoColor=white)

[![Deploy](https://github.com/<ORG>/<REPO>/actions/workflows/deploy.yml/badge.svg)](https://github.com/<ORG>/<REPO>/actions)

**[Overview](#-overview) · [Architecture](#-architecture) · [Tech Stack](#-tech-stack) · [Patient Domain](#-patient-domain) · [Waitlist](#-event-driven-waitlist) · [Observability](#-observability) · [Workflow](#-development-workflow)**

</div>

---

## ✨ Overview

MediSlot is the backend and operations platform for an online doctor appointment service, with separate portals for **doctors** and **patients**.

> 💡 The hard part is correctness, not CRUD: two patients tapping "Book" on the last slot at the same instant must never both succeed.

| Guarantee | How |
|---|---|
| 🚫 **No overbooking** | DynamoDB conditional writes with a version attribute |
| 🔁 **No duplicate bookings** | Client-supplied `Idempotency-Key` |
| 🔀 **Safe rescheduling** | Step Functions saga with compensation |
| ⏳ **Fair waitlist** | One live hold offer per freed seat |
| 🔔 **Exactly-once notifications** | Dispatch log with conditional writes |
| 🔐 **Custom auth** | Hand-built JWT and refresh tokens, no managed identity service |

---

## 🏗 Architecture

```mermaid
flowchart LR
    W[🌐 Flask portals<br/>EC2] --> A[API Gateway]
    A --> Z[🔐 Lambda<br/>Authorizer]
    A --> L[⚡ Lambda<br/>functions]
    L --> R[(RDS MySQL)]
    L --> D[(DynamoDB)]
    L --> E[EventBridge]
    E --> Q[SQS + DLQ]
    Q --> N[SNS]
    S[⏰ Scheduler] --> L

    style W fill:#e0f2fe,stroke:#0ea5e9,color:#0c4a6e
    style A fill:#fef3c7,stroke:#f59e0b,color:#78350f
    style Z fill:#fee2e2,stroke:#ef4444,color:#7f1d1d
    style L fill:#fef3c7,stroke:#f59e0b,color:#78350f
    style R fill:#dbeafe,stroke:#3b82f6,color:#1e3a8a
    style D fill:#dbeafe,stroke:#3b82f6,color:#1e3a8a
    style E fill:#ede9fe,stroke:#8b5cf6,color:#4c1d95
    style Q fill:#ede9fe,stroke:#8b5cf6,color:#4c1d95
    style N fill:#ede9fe,stroke:#8b5cf6,color:#4c1d95
    style S fill:#dcfce7,stroke:#22c55e,color:#14532d
```

> 📐 The full architecture diagram and design notes live in [`docs/`](docs/).

---

## 🧰 Tech Stack

| Area | Tools |
|---|---|
| ⚡ **Compute** | Lambda, Step Functions, EC2 (Flask) |
| 🗄 **Data** | RDS MySQL, DynamoDB, S3 |
| 📨 **Messaging** | EventBridge, SQS, SNS, EventBridge Scheduler |
| 🔑 **Config & secrets** | SSM Parameter Store |
| 🏗 **Infrastructure** | CloudFormation (parameterised stacks, Change Sets) |
| 🚀 **CI/CD** | GitHub Actions with OIDC |
| 📊 **Observability** | CloudWatch, X-Ray |

---

## 🧑‍⚕️ Patient Domain

### Patient APIs

| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/patients/me` | Retrieve the authenticated patient's profile |
| `PUT` | `/patients/me` | Update name, phone, city, date of birth, gender, emergency contact |
| `DELETE` | `/patients/me` | Delete profile when no appointment records exist; `409` if history prevents it |
| `GET` | `/doctors?name=&hospital=&specialisation=&city=&page=&pageSize=` | Public doctor discovery, AND-combined filters, paginated |
| `GET` | `/doctors/{doctorId}` | Public profile: hospitals, specialisations, languages, consultation types, fees |
| `GET` | `/doctors/{doctorId}/slots?from=&to=&consultationTypeId=` | Public availability; max 31 calendar days, free seats only |

> 🔒 Patient identity comes only from the Lambda Authorizer context. There is no patient ID path or query parameter for profile access.

<details>
<summary><b>🔍 Search indexes</b></summary>
<br/>

Search uses prefix matching (`term%`) so MySQL can use B-tree indexes instead of leading-wildcard scans.

| Index | Purpose |
|---|---|
| `doctor.name`, `hospitals.name`, `specialisations.name` | Prefix matching on names |
| `doctor_address(city, doctor_id)` | City filtering |
| `doctor_hospital(hospital_id, doctor_id)` | Reverse lookup from hospital to doctor IDs |
| `doctor_specialisation(specialisation_id, doctor_id)` | Reverse lookup from specialisation to doctor IDs |
| `(doctor_id, slot_date, status)` *(existing)* | Doctor/date availability lookups |

The database migration is safe to re-run: tables use `IF NOT EXISTS`, and the emergency-contact column and search indexes are added only when absent.

</details>

### Patient dashboard

The EC2 Flask app remains an API client and exposes:

`/patient/login` · `/patient/register` · `/patient/dashboard` · `/patient/profile` · `/patient/doctors/{doctorId}`

Patient requests go through API Gateway; the Flask app never connects directly to RDS.

### Deployed integration tests

`tests/integration/test_patient_domain.py` runs against the deployed API and covers registration/login, profile CRUD, patient identity isolation, doctor search, public doctor profile, and slot availability.

The deployment workflow invokes the idempotent DB migration before deploying the API, then runs this suite after stack validation. The GitHub Actions deployment role must permit `lambda:InvokeFunction` on `medislot-${DEPLOY_ENV}-db-migration`.

---

## 🔔 Event-driven Waitlist

Defined in `cloudformation/waitlist-events-stack.yaml`.

```mermaid
flowchart LR
    F([Seat freed]) --> M[SlotSeatFreed<br/>message]
    M --> P[waitlist-promotion]
    P --> O[15-min offer to<br/>earliest WAITING entry]
    O -->|accepted| B[✅ Booked]
    O -->|declined / expired| X[hold-expiry-sweeper]
    X -->|release seat| M
    O -.-> N[waitlist-notification<br/>SES email]

    style F fill:#dcfce7,stroke:#22c55e,color:#14532d
    style B fill:#dcfce7,stroke:#22c55e,color:#14532d
    style X fill:#fee2e2,stroke:#ef4444,color:#7f1d1d
    style N fill:#ede9fe,stroke:#8b5cf6,color:#4c1d95
```

| Handler | Role |
|---|---|
| `lambda/waitlist-promotion/` | Consumes `SlotSeatFreed` from SQS; creates a 15-minute offer for the earliest eligible `WAITING` entry |
| `lambda/hold-expiry-sweeper/` | Runs every minute via EventBridge Scheduler; expires offers, releases held seats, republishes `SlotSeatFreed` |
| `lambda/waitlist-notification/` | Sends offer emails through SES when a verified `SesFromAddress` is configured |

**Data model:** `appointment_slot.held_count` plus an `appointment_slot_holds` idempotency ledger. Booking SQL accounts for held seats, so an ordinary booking can never take a seat currently offered to a waitlisted patient. Reschedules publish a `SlotSeatFreed` outbox event for the original slot.

**Offers API:** patients view, accept, or decline active offers via the authenticated `/patients/me/waitlist-offers` API. Accepting converts the active RDS hold into a booked appointment and removes the waitlist entries for that slot. If the patient already has the maximum of three booked appointments with that doctor, the offer is declined instead: the hold is released, a `SlotSeatFreed` event is queued, and the next waiting patient is offered the seat.

> ✉️ **Enabling email:** set the GitHub Actions variable `SES_FROM_ADDRESS` to a verified SES sender. If blank, the notification Lambda logs that email is disabled. Make sure the deployment region has SES out of sandbox / recipient verification as appropriate.

---

## 📊 Observability

### Business metrics

Published under `${ProjectName}/${Env}/Appointments` (e.g. `medislot/dev/Appointments`).

| Metric | Notes |
|---|---|
| `AppointmentsBooked`, `BookingsRejectedFull`, `BookingConflictRetries` | Booking engine events |
| `ReschedulesSucceeded`, `ReschedulesCompensated` | Reschedule saga outcomes |
| `WaitlistPromotions`, `OffersExpired`, `NotificationsDispatched` | Waitlist and notification events |
| `CancellationsByTier` | Count with a `Tier` dimension |
| `RefundAmountTotal` | Refund values; use the `Sum` statistic |
| `SlotUtilisationPercent` | Per slot (`SlotId`, `DoctorId`): `(booked_count + held_count) / capacity * 100`; new and closed slots report 0% |
| `NoShowRate` | Emits 100 for `NO_SHOW`, 0 for `COMPLETED`; `Average` over a period gives the no-show percentage |

Metric publication errors are logged and never roll back appointment or waitlist operations.

VPC-attached publishers in private subnets use the CloudWatch Monitoring interface endpoint (`com.amazonaws.${AWS::Region}.monitoring`), keeping traffic private with no NAT or internet route. It is controlled by the network stack's `CreateInterfaceEndpoints` parameter and incurs standard interface endpoint charges.

### Alarms

Notifications go to the existing appointment-events SNS topic and its email subscription. Missing data is treated as non-breaching.

| Type | Condition |
|---|---|
| 💼 **Business** | ≥ 10 full-slot rejections **or** 5 booking conflicts in 5 min |
| 💼 **Business** | Any reschedule compensation in 5 min |
| 💼 **Business** | No-show rate > 50% for 3 consecutive hourly periods |
| ⚡ **Lambda** | Errors and throttles on appointment, reschedule, outcome, cancellation, slot-materialization, and waitlist functions |
| 🌐 **API / Frontend** | API Gateway 5xx; frontend EC2 status checks and CPU |
| 📨 **Queues** | Occupied waitlist DLQ, or promotion queue messages older than 5 min |
| 🗄 **RDS** | CPU ≥ 80% for 10 min; free storage < 5 GiB |

---

## 🔀 Development Workflow

- `master` is protected: **no direct commits**.
- Work on short-lived branches cut from the latest `master`.
- Every change goes through a **pull request** with a green pipeline and one peer approval.

| Type | Branch pattern | Example |
|---|---|---|
| ✨ Feature | `feature/<description>` | `feature/booking-concurrency-control` |
| 🐛 Bug fix | `fix/<description>` | `fix/refund-tier-boundary` |
| 🏗 Infrastructure | `infra/<description>` | `infra/monitoring-stack-alarms` |
| 📝 Documentation | `docs/<description>` | `docs/concurrency-design-note` |

---

## 📄 Documentation

Design notes and the deployment runbook (`docs/runbook.md`) live in [`docs/`](docs/).

<div align="center">

<br/>

<img src="https://capsule-render.vercel.app/api?type=waving&color=0:6366f1,100:0ea5e9&height=100&section=footer" alt="footer wave" />

Built as a capstone project · 2026

</div>