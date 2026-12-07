# In-app waitlist offer implementation

## User experience
When a seat is released, the existing EventBridge `SlotSeatFreedRule` sends the event to the existing SNS target and the waitlist SQS queue. The promotion Lambda selects the earliest `WAITING` row by `joined_key`, reserves a seat for 15 minutes, and creates an `ACTIVE` offer. The offer is shown inline in the matching slot row on the patient's doctor booking page and waitlist schedule page. The page polls for new offers every 12 seconds.

No waitlist email is sent. The countdown is based on the server's `expires_at`; the API validates the expiry again when the patient accepts.

## Patient API
- `GET /patients/me/waitlist-offers`
- `POST /patients/me/waitlist-offers/{offerId}/accept`
- `POST /patients/me/waitlist-offers/{offerId}/decline`

All endpoints use the existing patient authorizer. The API verifies the offer's `patient_id` matches the authenticated patient.

## State flow
- Waitlist entry: `WAITING` -> `OFFERED` -> `ACCEPTED`, `DECLINED`, or `OFFER_EXPIRED`.
- Offer: `ACTIVE` -> `ACCEPTING` -> `ACCEPTED`, or `ACTIVE` -> `DECLINING` -> `DECLINED`, or `ACTIVE` -> `EXPIRING` -> `EXPIRED`.
- RDS seat hold: `ACTIVE` -> `CONSUMED` when accepted, or `ACTIVE` -> `RELEASED` when declined/expired.
- Accept moves one count from `held_count` to `booked_count` and creates the appointment in one RDS transaction.
- Decline/expiry releases the held count and publishes `SlotSeatFreed` so FIFO promotion continues.

## Deployment order
1. Network stack (queue, DLQ, queue policy, EventBridge target and queue exports).
2. Data stack (existing waitlist and hold-offer tables).
3. IAM stack (patient-appointments and event Lambda permissions).
4. Application stack (patient-appointments Lambda environment includes `HOLD_OFFERS_TABLE_NAME`).
5. API stack (authenticated offer routes).
6. Waitlist events stack (promotion Lambda, SQS mapping, sweeper and one-minute schedule).

Set `HoldMinutes` to `15`. Confirm `appointment_slot.held_count` and `appointment_slot_holds` are present before enabling promotion.

## Operational note
RDS and DynamoDB cannot share a distributed transaction. The implementation uses conditional state transitions and compensating operations, but operators should monitor Lambda errors and investigate stale `ACCEPTING`, `DECLINING`, or `EXPIRING` records.
