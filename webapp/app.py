"""Web portal: applicants apply online; the admissions office screens and publishes merit lists.

Run locally:   python -m webapp --seed 150
Then open      http://127.0.0.1:5000  (admissions office: /admin, password from CMS_ADMIN_PASSWORD)

The routes are thin: they check who is asking, read the form, call the cms
service functions, and render a page. All rules live in the cms package, so
the web app, the notebook and the tests exercise the same code.
"""
import datetime as dt
import functools
import hmac
import os
import secrets

from flask import (Flask, abort, current_app, flash, g, jsonify, redirect, render_template, request,
                   session, url_for)

from cms import admissions, config, db, documents, merit, payments, review
from cms.errors import CMSError
from cms.screening import agent
from cms.screening.backends import RegexBackend

CSRF_EXEMPT = {"payment_callback", "static"}


def now():
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def get_db():
    if "db" not in g:
        g.db = db.connect(current_app.config["DB_PATH"])
    return g.db


def csrf_token():
    if "_csrf" not in session:
        session["_csrf"] = secrets.token_urlsafe(32)
    return session["_csrf"]


def applicant_required(view):
    @functools.wraps(view)
    def wrapper(*args, **kwargs):
        if "applicant_id" not in session:
            flash("Please log in first.", "info")
            return redirect(url_for("login", next=request.path))
        return view(*args, **kwargs)
    return wrapper


def admin_required(view):
    @functools.wraps(view)
    def wrapper(*args, **kwargs):
        if not session.get("officer"):
            return redirect(url_for("admin_login"))
        return view(*args, **kwargs)
    return wrapper


def current_application():
    conn = get_db()
    app_id = admissions.create_application(conn, session["applicant_id"])
    return admissions.get_application(conn, app_id)


