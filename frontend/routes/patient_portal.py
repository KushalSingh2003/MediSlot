"""Patient-facing pages. This Flask app remains an API client; it never accesses RDS."""
from functools import wraps
import requests
import uuid
from flask import Blueprint, current_app, flash, jsonify, redirect, render_template, request, session, url_for
from services.api_client import APIClient
from datetime import date, datetime

patient_bp = Blueprint("patient", __name__, url_prefix="/patient")


def patient_login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("access_token") or session.get("role") != "patient":
            flash("Please sign in with a patient account.", "warning")
            return redirect(url_for("patient.login"))
        return view(*args, **kwargs)
    return wrapped


@patient_bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET":
        return render_template("patient_login.html")
    email = request.form.get("email", "").strip().lower()
    password = request.form.get("password", "")
    if not email or not password:
        flash("Email and password are required.", "danger")
        return render_template("patient_login.html")
    try:
        result = requests.post(f"{APIClient.base_url()}/auth/patients/login",
            json={"email": email, "password": password}, timeout=20)
        data = result.json()
        if result.status_code != 200:
            flash(data.get("message", "Invalid email or password."), "danger")
            return render_template("patient_login.html")
        if not data.get("access_token") or not data.get("refresh_token"):
            flash("Invalid authentication response.", "danger")
            return render_template("patient_login.html")
        # Preserve an action selected from a waitlist email while replacing
        # any old/unauthenticated session data with the new login credentials.
        pending_action = session.get("pending_waitlist_action")
        session.clear()
        session.update(access_token=data["access_token"], refresh_token=data["refresh_token"],
                       token_type=data.get("token_type", "Bearer"), expires_in=data.get("expires_in", 900), role="patient")
        session.permanent = True

        if pending_action:
            session["pending_waitlist_action"] = pending_action
            return redirect(url_for(
                "patient.resume_waitlist_offer",
                offer_id=pending_action["offer_id"]
            ))

        return redirect(url_for("patient.dashboard"))
    except (requests.RequestException, ValueError):
        current_app.logger.exception("Patient login failed")
        flash("Unable to sign in. Please try again.", "danger")
        return render_template("patient_login.html")


@patient_bp.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "GET":
        return render_template("patient_register.html")
    payload = {"firstName": request.form.get("firstName", "").strip(),
        "lastName": request.form.get("lastName", "").strip(),
        "email": request.form.get("email", "").strip().lower(),
        "password": request.form.get("password", ""),
        "phone": request.form.get("phone", "").strip(),
        "city": request.form.get("city", "").strip(),
        "dateOfBirth": request.form.get("dateOfBirth", "").strip(),
        "gender": request.form.get("gender", "").strip()}
    if not all(payload[k] for k in ("firstName", "lastName", "email", "password")):
        flash("First name, last name, email and password are required.", "danger")
        return render_template("patient_register.html")
    try:
        result = requests.post(f"{APIClient.base_url()}/auth/patients/register", json=payload, timeout=25)
        data = result.json()
        if result.status_code in (200, 201):
            flash("Patient account created. Please sign in.", "success")
            return redirect(url_for("patient.login"))
        flash(data.get("message", "Registration failed."), "danger")
    except (requests.RequestException, ValueError):
        current_app.logger.exception("Patient registration failed")
        flash("Unable to register. Please try again.", "danger")
    return render_template("patient_register.html")


@patient_bp.route("/dashboard")
@patient_login_required
def dashboard():
    filters = {key: request.args.get(key, "").strip() for key in ("name", "hospital", "specialisation", "city")}
    params = {k: v for k, v in filters.items() if v}
    params.update(page=request.args.get("page", 1), pageSize=10)
    try:
        profile_response = APIClient.request("GET", "/patients/me")
        search_response = APIClient.request("GET", "/doctors", authenticated=False, params=params)
        profile = profile_response.json().get("profile", {}) if profile_response.status_code == 200 else {}
        results = search_response.json() if search_response.status_code == 200 else {"doctors": [], "pagination": {}}
        if profile_response.status_code != 200:
            flash("Unable to load patient profile.", "warning")
        if search_response.status_code != 200:
            flash(search_response.json().get("message", "Doctor search failed."), "danger")
        return render_template("patient_dashboard.html", profile=profile, doctors=results.get("doctors", []),
            pagination=results.get("pagination", {}), filters=filters)
    except requests.RequestException:
        flash("Unable to connect to MediSlot.", "danger")
        return render_template("patient_dashboard.html", profile={}, doctors=[], pagination={}, filters=filters)


