
from datetime import date, datetime
from functools import wraps
import json
# just a comment to avoid flake8 error for unused import
import requests

from flask import (
    Blueprint,
    session,
    redirect,
    url_for,
    flash,
    render_template,
    request
)

from services.api_client import APIClient


schedule_bp = Blueprint("schedule", __name__)


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("access_token"):
            flash("Please log in to continue.", "warning")
            return redirect(url_for("auth.login"))

        return view(*args, **kwargs)

    return wrapped


@schedule_bp.route("/schedule", methods=["GET"])
@login_required
def index():

    # Default to today's date if no date is selected.
    selected_date = request.args.get("date") or date.today().isoformat()

    try:
        datetime.strptime(selected_date, "%Y-%m-%d")
    except ValueError:
        selected_date = date.today().isoformat()
        flash("Invalid date selected.", "warning")

    summary = {
        "totalSlots": 0,
        "availableSlots": 0,
        "bookedSlots": 0,
        "closedSlots": 0
    }

    slots = []

    try:
        # Always send the date to the backend API.
        response = APIClient.request(
            "GET",
            "/doctors/me/schedule",
            params={
                "date": selected_date
            }
        )

        if response.status_code == 200:
            data = response.json()

            summary = data.get("summary", summary)
            slots = data.get("schedule", [])

        else:
            flash(
                "Unable to load schedule for the selected date.",
                "danger"
            )

    except requests.RequestException:
        flash(
            "Unable to connect to the MediSlot API.",
            "danger"
        )

    return render_template(
        "schedule.html",
        selected_date=selected_date,
        summary=summary,
        slots=slots
    )



