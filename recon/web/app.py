"""FastAPI app: server-rendered pages, plain HTML forms, no external assets."""

from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlencode

from fastapi import Depends, FastAPI, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import or_, select
from sqlalchemy.orm import Session, sessionmaker

from recon import engine as eng
from recon import reports
from recon.app_settings import load_settings, save_settings
from recon.auth import SESSION_COOKIE, SESSION_MAX_AGE, new_csrf, read_session, sign_session, verify_password
from recon.config import SOURCES, Paths, get_paths, load_sources
from recon.db import init_db, make_engine, make_session_factory
from recon.importer import import_bytes
from recon.models import AuditLog, ImportLog, OrderResult, ReconException, User
from recon.money import fmt
from recon.service import (
    STATUS_LABELS as EX_STATUS_LABELS,
)
from recon.service import (
    ExceptionUpdateError,
    bulk_accept_rounding,
    order_records,
    reconcile_all,
    to_event,
    update_exception,
)
from recon.story import SOURCE_LABELS, story, timeline

HERE = Path(__file__).resolve().parent
SOURCE_NAMES = {"marketplace": "Marketplace", "processor": "Payment processor", "tax": "Tax vendor"}


class Redirect(Exception):
    def __init__(self, url: str):
        self.url = url


class Forbidden(Exception):
    pass