@patient_bp.route("/profile", methods=["GET", "POST"])
@patient_login_required
def profile():
    if request.method == "POST":
        payload = {"name": request.form.get("name", "").strip(), "phone": request.form.get("phone", "").strip(),
            "city": request.form.get("city", "").strip(), "dateOfBirth": request.form.get("dateOfBirth", "").strip() or None,
            "gender": request.form.get("gender", "").strip() or None,
            "emergencyContact": request.form.get("emergencyContact", "").strip() or None}
        result = APIClient.request("PUT", "/patients/me", json=payload)
        if result.status_code == 200:
            flash("Profile updated successfully.", "success")
            return redirect(url_for("patient.profile"))
        try: message = result.json().get("message", "Unable to update profile.")
        except ValueError: message = "Unable to update profile."
        flash(message, "danger")
    result = APIClient.request("GET", "/patients/me")
    profile_data = result.json().get("profile", {}) if result.status_code == 200 else {}
    return render_template("patient_profile.html", profile=profile_data)


@patient_bp.route("/doctors/<doctor_id>")
@patient_login_required
def doctor_detail(doctor_id):
    from_date = request.args.get("from", "")
    to_date = request.args.get("to", "")
    doctor_response = APIClient.request("GET", f"/doctors/{doctor_id}", authenticated=False)
    doctor = doctor_response.json().get("doctor") if doctor_response.status_code == 200 else None
    slots = []
    if doctor and from_date and to_date:
        slot_response = APIClient.request("GET", f"/doctors/{doctor_id}/slots", authenticated=False,
            params={"from": from_date, "to": to_date})
        if slot_response.status_code == 200:
            slots = slot_response.json().get("slots", [])
        else:
            flash(slot_response.json().get("message", "Unable to load availability."), "danger")
    if not doctor:
        flash("Doctor not found.", "danger")
        return redirect(url_for("patient.dashboard"))
    offers = []
    try:
        offers_response = APIClient.request("GET", "/patients/me/waitlist-offers")
        if offers_response.status_code == 200:
            offers = _response_data(offers_response).get("offers", [])
    except requests.RequestException:
        current_app.logger.exception("Could not load waitlist offers on doctor booking screen")
    return render_template("patient_doctor.html", doctor=doctor, slots=slots, from_date=from_date, to_date=to_date, waitlist_offers=offers)
def _response_data(api_response):
    try:
        data = api_response.json()
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def _api_message(api_response, fallback):
    return _response_data(api_response).get("message", fallback)


@patient_bp.route("/waitlist-offer/<offer_id>/confirm", methods=["GET"])
def email_confirm_offer(offer_id):
    """Stage confirmation from the email; do not mutate the offer on GET."""
    session["pending_waitlist_action"] = {
        "offer_id": offer_id,
        "action": "accept",
    }
    if session.get("access_token") and session.get("role") == "patient":
        return redirect(url_for("patient.resume_waitlist_offer", offer_id=offer_id))
    return redirect(url_for("patient.login"))


@patient_bp.route("/waitlist-offer/<offer_id>/decline", methods=["GET"])
def email_decline_offer(offer_id):
    """Stage decline from the email; do not mutate the offer on GET."""
    session["pending_waitlist_action"] = {
        "offer_id": offer_id,
        "action": "decline",
    }
    if session.get("access_token") and session.get("role") == "patient":
        return redirect(url_for("patient.resume_waitlist_offer", offer_id=offer_id))
    return redirect(url_for("patient.login"))


