import json
from datetime import date, timedelta
from functools import wraps

import requests
from flask import (
    Blueprint,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from services.api_client import APIClient


doctor_shifts_bp = Blueprint(
    "doctor_shifts",
    __name__,
    url_prefix="/doctor/shifts",
)


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("access_token"):
            flash("Please log in to continue.", "warning")
            return redirect(url_for("auth.login"))
        return view(*args, **kwargs)

    return wrapped


def _api_data(api_response):
    try:
        payload = api_response.json()
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _impact_signature(slots):
    return sorted(
        (
            int(slot.get("slot_id", slot.get("slotId"))),
            tuple(sorted(
                int(value)
                for value in slot.get("appointmentIds", [])
            )),
            int(slot.get("held_count", slot.get("heldCount", 0))),
        )
        for slot in slots
    )


def _preview_shift_change(payload):
    response = APIClient.request(
        "POST",
        "/doctors/me/shifts/preview",
        json=payload,
    )
    return response, _api_data(response)


def _render_confirmation(payload, preview, message=None):
    if message:
        flash(message, "warning")
    return render_template(
        "schedule_change_confirm.html",
        change_payload=json.dumps(payload),
        impact=json.dumps(preview.get("affectedSlots", [])),
        affected_slots=preview.get("affectedSlots", []),
        appointments=preview.get("appointments", 0),
        holds=preview.get("holds", 0),
        action=payload["action"],
    )


def _apply_shift_change(payload):
    shift_id = payload.get("shiftId")
    if payload["action"] == "create":
        return APIClient.request(
            "POST",
            "/doctors/me/shifts",
            json={
                "dayOfWeek": payload["dayOfWeek"],
                "startTime": payload["startTime"],
                "endTime": payload["endTime"],
                "consultationTypeIds": payload["consultationTypeIds"],
                "isActive": payload["isActive"],
            },
        )
    if payload["action"] == "update":
        return APIClient.request(
            "PATCH",
            f"/doctors/me/shifts/{shift_id}",
            json={
                "dayOfWeek": payload["dayOfWeek"],
                "startTime": payload["startTime"],
                "endTime": payload["endTime"],
                "consultationTypeIds": payload["consultationTypeIds"],
                "isActive": payload["isActive"],
            },
        )
    return APIClient.request(
        "DELETE",
        f"/doctors/me/shifts/{shift_id}",
    )


def _cancel_affected_slots(slots):
    for slot in slots:
        slot_id = int(slot.get("slot_id", slot.get("slotId")))
        appointment_ids = slot.get("appointmentIds", [])
        if not appointment_ids and slot.get("appointments"):
            appointment_ids = [
                appointment.get(
                    "appointmentId",
                    appointment.get("appointment_id"),
                )
                for appointment in slot["appointments"]
            ]
        appointment_ids = sorted(int(value) for value in appointment_ids)
        expected_holds = int(
            slot.get("held_count", slot.get("heldCount", 0))
        )

        cancel_response = APIClient.request(
            "DELETE",
            f"/doctors/me/slots/{slot_id}",
            json={
                "confirmed": True,
                "expectedAppointmentIds": appointment_ids,
                "expectedActiveHolds": expected_holds,
            },
        )
        cancel_data = _api_data(cancel_response)
        if cancel_response.status_code == 409:
            return False, cancel_data
        if cancel_response.status_code != 200:
            return False, cancel_data
        if cancel_data.get("cleanupPending"):
            return False, {
                **cancel_data,
                "code": "WAITLIST_CLEANUP_PENDING",
            }
    return True, {}


@doctor_shifts_bp.route("/", methods=["GET"])
@login_required
def index():
    start_date = date.today()
    end_date = start_date + timedelta(days=29)
    shifts_path = (
        "/doctors/me/shifts"
        f"?from={start_date.isoformat()}&to={end_date.isoformat()}"
    )
    rules = []
    occurrences = []
    consultation_types = []

    try:
        shifts_response = APIClient.request("GET", shifts_path)
        shifts_data = _api_data(shifts_response)
        if shifts_response.status_code == 200:
            rules = shifts_data.get("rules", [])
            occurrences = shifts_data.get("shifts", [])
        else:
            flash(
                shifts_data.get("message", "Unable to load your shift schedule."),
                "danger",
            )

        consultation_response = APIClient.request(
            "GET",
            "/doctors/me/consultation-types",
        )
        consultation_data = _api_data(consultation_response)
        if consultation_response.status_code == 200:
            consultation_types = [
                item
                for item in consultation_data.get("consultationTypes", [])
                if isinstance(item, dict) and item.get("active") is True
            ]
        else:
            flash(
                consultation_data.get(
                    "message",
                    "Unable to load your active consultation types.",
                ),
                "danger",
            )
    except requests.RequestException:
        current_app.logger.exception("Unable to load doctor shift settings.")
        flash("Unable to connect to the MediSlot API.", "danger")

    return render_template(
        "doctor_schedule_manage.html",
        rules=rules,
        occurrences=occurrences,
        consultation_types=consultation_types,
        day_names={
            1: "Monday",
            2: "Tuesday",
            3: "Wednesday",
            4: "Thursday",
            5: "Friday",
            6: "Saturday",
            7: "Sunday",
        },
        start_date=start_date.isoformat(),
        end_date=end_date.isoformat(),
    )


@doctor_shifts_bp.route("/save", methods=["POST"])
@login_required
def save_shift():
    action = (
        "delete"
        if request.form.get("delete_shift") == "true"
        else request.form.get("action", "create")
    )
    if action not in {"create", "update", "delete"}:
        flash("Choose a valid shift action.", "danger")
        return redirect(url_for("doctor_shifts.index"))

    payload = {"action": action}
    if action != "create":
        try:
            payload["shiftId"] = int(request.form.get("shiftId", ""))
        except (TypeError, ValueError):
            flash("Choose a valid shift.", "danger")
            return redirect(url_for("doctor_shifts.index"))

    if action != "delete":
        try:
            payload.update({
                "dayOfWeek": int(request.form.get("dayOfWeek", "")),
                "startTime": request.form.get("startTime", "").strip(),
                "endTime": request.form.get("endTime", "").strip(),
                "consultationTypeIds": [
                    int(value)
                    for value in request.form.getlist("consultationTypeIds")
                ],
                "isActive": request.form.get("isActive") == "true",
            })
        except (TypeError, ValueError):
            flash("Complete the shift details with valid values.", "danger")
            return redirect(url_for("doctor_shifts.index"))

    try:
        preview_response, preview = _preview_shift_change(payload)
        if preview_response.status_code != 200:
            flash(
                preview.get("message", "Unable to preview this schedule change."),
                "danger",
            )
            return redirect(url_for("doctor_shifts.index"))

        affected_slots = preview.get("affectedSlots", [])
        if affected_slots:
            return _render_confirmation(payload, preview)

        api_response = _apply_shift_change(payload)
        result = _api_data(api_response)
        if api_response.status_code in (200, 201):
            flash(result.get("message", "Shift saved."), "success")
        elif result.get("shiftSaved"):
            flash(result.get("message", "Shift saved, but slot generation could not be queued."), "warning")
        else:
            flash(result.get("message", "Unable to save the shift."), "danger")
    except requests.RequestException:
        current_app.logger.exception("Unable to save doctor shift.")
        flash("Unable to connect to the MediSlot API.", "danger")

    return redirect(url_for("doctor_shifts.index"))


@doctor_shifts_bp.route("/confirm", methods=["POST"])
@login_required
def confirm_shift_change():
    try:
        payload = json.loads(request.form.get("changePayload", ""))
        displayed_impact = json.loads(request.form.get("impact", "[]"))
    except (TypeError, json.JSONDecodeError):
        flash("The schedule confirmation was invalid. Please try again.", "danger")
        return redirect(url_for("doctor_shifts.index"))

    if not isinstance(payload, dict) or payload.get("action") not in {
        "create",
        "update",
        "delete",
    } or not isinstance(displayed_impact, list):
        flash("The schedule confirmation was invalid. Please try again.", "danger")
        return redirect(url_for("doctor_shifts.index"))

    try:
        preview_response, preview = _preview_shift_change(payload)
        if preview_response.status_code != 200:
            flash(
                preview.get("message", "Unable to recheck the schedule impact."),
                "danger",
            )
            return redirect(url_for("doctor_shifts.index"))

        current_impact = preview.get("affectedSlots", [])
        if _impact_signature(displayed_impact) != _impact_signature(current_impact):
            return _render_confirmation(
                payload,
                preview,
                "The schedule impact changed. Review the updated appointments and confirm again.",
            )

        if current_impact:
            completed, cancellation_result = _cancel_affected_slots(
                current_impact
            )
            if not completed:
                if cancellation_result.get("code") == "SLOT_IMPACT_CHANGED":
                    refreshed_response, refreshed = _preview_shift_change(payload)
                    if refreshed_response.status_code == 200:
                        return _render_confirmation(
                            payload,
                            refreshed,
                            "Appointments or holds changed before cancellation. Review the updated impact.",
                        )
                if cancellation_result.get("code") == "WAITLIST_CLEANUP_PENDING":
                    flash(
                        "The affected slot was closed, but waitlist cleanup is pending. Retry cleanup from My Schedule before applying the shift change.",
                        "warning",
                    )
                else:
                    flash(
                        cancellation_result.get(
                            "message",
                            "Could not cancel every affected slot. The schedule was not changed.",
                        ),
                        "danger",
                    )
                return redirect(url_for("doctor_shifts.index"))

        api_response = _apply_shift_change(payload)
        result = _api_data(api_response)
        if api_response.status_code in (200, 201):
            flash(result.get("message", "Schedule change applied."), "success")
        elif result.get("code") == "SHIFT_IMPACT_REQUIRES_CONFIRMATION":
            refreshed = {
                "affectedSlots": result.get("affectedSlots", []),
                "appointments": sum(
                    len(slot.get("appointments", []))
                    for slot in result.get("affectedSlots", [])
                ),
                "holds": sum(
                    int(slot.get("held_count", 0))
                    for slot in result.get("affectedSlots", [])
                ),
            }
            return _render_confirmation(
                payload,
                refreshed,
                "New affected slots appeared while applying the change. Review them before continuing.",
            )
        elif result.get("shiftSaved"):
            flash(
                result.get(
                    "message",
                    "Schedule change was saved, but slot generation could not be queued.",
                ),
                "warning",
            )
        else:
            flash(
                result.get("message", "Unable to apply the schedule change."),
                "danger",
            )
    except requests.RequestException:
        current_app.logger.exception(
            "Unable to confirm doctor schedule change."
        )
        flash(
            "The schedule change could not be completed because the API is unavailable. Reopen the schedule and review the current impact before retrying.",
            "danger",
        )

    return redirect(url_for("doctor_shifts.index"))
