
# from functools import wraps

# import requests
# from flask import (
#     Blueprint,
#     session,
#     redirect,
#     url_for,
#     flash,
#     render_template,
#     request
# )

# from services.api_client import APIClient


# blackouts_bp = Blueprint("blackouts", __name__)


# def login_required(view):
#     @wraps(view)
#     def wrapped(*args, **kwargs):
#         if not session.get("access_token"):
#             flash("Please log in to continue.", "warning")
#             return redirect(url_for("auth.login"))

#         return view(*args, **kwargs)

#     return wrapped


# @blackouts_bp.route("/blackouts", methods=["GET"])
# @login_required
# def index():
#     blackouts = []

#     try:
#         response = APIClient.request(
#             "GET",
#             "/doctors/me/blackouts"
#         )

#         if response.status_code == 200:
#             data = response.json()
#             blackouts = data.get("blackouts", [])
#         else:
#             flash(
#                 "Unable to load blackout dates.",
#                 "danger"
#             )

#     except requests.RequestException:
#         flash(
#             "Unable to connect to the MediSlot API.",
#             "danger"
#         )

#     except ValueError:
#         flash(
#             "The API returned an invalid response.",
#             "danger"
#         )

#     return render_template(
#         "blackouts.html",
#         blackouts=blackouts
#     )


# @blackouts_bp.route("/blackouts/add", methods=["POST"])
# @login_required
# def add_blackout():
#     blackout_date = request.form.get(
#         "blackoutDate", ""
#     ).strip()

#     if not blackout_date:
#         flash(
#             "Please select a blackout date.",
#             "warning"
#         )
#         return redirect(url_for("blackouts.index"))

#     try:
#         response = APIClient.request(
#             "POST",
#             "/doctors/me/blackouts",
#             json={
#                 "blackoutDate": blackout_date
#             }
#         )

#         data = response.json()

#         if response.status_code == 201 and data.get("success"):

#             slots = data.get("slots", {})
#             appointments = data.get("appointments", {})
#             waitlist_cleanup = data.get("waitlistCleanup", {})

#             # Blackout success message
#             flash(
#                 data.get(
#                     "message",
#                     "Blackout date added successfully."
#                 ),
#                 "success"
#             )

#             # Number of slots closed
#             if slots.get("closed", 0):
#                 flash(
#                     f"{slots['closed']} slot(s) closed.",
#                     "info"
#                 )

#             # Number of appointments cancelled
#             if appointments.get("cancelled", 0):
#                 flash(
#                     f"{appointments['cancelled']} appointment(s) cancelled.",
#                     "warning"
#                 )

#             # Number of waitlist patients released
#             if waitlist_cleanup.get("waitlistDeleted", 0):
#                 flash(
#                     f"{waitlist_cleanup['waitlistDeleted']} waitlist patient(s) released from their slot.",
#                     "info"
#                 )

#             # Number of hold offers deleted
#             if waitlist_cleanup.get("offersDeleted", 0):
#                 flash(
#                     f"{waitlist_cleanup['offersDeleted']} hold offer(s) removed.",
#                     "info"
#                 )

#             # Number of active holds released
#             if waitlist_cleanup.get("holdsReleased", 0):
#                 flash(
#                     f"{waitlist_cleanup['holdsReleased']} active hold(s) released.",
#                     "info"
#                 )

#         else:
#             flash(
#                 data.get(
#                     "message",
#                     "Unable to add blackout date."
#                 ),
#                 "danger"
#             )

#     except requests.RequestException:
#         flash(
#             "Unable to connect to the MediSlot API.",
#             "danger"
#         )

#     except ValueError:
#         flash(
#             "The API returned an invalid response.",
#             "danger"
#         )

#     return redirect(url_for("blackouts.index"))


# @blackouts_bp.route(
#     "/blackouts/<int:blackout_id>/delete",
#     methods=["POST"]
# )
# @login_required
# def delete_blackout(blackout_id):
#     try:
#         response = APIClient.request(
#             "DELETE",
#             f"/doctors/me/blackouts/{blackout_id}"
#         )