@patient_bp.route("/waitlist-offer/<offer_id>/continue", methods=["GET"])
@patient_login_required
def resume_waitlist_offer(offer_id):
    """After login, show a page that POSTs the staged action to the API route."""
    pending_action = session.get("pending_waitlist_action")
    if not pending_action or pending_action.get("offer_id") != offer_id:
        flash("This waitlist email action is no longer available. Please check your offers.", "warning")
        return redirect(url_for("patient.dashboard"))

    action = pending_action.get("action")
    if action == "accept":
        endpoint = url_for("patient.accept_waitlist_offer", offer_id=offer_id)
        message = "Confirm this waitlist offer?"
        button_label = "Confirm offer"
    elif action == "decline":
        endpoint = url_for("patient.decline_waitlist_offer", offer_id=offer_id)
        message = "Decline this waitlist offer? The next eligible patient may then be notified."
        button_label = "Decline offer"
    else:
        session.pop("pending_waitlist_action", None)
        flash("Invalid waitlist email action.", "warning")
        return redirect(url_for("patient.dashboard"))

    # Remove the staged action before rendering so refreshing this page cannot
    # replay it. The actual state change happens only through the POST form.
    session.pop("pending_waitlist_action", None)
    return render_template(
        "patient_waitlist_offer_action.html",
        message=message,
        action_url=endpoint,
        button_label=button_label,
    )


@patient_bp.route("/appointments/book/<int:slot_id>", methods=["GET", "POST"])
@patient_login_required
def book_appointment(slot_id):
    if request.method == "GET":
        # Generate once for this booking attempt and put it in the form.
        return render_template(
            "patient_booking_confirm.html",
            slot_id=slot_id,
            idempotency_key=str(uuid.uuid4()),
        )

    raw_key = request.form.get("idempotency_key", "").strip()
    try:
        idempotency_key = str(uuid.UUID(raw_key))
    except (ValueError, TypeError, AttributeError):
        flash("Invalid booking attempt. Please try again.", "danger")
        return redirect(
            url_for("patient.book_appointment", slot_id=slot_id)
        )

    try:
        api_response = APIClient.request(
            "POST",
            "/patients/me/appointments",
            json={"slot_id": slot_id},
            headers={"Idempotency-Key": idempotency_key},
        )
    except requests.RequestException:
        current_app.logger.exception("Booking request could not be confirmed")
        flash(
            "We couldn't confirm the booking. Retry this same form to check it.",
            "warning",
        )
        # Preserve the key: the API may already have completed the booking.
        return render_template(
            "patient_booking_confirm.html",
            slot_id=slot_id,
            idempotency_key=idempotency_key,
        )

    data = _response_data(api_response)

    
    # Booking successful
    if api_response.status_code in (200, 201):
        appointment = data.get("appointment", data)
        appointment_id = appointment.get("appointment_id")

        flash(
            "Appointment booked successfully.",
            "success"
        )

        if appointment_id:
            return redirect(
                url_for(
                    "patient.appointment_detail",
                    appointment_id=appointment_id
                )
            )

        return redirect(url_for("patient.waitlists"))

    # Slot is full, but patient was successfully added to waitlist
    # Slot is full and the patient was added to the waitlist,
# or the patient is already on the waitlist.
    
# Slot is full and patient was added to the waitlist
    elif api_response.status_code == 202:

        waitlist = data.get("waitlist", data)

        waitlist_id = waitlist.get("waitlist_id")
        waitlist_slot_id = waitlist.get("slot_id", slot_id)
        waitlist_status = waitlist.get("status", "WAITING")

        message = data.get(
            "message",
            "Your waiting list request has been processed."
        )

        flash(message, "info")

        return redirect(
            url_for(
                "patient.waitlist_confirmation",
                waitlist_id=waitlist_id or "",
                slot_id=waitlist_slot_id,
                status=waitlist_status
            )
        )


        # Other booking errors
    else:
            flash(
                _api_message(
                    api_response,
                    "Unable to book this slot."
                ),
                "danger"
            )

            # Preserve the same idempotency key for retrying this attempt.
            return render_template(
                "patient_booking_confirm.html",
                slot_id=slot_id,
                idempotency_key=idempotency_key
            )



@patient_bp.route("/waitlist-offers/data")
@patient_login_required
def waitlist_offers_data():
    try:
        result = APIClient.request("GET", "/patients/me/waitlist-offers")
        if result.status_code == 200:
            return jsonify(_response_data(result)), 200
        return jsonify({"offers": []}), result.status_code
    except requests.RequestException:
        current_app.logger.exception("Could not refresh waitlist offers")
        return jsonify({"offers": []}), 503