@schedule_bp.route(
    "/schedule/slots/<int:slot_id>/cancel",
    methods=["POST"]
)
@login_required
def cancel_slot(slot_id):

    selected_date = request.form.get(
        "date"
    ) or date.today().isoformat()

    try:
        preview_response = APIClient.request(
            "GET",
            f"/doctors/me/slots/{slot_id}",
        )
        if preview_response.status_code != 200:
            flash(
                "Unable to preview the slot cancellation.",
                "danger",
            )
            return redirect(url_for("schedule.index", date=selected_date))

        preview = preview_response.json()
        if not isinstance(preview, dict) or not preview.get("success"):
            flash(
                "The slot cancellation preview returned an unexpected response.",
                "danger",
            )
            return redirect(url_for("schedule.index", date=selected_date))

        current_appointment_ids = preview.get("appointmentIds", [])
        current_active_holds = (preview.get("holds") or {}).get("active")
        if not isinstance(current_appointment_ids, list):
            flash(
                "The slot cancellation preview returned invalid appointment data.",
                "danger",
            )
            return redirect(url_for("schedule.index", date=selected_date))

        confirmed = request.form.get("confirmed") == "true"
        if confirmed:
            try:
                submitted_ids = json.loads(
                    request.form.get("expectedAppointmentIds", "[]")
                )
            except json.JSONDecodeError:
                submitted_ids = None

            if submitted_ids != current_appointment_ids:
                flash(
                    "Appointments changed after the preview. Review the updated impact before confirming.",
                    "warning",
                )
                confirmed = False

            try:
                submitted_holds = int(
                    request.form.get("expectedActiveHolds", "-1")
                )
            except ValueError:
                submitted_holds = -1
            if submitted_holds != current_active_holds:
                flash(
                    "Active holds changed after the preview. Review the updated impact before confirming.",
                    "warning",
                )
                confirmed = False

        if not confirmed:
            return render_template(
                "slot_cancel_confirm.html",
                preview=preview,
                selected_date=selected_date,
                cancel_url=url_for(
                    "schedule.cancel_slot",
                    slot_id=slot_id,
                ),
            )

        response = APIClient.request(
            "DELETE",
            f"/doctors/me/slots/{slot_id}",
            json={
                "confirmed": True,
                "expectedAppointmentIds": current_appointment_ids,
                "expectedActiveHolds": current_active_holds,
            },
        )

        data = response.json()

        if (
            response.status_code == 409
            and data.get("code") == "SLOT_IMPACT_CHANGED"
        ):
            flash(
                "Appointments changed before the cancellation was applied. Review the updated impact.",
                "warning",
            )
            refreshed = APIClient.request(
                "GET",
                f"/doctors/me/slots/{slot_id}",
            )
            if refreshed.status_code == 200:
                return render_template(
                    "slot_cancel_confirm.html",
                    preview=refreshed.json(),
                    selected_date=selected_date,
                    cancel_url=url_for(
                        "schedule.cancel_slot",
                        slot_id=slot_id,
                    ),
                )
            return redirect(url_for("schedule.index", date=selected_date))

        if response.status_code == 200 and data.get("success"):

            # -----------------------------------------
            # 1. SLOT INFORMATION
            # -----------------------------------------

            slot = data.get("slot", {})

            flash(
                data.get(
                    "message",
                    "Slot successfully cancelled."
                ),
                "success"
            )

            if slot:
                flash(
                    f"Slot {slot.get('slotId', slot_id)} "
                    f"on {slot.get('date', selected_date)} "
                    f"({slot.get('startTime', '')} - "
                    f"{slot.get('endTime', '')}) "
                    f"status: {slot.get('status', 'CLOSED')}.",
                    "info"
                )

            # -----------------------------------------
            # 2. CANCELLED APPOINTMENTS
            # -----------------------------------------

            appointments = data.get("appointments", {})

            cancelled_count = appointments.get("cancelled", 0)

            if cancelled_count > 0:
                flash(
                    f"{cancelled_count} associated appointment(s) cancelled.",
                    "info"
                )

            # -----------------------------------------
            # 3. REFUND INFORMATION
            # -----------------------------------------

            refunds = data.get("refunds", {})

            refund_count = refunds.get("recorded", 0)

            if refund_count > 0:
                flash(
                    f"{refund_count} full refund record(s) "
                    f"created in the refund ledger.",
                    "info"
                )

            if refunds.get("moneyTransferred") is False:
                flash(
                    "Refund records were created, but no money "
                    "was transferred automatically.",
                    "warning"
                )

            # -----------------------------------------
            # 4. ACTIVE HOLDS RELEASED
            # -----------------------------------------

            holds = data.get("holds", {})

            holds_released = holds.get("released", 0)

            if holds_released > 0:
                flash(
                    f"{holds_released} active hold(s) released.",
                    "info"
                )

            # -----------------------------------------
            # 5. WAITLIST CLEANUP INFORMATION
            # -----------------------------------------

            waitlist_cleanup = data.get(
                "waitlistCleanup", {}
            )

            patients_released = waitlist_cleanup.get(
                "patientsReleased", 0
            )

            entries_deleted = waitlist_cleanup.get(
                "entriesDeleted", 0
            )

            counters_decremented = waitlist_cleanup.get(
                "activeCountersDecremented", 0
            )

            offers_deleted = waitlist_cleanup.get(
                "offersDeleted", 0
            )

            if patients_released > 0:
                flash(
                    f"{patients_released} waitlist patient(s) released.",
                    "info"
                )

            if entries_deleted > 0:
                flash(
                    f"{entries_deleted} waitlist entr(y/ies) deleted.",
                    "info"
                )

            if counters_decremented > 0:
                flash(
                    f"{counters_decremented} patient waitlist counter(s) updated.",
                    "info"
                )

            if offers_deleted > 0:
                flash(
                    f"{offers_deleted} active hold offer(s) deleted.",
                    "info"
                )

            # -----------------------------------------
            # 6. CLEANUP STATUS
            # -----------------------------------------

            cleanup_complete = waitlist_cleanup.get(
                "cleanupComplete", False
            )

            cleanup_pending = data.get(
                "cleanupPending", not cleanup_complete
            )

            if cleanup_complete and not cleanup_pending:
                flash(
                    "Waitlist cleanup completed successfully.",
                    "success"
                )

            else:
                flash(
                    "Slot cancellation was committed, but waitlist "
                    "cleanup is pending. Reconciliation is required.",
                    "warning"
                )

        else:
            flash(
                data.get(
                    "message",
                    "Unable to cancel this slot."
                ),
                "danger"
            )

    except requests.RequestException:
        flash(
            "Unable to connect to the MediSlot API.",
            "danger"
        )

    except ValueError:
        flash(
            "The API returned an invalid response.",
            "danger"
        )

    return redirect(
        url_for(
            "schedule.index",
            date=selected_date
        )
    )