def create_app(db_path=None, upload_dir=None, testing=False, backend=None):
    app = Flask(__name__)
    instance = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "instance"))
    app.config.update(
        SECRET_KEY=os.environ.get("CMS_SECRET_KEY") or secrets.token_hex(32),
        DB_PATH=db_path or os.environ.get("CMS_DB", os.path.join(instance, "cms.sqlite3")),
        UPLOAD_DIR=upload_dir or os.path.join(instance, "uploads"),
        ADMIN_PASSWORD=os.environ.get("CMS_ADMIN_PASSWORD", "admin-demo"),
        MAX_CONTENT_LENGTH=config.MAX_UPLOAD_BYTES + 64 * 1024,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        TESTING=testing,
    )
    os.makedirs(os.path.dirname(app.config["DB_PATH"]), exist_ok=True)
    conn = db.connect(app.config["DB_PATH"])
    db.init_db(conn)
    conn.close()
    app.extensions["screening_backend"] = backend or RegexBackend()
    app.jinja_env.filters["group_labels"] = lambda groups: ", ".join(config.HSSC_GROUPS[g] for g in groups)

    @app.teardown_appcontext
    def close_db(_exc):
        conn = g.pop("db", None)
        if conn is not None:
            conn.close()

    @app.before_request
    def csrf_protect():
        if request.method == "POST" and request.endpoint not in CSRF_EXEMPT:
            sent = request.form.get("_csrf", "")
            if not session.get("_csrf") or not hmac.compare_digest(session["_csrf"], sent):
                abort(400, "This form has expired. Please go back and reload the page.")

    @app.context_processor
    def template_globals():
        return {"csrf_token": csrf_token, "cfg": config, "status_labels": admissions.STATUS_LABELS,
                "logged_in": "applicant_id" in session, "officer": session.get("officer")}

    @app.errorhandler(413)
    def too_large(_e):
        flash(f"File is larger than {config.MAX_UPLOAD_BYTES // (1024 * 1024)} MB.", "error")
        return redirect(request.referrer or url_for("index"))

    # ------------------------------------------------------------ public pages
    @app.route("/")
    def index():
        return render_template("index.html", programmes=config.PROGRAMMES)

    @app.route("/register", methods=["GET", "POST"])
    def register():
        if request.method == "POST":
            f = request.form
            try:
                applicant_id = admissions.register_applicant(
                    get_db(), cnic=f.get("cnic", ""), full_name=f.get("full_name", ""),
                    father_name=f.get("father_name", ""), date_of_birth=f.get("date_of_birth", ""),
                    email=f.get("email", ""), phone=f.get("phone", ""), password=f.get("password", ""))
            except CMSError as e:
                flash(str(e), "error")
                return render_template("register.html", form=f), 400
            session.clear()
            session["applicant_id"] = applicant_id
            flash("Account created. You can now fill in your application.", "success")
            return redirect(url_for("dashboard"))
        return render_template("register.html", form={})

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            a = admissions.authenticate(get_db(), request.form.get("login", ""), request.form.get("password", ""))
            if a is None:
                flash("CNIC / email or password is not correct.", "error")
                return render_template("login.html"), 401
            session.clear()
            session["applicant_id"] = a["id"]
            nxt = request.args.get("next", "")
            return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("dashboard"))
        return render_template("login.html")

    @app.route("/logout", methods=["POST"])
    def logout():
        session.clear()
        return redirect(url_for("index"))

    @app.route("/merit-lists")
    def merit_lists():
        lists = merit.published_lists(get_db())
        names = {p.code: p.name for p in config.PROGRAMMES}
        return render_template("merit_lists.html", lists=lists, names=names)

    @app.route("/merit-lists/<int:list_id>")
    def merit_list(list_id):
        lst, entries = merit.list_entries(get_db(), list_id)
        if lst is None:
            abort(404)
        return render_template("merit_list.html", lst=lst, entries=entries,
                               programme=config.PROGRAMME_BY_CODE[lst["programme"]], draft=False)

    @app.route("/check-result", methods=["GET", "POST"])
    def check_result():
        result = None
        if request.method == "POST":
            conn = get_db()
            app_row = admissions.application_by_form(conn, request.form.get("form_no", "").strip().upper())
            # both must match, so form numbers cannot be used to look up strangers
            if app_row is None or not hmac.compare_digest(app_row["cnic"], request.form.get("cnic", "").strip()):
                flash("No application found with this form number and CNIC / B-Form.", "error")
            else:
                result = merit.applicant_results(conn, app_row["id"])
        return render_template("check_result.html", result=result)

    # ------------------------------------------------------------ applicant
    @app.route("/dashboard")
    @applicant_required
    def dashboard():
        conn = get_db()
        app_row = current_application()
        vouchers = db.rows(conn, "SELECT * FROM vouchers WHERE application_id = ? ORDER BY issued_at",
                           (app_row["id"],))
        results = merit.applicant_results(conn, app_row["id"]) if app_row["choices"] else None
        missing = admissions.missing_items(conn, app_row["id"])
        return render_template("dashboard.html", a=app_row, missing=missing, vouchers=vouchers, results=results,
                               docs_done=not any(m.startswith("Upload") for m in missing))

    @app.route("/application", methods=["GET", "POST"])
    @applicant_required
    def application_form():
        conn = get_db()
        app_row = current_application()
        if request.method == "POST":
            f = request.form
            try:
                admissions.update_academics(
                    conn, app_row["id"], hssc_group=f.get("hssc_group"),
                    ssc_board=f.get("ssc_board"), ssc_roll=f.get("ssc_roll", ""),
                    ssc_obtained=f.get("ssc_obtained"), ssc_total=f.get("ssc_total"),
                    hssc_board=f.get("hssc_board"), hssc_roll=f.get("hssc_roll", ""),
                    hssc_obtained=f.get("hssc_obtained"), hssc_total=f.get("hssc_total"),
                    quota=f.get("quota") or None)
                admissions.set_choices(conn, app_row["id"], [f.get(f"choice{i}") for i in range(1, config.MAX_CHOICES + 1)])
            except CMSError as e:
                flash(str(e), "error")
                return render_template("application.html", a=app_row, form=f), 400
            flash("Application details saved. Next, upload your documents.", "success")
            return redirect(url_for("documents_page"))
        return render_template("application.html", a=app_row, form=None)

    @app.route("/documents", methods=["GET", "POST"])
    @applicant_required
    def documents_page():
        conn = get_db()
        app_row = current_application()
        if request.method == "POST":
            upload = request.files.get("file")
            try:
                if upload is None or not upload.filename:
                    raise CMSError("Please choose a file.")
                documents.store_document(conn, app_row["id"], request.form.get("doc_type", ""), upload.filename,
                                         upload.read(), storage_dir=current_app.config["UPLOAD_DIR"])
                flash("Document uploaded.", "success")
            except CMSError as e:
                flash(str(e), "error")
            return redirect(url_for("documents_page"))
        return render_template("documents.html", a=app_row, required=admissions.required_documents(app_row),
                               allowed=", ".join(sorted(config.ALLOWED_UPLOADS)))

    @app.route("/submit", methods=["POST"])
    @applicant_required
    def submit():
        conn = get_db()
        app_row = current_application()
        try:
            if app_row["status"] == admissions.NEEDS_CORRECTION:
                admissions.resubmit(conn, app_row["id"])
                flash("Application resubmitted for screening.", "success")
                return redirect(url_for("dashboard"))
            voucher = admissions.submit(conn, app_row["id"])
        except CMSError as e:
            flash(str(e), "error")
            return redirect(url_for("dashboard"))
        flash("Application submitted. Please pay the processing fee to complete it.", "success")
        return redirect(url_for("voucher", voucher_no=voucher))

    def _own_voucher(voucher_no):
        v = payments.get_voucher(get_db(), voucher_no)
        app_row = current_application()
        if v is None or v["application_id"] != app_row["id"]:
            abort(404)
        return v, app_row

    @app.route("/voucher/<voucher_no>")
    @applicant_required
    def voucher(voucher_no):
        v, app_row = _own_voucher(voucher_no)
        return render_template("voucher.html", v=v, a=app_row)

    @app.route("/sandbox-bank/<voucher_no>", methods=["GET", "POST"])
    @applicant_required
    def sandbox_pay(voucher_no):
        """Stand-in for the bank's payment page. It notifies the CMS the way a real
        gateway would: a signed server-to-server POST to /payments/callback."""
        v, app_row = _own_voucher(voucher_no)
        if request.method == "POST":
            client = current_app.test_client()

            def deliver(payload, signature):
                resp = client.post(url_for("payment_callback"), json=payload, headers={"X-Signature": signature})
                return resp.get_json()["outcome"]

            outcome, _ = payments.SandboxGateway(deliver).pay(voucher_no, v["amount"], paid_at=now())
            if outcome == "applied":
                flash("Payment received. Thank you.", "success")
            else:
                flash(f"Payment not accepted: {outcome}.", "error")
            return redirect(url_for("dashboard"))
        return render_template("sandbox_pay.html", v=v, a=app_row)

    @app.route("/payments/callback", methods=["POST"])
    def payment_callback():
        payload = request.get_json(silent=True)
        outcome = payments.handle_callback(get_db(), payload, request.headers.get("X-Signature", ""))
        code = 200 if outcome in ("applied", "duplicate") else 400
        return jsonify({"outcome": outcome}), code

    # ------------------------------------------------------------ admissions office
    @app.route("/admin/login", methods=["GET", "POST"])
    def admin_login():
        if request.method == "POST":
            name = request.form.get("officer", "").strip()
            ok = hmac.compare_digest(request.form.get("password", ""), current_app.config["ADMIN_PASSWORD"])
            if ok and name:
                session.clear()
                session["officer"] = name[:60]
                return redirect(url_for("admin_dashboard"))
            flash("Name and password are required, and the password must be correct.", "error")
        return render_template("admin_login.html")

    @app.route("/admin")
    @admin_required
    def admin_dashboard():
        conn = get_db()
        counts = {r["status"]: r["n"] for r in db.rows(conn, "SELECT status, COUNT(*) AS n FROM applications GROUP BY status")}
        offers = {r["status"]: r["n"] for r in db.rows(conn, "SELECT status, COUNT(*) AS n FROM offers GROUP BY status")}
        seats = [{"p": p, "vac": merit.vacancies(conn, p.code)} for p in config.PROGRAMMES]
        return render_template("admin_dashboard.html", counts=counts, offers=offers, seats=seats,
                               drafts=merit.draft_lists(conn), published=merit.published_lists(conn),
                               next_round=merit.next_round(conn), reviews=len(review.open_items(conn)),
                               backend=current_app.extensions["screening_backend"].name)

    @app.route("/admin/screen", methods=["POST"])
    @admin_required
    def admin_screen():
        results = agent.screen_pending(get_db(), current_app.extensions["screening_backend"])
        verified = sum(r["status"] == admissions.VERIFIED for r in results)
        flash(f"Screened {len(results)} application(s): {verified} verified, "
              f"{len(results) - verified} sent to the review queue.", "success")
        return redirect(url_for("admin_dashboard"))

    @app.route("/admin/review")
    @admin_required
    def admin_review():
        return render_template("admin_review.html", items=review.open_items(get_db()))

    @app.route("/admin/application/<int:app_id>", methods=["GET", "POST"])
    @admin_required
    def admin_application(app_id):
        conn = get_db()
        if request.method == "POST":
            try:
                review.resolve(conn, app_id, request.form.get("decision", ""), session["officer"],
                               request.form.get("note", ""))
                flash("Decision recorded.", "success")
                return redirect(url_for("admin_review"))
            except CMSError as e:
                flash(str(e), "error")
        a = admissions.get_application(conn, app_id)
        docs = db.rows(conn, "SELECT doc_type, original_name, sha256, text FROM documents WHERE application_id = ?",
                       (app_id,))
        board = {exam: agent.board_marks(conn, a[f"{exam.lower()}_board"], a[f"{exam.lower()}_roll"], exam)
                 for exam in ("SSC", "HSSC")}
        runs = db.rows(conn, "SELECT * FROM screening_runs WHERE application_id = ? ORDER BY id DESC", (app_id,))
        queue = db.rows(conn, "SELECT * FROM review_queue WHERE application_id = ? ORDER BY id", (app_id,))
        history = db.rows(conn, "SELECT * FROM audit_log WHERE entity = ? ORDER BY id", (f"application:{app_id}",))
        return render_template("admin_application.html", a=a, docs=docs, board=board, runs=runs, queue=queue,
                               history=history)

    @app.route("/admin/merit/generate", methods=["POST"])
    @admin_required
    def admin_generate():
        try:
            merit.generate_round(get_db(), at=now(), actor=f"officer:{session['officer']}")
            flash("Draft merit lists generated. Check them, then publish.", "success")
        except CMSError as e:
            flash(str(e), "error")
        return redirect(url_for("admin_dashboard"))

    @app.route("/admin/merit/publish", methods=["POST"])
    @admin_required
    def admin_publish():
        try:
            merit.publish_round(get_db(), at=now(), actor=f"officer:{session['officer']}")
            flash("Merit lists published. Admission-fee vouchers have been issued to selected applicants.", "success")
        except CMSError as e:
            flash(str(e), "error")
        return redirect(url_for("admin_dashboard"))

    @app.route("/admin/merit/draft/<int:list_id>")
    @admin_required
    def admin_draft(list_id):
        lst, entries = merit.list_entries(get_db(), list_id, published_only=False)
        if lst is None:
            abort(404)
        return render_template("merit_list.html", lst=lst, entries=entries,
                               programme=config.PROGRAMME_BY_CODE[lst["programme"]], draft=lst["published_at"] is None)

    @app.route("/admin/audit")
    @admin_required
    def admin_audit():
        entries = db.rows(get_db(), "SELECT * FROM audit_log ORDER BY id DESC LIMIT 300")
        return render_template("admin_audit.html", entries=entries)

    @app.route("/admin/logout", methods=["POST"])
    def admin_logout():
        session.clear()
        return redirect(url_for("index"))

    return app