@patient_bp.route("/waitlist-offers/<offer_id>/accept", methods=["POST"])
@patient_login_required
def accept_waitlist_offer(offer_id):
    try:
        result = APIClient.request("POST", f"/patients/me/waitlist-offers/{offer_id}/accept")
        data = _response_data(result)
        if result.status_code in (200, 201):
            appointment_id = data.get("appointment_id")
            if (
                result.status_code == 200
                and data.get("message") == "Offer already accepted"
            ):
                flash(
                    "This offer has already been accepted. Your appointment is booked.",
                    "info",
                )
            else:
                flash(
                    "Waitlist offer accepted. Your appointment is confirmed.",
                    "success",
                )
            if appointment_id:
                return redirect(url_for("patient.appointment_detail", appointment_id=appointment_id))
        elif result.status_code == 403:
            flash(
                "This offer belongs to another patient. "
                "Please log in using the account that received this offer.",
                "warning"
            )
        else:
            flash(
                _api_message(result, "This offer is no longer available."),
                "warning"
            )
        
    except requests.RequestException:
        current_app.logger.exception("Could not accept waitlist offer")
        flash("We could not confirm your response. Refresh the booking screen to check the offer status.", "warning")
    return redirect(request.referrer or url_for("patient.dashboard"))


@patient_bp.route("/waitlist-offers/<offer_id>/decline", methods=["POST"])
@patient_login_required
def decline_waitlist_offer(offer_id):
    try:
        result = APIClient.request("POST", f"/patients/me/waitlist-offers/{offer_id}/decline")
        if result.status_code == 200:
            flash(
                "Offer declined successfully. The next eligible patient will be notified.",
                "success",
            )
        elif result.status_code == 403:
            flash(
                "This offer belongs to another patient. "
                "Please log in using the account that received this offer.",
                "warning"
            )
        else:
            flash(
                _api_message(result, "This offer is no longer available."),
                "warning"
            )
    except requests.RequestException:
        current_app.logger.exception("Could not decline waitlist offer")
        flash("We could not confirm your response. Refresh the booking screen to check the offer status.", "warning")
    return redirect(url_for("patient.dashboard"))


@patient_bp.route("/appointments")
@patient_login_required
def appointments():
    try:
        api_response = APIClient.request(
            "GET",
            "/patients/me/appointments",
        )
    except requests.RequestException:
        current_app.logger.exception("Could not load patient appointments")
        flash("Unable to connect to MediSlot.", "danger")
        return render_template(
            "patient_appointments.html",
            appointments=[],
        )

    data = _response_data(api_response)
    if api_response.status_code != 200:
        flash(
            _api_message(api_response, "Unable to load appointments."),
            "danger",
        )
        items = []
    else:
        items = data.get("appointments", [])

    return render_template(
        "patient_appointments.html",
        appointments=items,
    )


@patient_bp.route("/appointments/<int:appointment_id>")
@patient_login_required
def appointment_detail(appointment_id):
    try:
        api_response = APIClient.request(
            "GET",
            f"/patients/me/appointments/{appointment_id}",
        )
    except requests.RequestException:
        current_app.logger.exception("Could not load appointment details")
        flash("Unable to connect to MediSlot.", "danger")
        return redirect(url_for("patient.appointments"))

    data = _response_data(api_response)
    if api_response.status_code != 200:
        flash(
            _api_message(api_response, "Appointment not found."),
            "danger",
        )
        return redirect(url_for("patient.appointments"))

    return render_template(
        "patient_appointment_detail.html",
        appointment=data.get("appointment", data),
    )


@patient_bp.route(
    "/appointments/<int:appointment_id>/hide",
    methods=["POST"],
)
@patient_login_required
def hide_appointment(appointment_id):
    try:
        api_response = APIClient.request(
            "POST",
            f"/patients/me/appointments/{appointment_id}/hide",
        )
    except requests.RequestException:
        current_app.logger.exception("Could not remove appointment from patient list")
        flash(
            "We couldn't confirm that the appointment was removed. Refresh your appointments to check.",
            "warning",
        )
        return redirect(url_for("patient.appointments"))

    if api_response.status_code == 200:
        flash("Appointment removed from your list.", "success")
    else:
        flash(
            _api_message(api_response, "Unable to remove appointment."),
            "danger",
        )

    return redirect(url_for("patient.appointments"))


