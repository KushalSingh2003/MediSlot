# Event-driven waitlist promotion

## Resources added
- `SlotSeatFreedRule` equivalent (`SlotSeatFreedRule`) routes appointment events to `WaitlistPromotionQueue`.
- SQS queue has a redrive policy to `WaitlistPromotionDLQ` after five receives.
- `PromotionFunction` consumes one message at a time, reads FIFO waitlist order (`joined_key`), reserves a held seat in RDS, changes the entry from `WAITING` to `OFFERED`, writes a 15-minute offer to `HoldOffersTable`, then emits `WaitlistOfferCreated`.
- `HoldExpirySchedule` invokes `SweeperFunction` every minute. It expires ACTIVE offers, releases held seats, marks the waitlist entry `OFFER_EXPIRED`, and emits `SlotSeatFreed` so the next entry can be considered.
- `NotificationFunction` handles `WaitlistOfferCreated` and sends email through SES when `SesFromAddress` is configured.

## Required deployment configuration
1. Verify a sender identity in Amazon SES in the deployment region. Deploy the stack with `SesFromAddress=<verified-address>` to enable mail. The GitHub workflow leaves it blank by default, so deployment does not invent or assume a sender.
2. The database migration adds `appointment_slot.held_count`; the existing booking transaction now checks `booked_count + held_count < capacity`, preventing ordinary bookings from consuming an offered seat.
3. Ensure the Lambda security group has outbound access to RDS and AWS service endpoints/NAT for SSM, Secrets Manager, DynamoDB, EventBridge and SES.

## Important consistency boundary
RDS and DynamoDB do not share a distributed transaction. Promotion uses a compensating action if the DynamoDB claim/offer write fails after the RDS hold is reserved. Operational alarms/reconciliation are still recommended for process termination between independent service writes. The current project does not yet expose an offer-acceptance API: an accept endpoint must conditionally change an offer from `ACTIVE` to `ACCEPTED`, decrement `held_count`, increment `booked_count`, create the appointment in one RDS transaction, and prevent expired offers from being accepted. Do not expose offers as bookable until that endpoint is implemented and tested.

## Reschedule event
Rescheduling now adds a `SlotSeatFreed` outbox row for the old slot in the same SQL transaction as the appointment update. The outbox publisher uses each row's stored `detail_type`.