#         data = response.json()

#         if response.status_code == 200 and data.get("success"):
#             flash(
#                 data.get(
#                     "message",
#                     "Blackout date deleted."
#                 ),
#                 "success"
#             )

#         else:
#             flash(
#                 data.get(
#                     "message",
#                     "Unable to delete blackout date."
#                 ),
#                 "danger"
#             )

#     except requests.RequestException:
#         flash(
#             "Unable to connect to the MediSlot API.",
#             "danger"
#         )

#     except ValueError:
#         flash(
#             "The API returned an invalid response.",
#             "danger"
#         )

#     return redirect(url_for("blackouts.index"))

from functools import wraps

import json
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


blackouts_bp = Blueprint("blackouts", __name__)


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("access_token"):
            flash("Please log in to continue.", "warning")
            return redirect(url_for("auth.login"))

        return view(*args, **kwargs)

    return wrapped


# =========================================================
# GET BLACKOUT DATES
# =========================================================

@blackouts_bp.route("/blackouts", methods=["GET"])
@login_required
def index():

    blackouts = []

    try:
        response = APIClient.request(
            "GET",
            "/doctors/me/blackouts"
        )

        if response.status_code == 200:
            data = response.json()
            blackouts = data.get("blackouts", [])

        else:
            data = response.json()
            flash(
                data.get("message", "Unable to load blackout dates."),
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

    return render_template(
        "blackouts.html",
        blackouts=blackouts
    )


# =========================================================
# CREATE BLACKOUT
# =========================================================

@blackouts_bp.route("/blackouts/add", methods=["POST"])
@login_required
def add_blackout():

    blackout_date = request.form.get(
        "blackoutDate", ""
    ).strip()

    if not blackout_date:
        flash(
            "Please select a blackout date.",
            "warning"
        )
        return redirect(url_for("blackouts.index"))

    try:
        confirmed = request.form.get("confirmed") == "true"
        preview_response = APIClient.request(
            "POST",
            "/doctors/me/blackouts",
            json={
                "blackoutDate": blackout_date,
                "preview": True,
            },
        )
        preview = preview_response.json()
        if (
            preview_response.status_code != 200
            or not isinstance(preview, dict)
            or not preview.get("success")
        ):
            flash(
                (
                    preview.get("message", "Unable to preview this blackout.")
                    if isinstance(preview, dict)
                    else "The API returned an invalid response."
                ),
                "danger",
            )
            return redirect(url_for("blackouts.index"))

        if confirmed:
            try:
                submitted_slot_ids = json.loads(
                    request.form.get("expectedSlotIds", "[]")
                )
                submitted_appointment_ids = json.loads(
                    request.form.get("expectedAppointmentIds", "[]")
                )
            except json.JSONDecodeError:
                submitted_slot_ids = None
                submitted_appointment_ids = None

            if (
                submitted_slot_ids != preview.get("slotIds")
                or submitted_appointment_ids != preview.get("appointmentIds")
            ):
                flash(
                    "Slots or appointments changed after the preview. Review the updated impact.",
                    "warning",
                )
                confirmed = False

        if not confirmed:
            return render_template(
                "blackout_confirm.html",
                preview=preview,
                confirm_url=url_for("blackouts.add_blackout"),
            )

        response = APIClient.request(
            "POST",
            "/doctors/me/blackouts",
            json={
                "blackoutDate": blackout_date,
                "confirmed": True,
                "expectedSlotIds": preview.get("slotIds", []),
                "expectedAppointmentIds": preview.get(
                    "appointmentIds",
                    [],
                ),
            },
        )

        data = response.json()
        if not isinstance(data, dict):
            raise ValueError("The API returned an invalid response.")

        if (
            response.status_code == 409
            and data.get("code") == "BLACKOUT_IMPACT_CHANGED"
        ):
            refreshed = APIClient.request(
                "POST",
                "/doctors/me/blackouts",
                json={
                    "blackoutDate": blackout_date,
                    "preview": True,
                },
            )
            if refreshed.status_code == 200:
                refreshed_preview = refreshed.json()
                if (
                    not isinstance(refreshed_preview, dict)
                    or not refreshed_preview.get("success")
                ):
                    flash(
                        "Unable to refresh the blackout impact.",
                        "danger",
                    )
                    return redirect(url_for("blackouts.index"))
                flash(
                    "The blackout impact changed. Review it before confirming again.",
                    "warning",
                )
                return render_template(
                    "blackout_confirm.html",
                    preview=refreshed_preview,
                    confirm_url=url_for("blackouts.add_blackout"),
                )

        if response.status_code == 201 and data.get("success"):

            # Blackout creation successful
            flash(
                data.get(
                    "message",
                    "Blackout date added successfully."
                ),
                "success"
            )

            # Slots closed
            slots = data.get("slots", {})

            if slots.get("closed", 0) > 0:
                flash(
                    f"{slots['closed']} slot(s) closed.",
                    "info"
                )

            # Appointments cancelled
            appointments = data.get("appointments", {})

            if appointments.get("cancelled", 0) > 0:
                flash(
                    f"{appointments['cancelled']} appointment(s) cancelled.",
                    "warning"
                )

            # Refunds recorded in the refund ledger
            refunds = data.get("refunds", {})

            if refunds.get("recorded", 0) > 0:
                flash(
                    f"{refunds['recorded']} refund record(s) created in the refund ledger.",
                    "info"
                )

            # Explain that no money was transferred
            if refunds.get("moneyTransferred") is False:
                flash(
                    "Refund entries were recorded, but no money was transferred.",
                    "info"
                )
            # Waitlist cleanup information
            waitlist_cleanup = data.get("waitlistCleanup", {})

            # Waitlist entries deleted
            waitlist_deleted = waitlist_cleanup.get("waitlistDeleted", 0)

            if waitlist_deleted > 0:
                flash(
                    f"{waitlist_deleted} waitlist entr(y/ies) removed from affected slots.",
                    "info"
                )

            # Patient counters updated
            counters_decremented = waitlist_cleanup.get(
                "activeCountersDecremented", 0
            )

            if counters_decremented > 0:
                flash(
                    f"{counters_decremented} patient waitlist counter(s) updated.",
                    "info"
                )

            # Hold offers deleted
            offers_deleted = waitlist_cleanup.get("offersDeleted", 0)

            if offers_deleted > 0:
                flash(
                    f"{offers_deleted} active hold offer(s) removed.",
                    "info"
                )

            # Active holds released
            holds_released = waitlist_cleanup.get("holdsReleased", 0)

            if holds_released > 0:
                flash(
                    f"{holds_released} active slot hold(s) released.",
                    "info"
                )

            # Cleanup completion message
            if waitlist_cleanup:
                flash(
                    "Waitlist cleanup completed successfully.",
                    "success"
                )
            else:
                flash(
                    "No waitlist cleanup information was returned by the API.",
                    "warning"
                )

        else:
            flash(
                data.get(
                    "message",
                    "Unable to add blackout date."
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

    return redirect(url_for("blackouts.index"))


# =========================================================
# DELETE BLACKOUT
# =========================================================

@blackouts_bp.route(
    "/blackouts/<int:blackout_id>/delete",
    methods=["POST"]
)
@login_required
def delete_blackout(blackout_id):

    try:
        response = APIClient.request(
            "DELETE",
            f"/doctors/me/blackouts/{blackout_id}"
        )

        data = response.json()

        if response.status_code == 200 and data.get("success"):

            flash(
                data.get(
                    "message",
                    "Blackout date deleted successfully."
                ),
                "success"
            )

            flash(
                data.get(
                    "note",
                    "Previously closed slots and cancelled appointments are not automatically restored."
                ),
                "info"
            )

        else:
            flash(
                data.get(
                    "message",
                    "Unable to delete blackout date."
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

    return redirect(url_for("blackouts.index"))