@patient_bp.route(
    "/appointments/<int:appointment_id>/cancel",
    methods=["POST"],
)
@patient_login_required
def cancel_appointment(appointment_id):
    try:
        api_response = APIClient.request(
            "DELETE",
            f"/patients/me/appointments/{appointment_id}",
        )
    except requests.RequestException:
        current_app.logger.exception("Could not confirm appointment cancellation")
        flash(
            "We couldn't confirm the cancellation. Check the appointment status "
            "before trying again.",
            "warning",
        )
        return redirect(
            url_for(
                "patient.appointment_detail",
                appointment_id=appointment_id,
            )
        )

    data = _response_data(api_response)
    if api_response.status_code == 200:
        amount = data.get("refund_amount")
        if amount is not None:
            flash(
                f"Appointment cancelled. Calculated refund: {amount}.",
                "success",
            )
        else:
            flash("Appointment cancelled successfully.", "success")
    else:
        flash(
            _api_message(api_response, "Unable to cancel appointment."),
            "danger",
        )

    return redirect(
        url_for(
            "patient.appointment_detail",
            appointment_id=appointment_id,
        )
    )


@patient_bp.route("/refunds")
@patient_login_required
def refunds():
    try:
        api_response = APIClient.request(
            "GET",
            "/patients/me/refunds",
        )
    except requests.RequestException:
        current_app.logger.exception("Could not load patient refunds")
        flash("Unable to connect to MediSlot.", "danger")
        return render_template("patient_refunds.html", refunds=[])

    data = _response_data(api_response)
    if api_response.status_code != 200:
        flash(
            _api_message(api_response, "Unable to load refund history."),
            "danger",
        )
        items = []
    else:
        items = data.get("refunds", [])

    return render_template(
        "patient_refunds.html",
        refunds=items,
    )


@patient_bp.route("/logout", methods=["POST"])
def logout():
    refresh = session.get("refresh_token")
    if refresh:
        try: requests.post(f"{APIClient.base_url()}/auth/logout", json={"refresh_token": refresh}, timeout=10)
        except requests.RequestException: current_app.logger.warning("Patient logout API could not be reached")
    session.clear()
    return redirect(url_for("patient.login"))
@patient_bp.route("/waitlists")
@patient_login_required
def waitlists():
    try:
        api_response = APIClient.request(
            "GET",
            "/patients/me/waitlists"
        )

    except requests.RequestException:
        current_app.logger.exception(
            "Could not load patient waitlists"
        )
        flash("Unable to connect to MediSlot.", "danger")
        return render_template(
            "patient_waitlists.html",
            waitlists=[]
        )

    data = _response_data(api_response)

    if api_response.status_code != 200:
        flash(
            _api_message(
                api_response,
                "Unable to load your waitlists."
            ),
            "danger"
        )
        entries = []
    else:
        entries = data.get("waitlists", [])
        # Fetch doctor names for each waitlist entry
    for entry in entries:

        doctor_id = entry.get("doctor_id")

        if not doctor_id:
            entry["doctor_name"] = "Doctor details unavailable"
            continue

        try:
            doctor_response = APIClient.request(
                "GET",
                f"/doctors/{doctor_id}",
                authenticated=False
            )

            if doctor_response.status_code == 200:
                doctor_data = _response_data(doctor_response)
                doctor = doctor_data.get("doctor", {})

                entry["doctor_name"] = doctor.get(
                    "name",
                    "Doctor details unavailable"
                )
            else:
                entry["doctor_name"] = "Doctor details unavailable"

        except requests.RequestException:
            current_app.logger.exception(
                "Could not fetch doctor details for waitlist slot %s",
                entry.get("slot_id")
            )
            entry["doctor_name"] = "Doctor details unavailable"

    return render_template(
        "patient_waitlists.html",
        waitlists=entries
    )

    
