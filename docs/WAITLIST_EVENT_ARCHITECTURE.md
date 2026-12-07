# Event-driven waitlist promotion

## Resources added
- `SlotSeatFreedRule` equivalent (`SlotSeatFreedRule`) routes appointment events to `WaitlistPromotionQueue`.
- SQS queue has a redrive policy to `WaitlistPromotionDLQ` after five receives.
- `PromotionFunction` consumes one message at a time, reads FIFO waitlist order (`joined_key`), reserves a held seat in RDS, changes the entry from `WAITING` to `OFFERED`, writes a 15-minute offer to `HoldOffersTable`, then emits `WaitlistOfferCreated`.
- `HoldExpirySchedule` invokes `SweeperFunction` every minute. It expires ACTIVE offers, releases held seats, marks the waitlist entry `OFFER_EXPIRED`, and emits `SlotSeatFreed` so the next entry can be considered.
- The offer is shown only inside the matching patient's booking screen. No email or SES notification is sent.

## Booking-screen offer experience

- `GET /patients/me/waitlist-offers` returns only unexpired offers belonging to the authenticated patient.
- `POST /patients/me/waitlist-offers/{offerId}/accept` converts the reserved hold into a booked appointment. The API checks ownership and expiry on the server; the browser countdown is informational only.
- `POST /patients/me/waitlist-offers/{offerId}/decline` releases the hold and publishes `SlotSeatFreed` so the next FIFO waitlist entry can be considered.
- The doctor booking screen polls for new offers while it is open, displays the offer in the matching slot row, and shows the remaining time from the server-provided `expires_at`.
- `HoldExpirySchedule` runs every minute. An expired offer is released even if the patient leaves the page or their browser timer is closed.

## Required deployment configuration

1. Deploy the network stack first so it exports the waitlist queue ARN and URL and adds the queue as a second target on the existing `SlotSeatFreedRule`.
2. Deploy the application and IAM stacks so the patient-appointments Lambda receives access to `HoldOffersTable`.
3. Deploy the API stack to add the authenticated offer endpoints.
4. Deploy the waitlist-events stack after the network exports exist. Configure `HoldMinutes=15`.
5. Confirm `appointment_slot.held_count` and `appointment_slot_holds` exist in the database before enabling promotion. The existing booking transaction checks `booked_count + held_count < capacity`.

## Important consistency boundary
RDS and DynamoDB do not share a distributed transaction. Promotion uses a compensating action if the DynamoDB claim/offer write fails after the RDS hold is reserved. Operational alarms/reconciliation are still recommended for process termination between independent service writes. The acceptance and decline endpoints are implemented in the patient-appointments Lambda. RDS and DynamoDB still require compensating/reconciliation handling because they cannot participate in one distributed transaction; monitor stuck `ACCEPTING`/`DECLINING` states.

## Reschedule event
Rescheduling now adds a `SlotSeatFreed` outbox row for the old slot in the same SQL transaction as the appointment update. The outbox publisher uses each row's stored `detail_type`.