def create_app(session_factory: sessionmaker | None = None, paths: Paths | None = None) -> FastAPI:
    if session_factory is None:
        engine = make_engine()
        init_db(engine)
        session_factory = make_session_factory(engine)
    paths = paths or get_paths()

    app = FastAPI(title="Three-Way Sales Recon", docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    env = templates.env
    env.filters["money"] = lambda v, cur="USD", signed=False: fmt(v, cur, signed)
    env.filters["status_label"] = lambda s: eng.STATUS_LABELS.get(s, s)
    env.filters["ex_status"] = lambda s: EX_STATUS_LABELS.get(s, s)
    env.filters["source_label"] = lambda s: SOURCE_NAMES.get(s, s or "?")
    env.filters["pct"] = lambda v: f"{v * 100:.1f}%"
    env.filters["mdy"] = lambda d: d.strftime("%m/%d/%Y") if d else ""
    env.filters["dt"] = lambda d: reports._utc_to_local(d).strftime("%Y-%m-%d %H:%M") if d else ""
    env.filters["month_label"] = lambda m: date(int(m[:4]), int(m[5:7]), 1).strftime("%B %Y") if m else ""
    env.globals["RECONCILED"] = eng.RECONCILED_STATUSES

    def db():
        s = session_factory()
        try:
            yield s
        finally:
            s.close()

    def session_data(request: Request) -> dict | None:
        return read_session(request.cookies.get(SESSION_COOKIE))

    def current_user(request: Request, s: Session = Depends(db)) -> User:
        data = session_data(request)
        user = s.get(User, data["uid"]) if data else None
        if user is None:
            raise Redirect("/login?" + urlencode({"next": str(request.url.path)}))
        request.state.user = user
        request.state.csrf = data["csrf"]
        return user

    def finance_user(user: User = Depends(current_user)) -> User:
        if user.role != "finance":
            raise Forbidden()
        return user

    def check_csrf(request: Request, token: str) -> None:
        data = session_data(request)
        if not data or token != data.get("csrf"):
            raise Forbidden()

    def render(request: Request, name: str, **ctx) -> HTMLResponse:
        ctx.setdefault("user", getattr(request.state, "user", None))
        ctx.setdefault("csrf", getattr(request.state, "csrf", ""))
        ctx.setdefault("msg", request.query_params.get("msg"))
        ctx.setdefault("err", request.query_params.get("err"))
        return templates.TemplateResponse(request, name, ctx)

    @app.exception_handler(Redirect)
    async def _redirect(request, exc: Redirect):
        return RedirectResponse(exc.url, status_code=303)

    @app.exception_handler(Forbidden)
    async def _forbidden(request, exc):
        return templates.TemplateResponse(request, "error.html", {
            "user": getattr(request.state, "user", None), "title": "Not allowed",
            "message": "Your role does not have access to this page or action."}, status_code=403)

    # ------------------------------------------------------------ auth
    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request, next: str = "/dashboard"):
        return render(request, "login.html", next=next, error=None)

    @app.post("/login")
    def login(request: Request, email: str = Form(...), password: str = Form(...), next: str = Form("/dashboard"),
              s: Session = Depends(db)):
        user = s.scalars(select(User).where(User.email == email.strip().lower())).first()
        if user is None or not verify_password(password, user.password_hash, user.salt):
            return templates.TemplateResponse(request, "login.html", {"next": next, "error": "Wrong email or password.",
                                                                      "user": None}, status_code=401)
        target = next if next.startswith("/") and not next.startswith("//") else "/dashboard"
        resp = RedirectResponse(target, status_code=303)
        resp.set_cookie(SESSION_COOKIE, sign_session({"uid": user.id, "csrf": new_csrf()}), max_age=SESSION_MAX_AGE,
                        httponly=True, samesite="lax")
        return resp

    @app.post("/logout")
    def logout(request: Request, csrf: str = Form("")):
        check_csrf(request, csrf)
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(SESSION_COOKIE)
        return resp

    @app.get("/")
    def home():
        return RedirectResponse("/dashboard", status_code=303)

    # ------------------------------------------------------------ dashboard
    @app.get("/dashboard", response_class=HTMLResponse)
    def dashboard(request: Request, month: str | None = None, user: User = Depends(current_user), s: Session = Depends(db)):
        all_months = reports.months(s)
        month = month if month in all_months else reports.default_month(s)
        dash = reports.dashboard(s, month) if month else None
        return render(request, "dashboard.html", dash=dash, months=all_months, month=month)

    # ------------------------------------------------------------ exceptions
    @app.get("/exceptions", response_class=HTMLResponse)
    def exceptions(request: Request, type: str = "", marketplace: str = "", age: str = "", status: str = "active",
                   assignee: str = "", month: str = "", user: User = Depends(finance_user), s: Session = Depends(db)):
        q = select(ReconException)
        if type:
            q = q.where(ReconException.type == type)
        if marketplace:
            q = q.where(ReconException.marketplace == marketplace)
        if status == "active":
            q = q.where(ReconException.status.in_(("open", "investigating")))
        elif status:
            q = q.where(ReconException.status == status)
        if assignee == "__none__":
            q = q.where(ReconException.assignee.is_(None))
        elif assignee:
            q = q.where(ReconException.assignee == assignee)
        if month:
            q = q.where(ReconException.month == month)
        today = date.today()
        rows = [(e, (today - e.since_date).days) for e in s.scalars(q.order_by(ReconException.since_date, ReconException.id))]
        buckets = {"0-7": (0, 7), "8-30": (8, 30), "31-60": (31, 60), "61+": (61, 10**6)}
        if age in buckets:
            lo, hi = buckets[age]
            rows = [(e, a) for e, a in rows if lo <= a <= hi]
        settings = load_settings(s)
        rounding_open = s.query(ReconException).filter(ReconException.type == "rounding_within_tolerance",
                                                       ReconException.status.in_(("open", "investigating"))).count()
        types = sorted(set(s.scalars(select(ReconException.type).distinct())), key=lambda t: eng.STATUS_LABELS.get(t, t))
        mkts = sorted(x for x in s.scalars(select(ReconException.marketplace).distinct()) if x)
        users = list(s.scalars(select(User).order_by(User.email)))
        return render(request, "exceptions.html", rows=rows, types=types, mkts=mkts, users=users,
                      months=reports.months(s), rounding_open=rounding_open, tolerance=settings.tolerance,
                      f={"type": type, "marketplace": marketplace, "age": age, "status": status,
                         "assignee": assignee, "month": month}, statuses=EX_STATUS_LABELS, ages=list(buckets))

    @app.get("/exceptions/{ex_id}", response_class=HTMLResponse)
    def exception_detail(request: Request, ex_id: int, user: User = Depends(finance_user), s: Session = Depends(db)):
        ex = s.get(ReconException, ex_id)
        if ex is None:
            return render(request, "error.html", title="Not found", message=f"No exception #{ex_id}.")
        result = s.get(OrderResult, ex.order_id)
        recs = order_records(s, [ex.order_id]).get(ex.order_id, [])
        by_source = {src: [(r, m) for r, m in sorted(recs, key=lambda x: (x[0].event_date, x[0].id)) if r.source == src]
                     for src in SOURCES}
        history = list(s.scalars(select(AuditLog).where(AuditLog.entity == "exception", AuditLog.entity_id == str(ex.id))
                                 .order_by(AuditLog.ts, AuditLog.id)))
        others = list(s.scalars(select(ReconException).where(ReconException.order_id == ex.order_id,
                                                             ReconException.id != ex.id)))
        users = list(s.scalars(select(User).order_by(User.email)))
        return render(request, "exception_detail.html", ex=ex, result=result, by_source=by_source, history=history,
                      others=others, users=users, statuses=EX_STATUS_LABELS, age=(date.today() - ex.since_date).days)

    @app.post("/exceptions/{ex_id}")
    def exception_update(request: Request, ex_id: int, csrf: str = Form(""), status: str = Form(""),
                         note: str = Form(""), assignee: str = Form(""), user: User = Depends(finance_user),
                         s: Session = Depends(db)):
        check_csrf(request, csrf)
        ex = s.get(ReconException, ex_id)
        if ex is None:
            raise Redirect("/exceptions")
        try:
            changed = update_exception(s, ex, user.email, status=status or None, note=note, assignee=assignee)
        except ExceptionUpdateError as exc:
            s.rollback()
            raise Redirect(f"/exceptions/{ex_id}?" + urlencode({"err": str(exc)}))
        s.commit()
        msg = f"Saved ({', '.join(changed)})." if changed else "Nothing changed."
        raise Redirect(f"/exceptions/{ex_id}?" + urlencode({"msg": msg}))

    @app.post("/exceptions-bulk/accept-rounding")
    def bulk_rounding(request: Request, csrf: str = Form(""), user: User = Depends(finance_user), s: Session = Depends(db)):
        check_csrf(request, csrf)
        n = bulk_accept_rounding(s, user.email, load_settings(s).tolerance)
        s.commit()
        raise Redirect("/exceptions?" + urlencode({"msg": f"Accepted {n} rounding difference{'s' if n != 1 else ''}."}))

    # ------------------------------------------------------------ lookup (support + finance, read-only)
    @app.get("/lookup", response_class=HTMLResponse)
    def lookup(request: Request, q: str = "", user: User = Depends(current_user), s: Session = Depends(db)):
        matches = []
        term = q.strip()
        if term:
            norm = eng.normalize_order_id(term)
            matches = list(s.scalars(select(OrderResult).where(or_(
                OrderResult.order_id == norm, OrderResult.order_id == term.upper(),
                OrderResult.buyer_id == term.upper(), OrderResult.seller_id == term.upper(),
            )).order_by(OrderResult.first_date, OrderResult.order_id).limit(200)))
            if len(matches) == 1 and matches[0].order_id in (norm, term.upper()):
                raise Redirect(f"/orders/{matches[0].order_id}")
        return render(request, "lookup.html", q=term, matches=matches)

    @app.get("/orders/{order_id}", response_class=HTMLResponse)
    def order_view(request: Request, order_id: str, user: User = Depends(current_user), s: Session = Depends(db)):
        recs = order_records(s, [order_id]).get(order_id, [])
        result = s.get(OrderResult, order_id)
        if not recs or result is None:
            return render(request, "error.html", title="Not found", message=f"No records for order {order_id}.")
        from recon.service import _awaiting_match, _notes, coverage, engine_settings, rematch_unreferenced

        settings = engine_settings(s)
        _, outcomes = rematch_unreferenced(s, settings)
        s.rollback()  # read-only page: never persist anything from here
        res = eng.reconcile_order(order_id, [to_event(r, m) for r, m in recs], settings, _notes(outcomes).get(order_id),
                                  coverage(s), order_id in _awaiting_match(outcomes))
        mkt = next((r.marketplace for r, _ in recs if r.marketplace), None)
        exceptions = list(s.scalars(select(ReconException).where(ReconException.order_id == order_id)))
        first = next((r for r, _ in recs if r.source == "marketplace"), None)
        return render(request, "order.html", order_id=order_id, result=result, res=res, rows=timeline(recs),
                      story=story(res, mkt), exceptions=exceptions, first=first, source_labels=SOURCE_LABELS)

    # ------------------------------------------------------------ imports
    @app.get("/imports", response_class=HTMLResponse)
    def imports(request: Request, highlight: str = "", user: User = Depends(finance_user), s: Session = Depends(db)):
        logs = list(s.scalars(select(ImportLog).order_by(ImportLog.id.desc()).limit(300)))
        failed = [x for x in logs if x.status == "failed"]
        ids = {int(x) for x in highlight.split(",") if x.isdigit()}
        cfg = load_sources(paths.sources_yaml)
        patterns = {k: v["file_pattern"] for k, v in cfg["sources"].items()}
        return render(request, "imports.html", logs=logs, failed=failed, highlight=ids, patterns=patterns,
                      sources=SOURCE_NAMES)

    @app.post("/imports")
    async def upload(request: Request, csrf: str = Form(""), source: str = Form(""),
                     files: list[UploadFile] = File(...), user: User = Depends(finance_user), s: Session = Depends(db)):
        check_csrf(request, csrf)
        ids = []
        for f in files:
            if not f.filename:
                continue
            data = await f.read()
            res = import_bytes(s, data, f.filename, user.email, source=source or None, via="upload", paths=paths)
            ids.append(str(res.import_id))
        raise Redirect("/imports?" + urlencode({"highlight": ",".join(ids)}) if ids else "/imports")

    @app.get("/imports/{import_id}/download")
    def download(import_id: int, user: User = Depends(finance_user), s: Session = Depends(db)):
        log = s.get(ImportLog, import_id)
        if log is None or not log.stored_path:
            return Response("Not found", status_code=404)
        path = (paths.root / log.stored_path).resolve()
        if not path.is_relative_to(paths.stored_files.resolve()) or not path.exists():
            return Response("Not found", status_code=404)
        return Response(path.read_bytes(), media_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="{log.file_name}"'})

    # ------------------------------------------------------------ month-end close
    @app.get("/close", response_class=HTMLResponse)
    def close(request: Request, month: str | None = None, user: User = Depends(finance_user), s: Session = Depends(db)):
        all_months = reports.months(s)
        month = month if month in all_months else reports.default_month(s)
        totals = reports.source_totals(s, month) if month else []
        results, exceptions = reports.close_rows(s, month) if month else ([], [])
        open_ex = [e for e in exceptions if e.status in reports.OPEN]
        status_counts = {}
        for r in results:
            status_counts[r.status] = status_counts.get(r.status, 0) + 1
        return render(request, "close.html", month=month, months=all_months, totals=totals, open_ex=open_ex,
                      status_counts=sorted(status_counts.items(), key=lambda x: -x[1]), n_orders=len(results),
                      today=date.today())

    @app.get("/close/export.csv")
    def close_csv(month: str, part: str = "orders", user: User = Depends(finance_user), s: Session = Depends(db)):
        part = part if part in ("summary", "orders", "exceptions") else "orders"
        return Response(reports.export_csv(s, month, part), media_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="recon_close_{month}_{part}.csv"'})

    @app.get("/close/export.xlsx")
    def close_xlsx(month: str, user: User = Depends(finance_user), s: Session = Depends(db)):
        return Response(reports.export_xlsx(s, month),
                        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f'attachment; filename="recon_close_{month}.xlsx"'})

    # ------------------------------------------------------------ settings + audit
    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request, user: User = Depends(finance_user), s: Session = Depends(db)):
        return render(request, "settings.html", settings=load_settings(s))

    @app.post("/settings")
    def settings_save(request: Request, csrf: str = Form(""), tolerance: str = Form(...),
                      refund_window_days: str = Form(...), amount_match_window_days: str = Form(...),
                      baseline_hours: str = Form(...), user: User = Depends(finance_user), s: Session = Depends(db)):
        check_csrf(request, csrf)
        try:
            values = {"tolerance": Decimal(tolerance), "refund_window_days": int(refund_window_days),
                      "amount_match_window_days": int(amount_match_window_days), "baseline_hours": Decimal(baseline_hours)}
        except (InvalidOperation, ValueError):
            raise Redirect("/settings?" + urlencode({"err": "Please enter numbers only."}))
        if values["tolerance"] < 0 or values["refund_window_days"] < 0 or values["amount_match_window_days"] < 0 \
                or values["baseline_hours"] < 0:
            raise Redirect("/settings?" + urlencode({"err": "Values cannot be negative."}))
        old = load_settings(s)
        for k, v in values.items():
            if str(getattr(old, k)) != str(v):
                from recon.service import audit

                audit(s, user.email, "setting", k, "value", getattr(old, k), v)
        save_settings(s, **values)
        n = reconcile_all(s)
        s.commit()
        raise Redirect("/settings?" + urlencode({"msg": f"Saved. Re-reconciled {n} orders with the new settings."}))

    @app.get("/audit", response_class=HTMLResponse)
    def audit_page(request: Request, user: User = Depends(finance_user), s: Session = Depends(db)):
        rows = list(s.scalars(select(AuditLog).where(AuditLog.user != "system").order_by(AuditLog.id.desc()).limit(300)))
        system_count = s.query(AuditLog).filter(AuditLog.user == "system").count()
        return render(request, "audit.html", rows=rows, system_count=system_count)

    return app


_app: FastAPI | None = None


def __getattr__(name):  # lazy `recon.web.app:app` for uvicorn, so importing this module has no side effects
    global _app
    if name == "app":
        if _app is None:
            _app = create_app()
        return _app
    raise AttributeError(name)