@patient_bp.route(
    "/waitlists/<waitlist_id>/delete",
    methods=["POST"]
)
@patient_login_required
def delete_waitlist(waitlist_id):
    try:
        api_response = APIClient.request(
            "DELETE",
            f"/patients/me/waitlists/{waitlist_id}"
        )

    except requests.RequestException:
        current_app.logger.exception(
            "Could not delete patient waitlist entry"
        )
        flash(
            "Unable to confirm waitlist removal. Please check your waitlists.",
            "warning"
        )
        return redirect(url_for("patient.waitlists"))

    data = _response_data(api_response)

    if api_response.status_code == 200:
        flash(
            data.get(
                "message",
                "Waitlist entry removed successfully."
            ),
            "success"
        )
    else:
        flash(
            _api_message(
                api_response,
                "Unable to remove waitlist entry."
            ),
            "danger"
        )

    return redirect(url_for("patient.waitlists"))
@patient_bp.route("/waitlist/doctors/<doctor_id>")
@patient_login_required
def waitlist_schedule(doctor_id):

    selected_date = request.args.get(
        "date",
        date.today().isoformat()
    )

    # Validate selected date
    try:
        datetime.strptime(selected_date, "%Y-%m-%d")
    except ValueError:
        flash("Invalid date. Please select a valid date.", "danger")
        return redirect(url_for("patient.dashboard"))

    try:
        # Fetch doctor details
        doctor_response = APIClient.request(
            "GET",
            f"/doctors/{doctor_id}",
            authenticated=False
        )

        if doctor_response.status_code != 200:
            flash("Unable to find doctor.", "danger")
            return redirect(url_for("patient.dashboard"))

        doctor = doctor_response.json().get("doctor")

        # Fetch doctor's schedule for selected date
        slots_response = APIClient.request(
            "GET",
            f"/doctors/{doctor_id}/slots",
            authenticated=False,
            params={
                "from": selected_date,
                "to": selected_date
            }
        )

        if slots_response.status_code != 200:
            flash("Unable to load doctor's schedule.", "danger")
            slots = []
        else:
            slots = slots_response.json().get("slots", [])

        offers = []
        try:
            offers_response = APIClient.request("GET", "/patients/me/waitlist-offers")
            if offers_response.status_code == 200:
                offers = _response_data(offers_response).get("offers", [])
        except requests.RequestException:
            current_app.logger.exception("Could not load waitlist offers on waitlist schedule")
        return render_template(
            "patient_waitlist_schedule.html",
            doctor=doctor,
            slots=slots,
            selected_date=selected_date,
            waitlist_offers=offers
        )

    except requests.RequestException:
        current_app.logger.exception(
            "Unable to load waitlist schedule"
        )
        flash("Unable to connect to MediSlot.", "danger")
        return redirect(url_for("patient.dashboard"))


@patient_bp.route(
    "/appointments/<int:appointment_id>/reschedule",
    methods=["GET", "POST"]
)
@patient_login_required
def reschedule_appointment(appointment_id):

    try:
        # 1. Fetch original appointment details
        appointment_response = APIClient.request(
            "GET",
            f"/patients/me/appointments/{appointment_id}"
        )

        if appointment_response.status_code != 200:
            flash("Unable to find appointment.", "danger")
            return redirect(url_for("patient.appointments"))

        appointment_data = _response_data(appointment_response)
        appointment = appointment_data.get("appointment", appointment_data)

        # 2. Get original doctor ID
        doctor_id = appointment.get("doctor_id")

        if not doctor_id:
            flash("Doctor information is unavailable.", "danger")
            return redirect(url_for("patient.appointments"))

        # 3. Fetch doctor details
        doctor_response = APIClient.request(
            "GET",
            f"/doctors/{doctor_id}",
            authenticated=False
        )

        if doctor_response.status_code != 200:
            flash("Unable to load doctor details.", "danger")
            return redirect(url_for("patient.appointments"))

        doctor = _response_data(doctor_response).get("doctor", {})

        # 4. Read selected date range
        from_date = request.form.get("from_date", "")
        to_date = request.form.get("to_date", "")

        slots = []

        if request.method == "POST":

            if not from_date or not to_date:
                flash("Please select both dates.", "danger")

            else:
                try:
                    start_date = date.fromisoformat(from_date)
                    end_date = date.fromisoformat(to_date)

                    if start_date < date.today():
                        flash("From date cannot be in the past.", "danger")

                    elif end_date < start_date:
                        flash("To date cannot be before From date.", "danger")

                    elif (end_date - start_date).days > 30:
                        flash("Please select a date range of up to 31 days.", "danger")

                    else:
                        # 5. Fetch slots for the original doctor
                        consultation_type_id = appointment.get(
                            "consultation_type_id"
                        )

                        params = {
                            "from": from_date,
                            "to": to_date
                        }

                        if consultation_type_id is not None:
                            params["consultationTypeId"] = consultation_type_id

                        slots_response = APIClient.request(
                            "GET",
                            f"/doctors/{doctor_id}/slots",
                            authenticated=False,
                            params=params
                        )

                        if slots_response.status_code == 200:
                            slots = _response_data(
                                slots_response
                            ).get("slots", [])
                            all_slots = _response_data(slots_response).get("slots", [])
                            print("Doctor ID:", doctor_id)
                            print("Consultation Type ID:", consultation_type_id)
                            print("From Date:", from_date)
                            print("To Date:", to_date)

                            print("Total slots returned by API:", len(all_slots))
                            print("All API slots:", all_slots)

                            # Only show slots with available capacity
                            slots = [
                                slot for slot in slots
                                if slot.get("availabilityStatus") == "AVAILABLE"
                                and int(slot.get("freeSeats", 0)) > 0
                            ]
                            print("Slots after filtering:", len(slots))

                        else:
                            flash(
                                _api_message(
                                    slots_response,
                                    "Unable to load available slots."
                                ),
                                "danger"
                            )

                except ValueError:
                    flash("Invalid date format.", "danger")

    except requests.RequestException:
        current_app.logger.exception(
            "Unable to load reschedule appointment details"
        )
        flash("Unable to connect to MediSlot.", "danger")
        return redirect(url_for("patient.appointments"))

    return render_template(
        "reschedule_appointment.html",
        appointment=appointment,
        doctor=doctor,
        appointment_id=appointment_id,
        from_date=from_date,
        to_date=to_date,
        slots=slots
    )
@patient_bp.route(
    "/appointments/<int:appointment_id>/confirm-reschedule",
    methods=["POST"]
)
@patient_login_required
def confirm_reschedule(appointment_id):
    new_slot_id = request.form.get("new_slot_id")

    if not new_slot_id:
        flash("Please select a slot.", "danger")
        return redirect(
            url_for(
                "patient.reschedule_appointment",
                appointment_id=appointment_id
            )
        )

    try:
        new_slot_id = int(new_slot_id)
        idempotency_session_key = (
            f"reschedule_idempotency:{appointment_id}:{new_slot_id}"
        )
        idempotency_key = session.get(idempotency_session_key)
        if not idempotency_key:
            idempotency_key = str(uuid.uuid4())
            session[idempotency_session_key] = idempotency_key

        api_response = APIClient.request(
            "POST",
            f"/patients/me/appointments/{appointment_id}/reschedule",
            json={
                "new_slot_id": new_slot_id
            },
            headers={"Idempotency-Key": idempotency_key},
        )

        if api_response.status_code in (200, 201):
            session.pop(idempotency_session_key, None)
            data = _response_data(api_response)
            flash(
                data.get(
                    "message",
                    "Appointment rescheduled successfully."
                ),
                "success"
            )
            return redirect(url_for("patient.appointments"))

        flash(
            _api_message(
                api_response,
                "Unable to reschedule appointment."
            ),
            "danger"
        )

    except requests.RequestException:
        flash(
            "Unable to connect to the server. Please try again.",
            "danger"
        )
    except ValueError:
        flash("Invalid slot selected.", "danger")

    return redirect(
        url_for(
            "patient.reschedule_appointment",
            appointment_id=appointment_id
        )
    )
@patient_bp.route("/waitlists/confirmation")
@patient_login_required
def waitlist_confirmation():
    waitlist = {
        "waitlist_id": request.args.get("waitlist_id"),
        "slot_id": request.args.get("slot_id"),
        "status": "WAITING"
    }

    return render_template(
        "waitlist_confirmation.html",
        waitlist=waitlist
    )