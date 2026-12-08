"""The request portal: requesters (no Bambuddy account) sign in with an emailed link, pick from
the catalog, ask for quantities by a date and follow progress. Admins accept or decline each
request; an accepted request becomes a demand of kind order.

Portal pages live under /request and use the requester cookie only. Operator pages live under
/requests and /settings/requesters and use the Bambuddy session.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import logging
import re
import secrets
import sqlite3

from fastapi import BackgroundTasks, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from platewright.core.names import slugify
from platewright.core.plan import demand_plan, fail_rate
from platewright.core.requests import MAX_NOTES, catalog, parse_request, progress
from platewright.mailer import Mail, Mailer, MailError
from platewright.web.context import Ctx, to_int
from platewright.web.routes import suggestions

logger = logging.getLogger(__name__)

LINK_MINUTES = 20
LINKS_PER_HOUR = 3
EMAIL_RE = re.compile(r"^[^@\s<>\"',;]+@[^@\s<>\"',;]+\.[^@\s<>\"',;]+$")


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def one_line(text: str, limit: int = 80) -> str:
    return " ".join(str(text or "").split())[:limit]


def long_date(iso: str) -> str:
    """'2026-12-20' as 'Sunday, December 20', for emails."""
    try:
        d = dt.date.fromisoformat(iso)
    except (TypeError, ValueError):
        return str(iso or "")
    return d.strftime("%A, %B ") + str(d.day) + ("" if d.year == dt.date.today().year else d.strftime(", %Y"))


def register(app: FastAPI, ctx: Ctx, mailer: Mailer):
    """Returns the suggestion step to run after every sync pass."""
    store = ctx.store
    cfg = ctx.cfg

    # -- helpers ------------------------------------------------------------------------------

    def requester(request: Request):
        rid = ctx.sessions.requester_id(request)
        r = store.requester(rid) if rid else None
        return r if r is not None and r["active"] else None

    def portal(request: Request, template: str, status_code: int = 200, **context):
        context.setdefault("requester", requester(request))
        context.setdefault("mail_ready", mailer.ready)
        return ctx.page(request, template, status_code, user=None, **context)

    def need_requester(request: Request):
        r = requester(request)
        if r is None:
            raise _SignIn()
        if request.method != "GET":
            ctx.same_origin(request)
        return r

    class _SignIn(Exception):
        pass

    @app.exception_handler(_SignIn)
    async def to_sign_in(request: Request, _exc: _SignIn):
        response = RedirectResponse("/request", status_code=303)
        ctx.sessions.requester_sign_out(response)
        return response

    def plans(today: dt.date | None = None):
        settings = store.settings()
        return demand_plan(store.open_demands(), store.delivered(),
                           {k: v["on_hand"] for k, v in store.stock().items()}, store.active_plates(),
                           fail_rate(store.run_totals(), settings), settings, today or dt.date.today())

    def the_catalog():
        return catalog(store.models(), store.active_plates(), {k: v["on_hand"] for k, v in store.stock().items()})

    def with_progress(rows):
        by_slug = {p.demand.slug: p for p in plans()}
        out = []
        for r in rows:
            agreed = store.demand_needs(r["demand_slug"]) if r["demand_slug"] else {}
            out.append((r, progress(r["status"], r["demand_status"], by_slug.get(r["demand_slug"] or ""),
                                    sum(agreed.values()) or r["total"])))
        return out

    def who(r) -> str:
        return one_line(r["org"] or r["name"]) if r["org"] else one_line(r["name"])

    def letter(to: str, subject: str, body: str) -> Mail:
        """A portal email: sent under the request page's name, signed with who to ask."""
        st = store.settings()
        sign = f"\n--\n{st.portal_title}" + (f"\nQuestions? {st.portal_contact}" if st.portal_contact else "") + "\n"
        return Mail(to=to, subject=f"{st.portal_title}: {subject}", text=body.rstrip() + "\n" + sign,
                    sender=st.portal_title)

    sugg = suggestions.register(app, ctx, mailer, suggestions.Helpers(
        requester=requester, portal=portal, need_requester=need_requester, the_catalog=the_catalog, who=who,
        letter=letter))

    # -- portal: signing in -------------------------------------------------------------------

    @app.get("/request", response_class=HTMLResponse)
    async def portal_home(request: Request):
        r = requester(request)
        if r is None:
            return portal(request, "portal_signin.html")
        await sugg.promote()
        rows = with_progress(store.requests(requester_id=r["id"]))
        return portal(request, "portal_home.html", rows=rows, suggested=sugg.rows(requester_id=r["id"]),
                      items={q["id"]: (q["demand_slug"] and store.demand_needs(q["demand_slug"])) or store.request_items(q["id"])
                             for q, _p in rows}, models=ctx.models_by_slug())

    @app.post("/request/sign-in", response_class=HTMLResponse)
    async def portal_send_link(request: Request, background: BackgroundTasks, email: str = Form("")):
        ctx.same_origin(request)
        if not mailer.ready:
            raise HTTPException(503, "We can't send sign-in emails right now. Please try again later.")
        email = email.strip().lower()[:254]
        if not EMAIL_RE.match(email):
            return portal(request, "portal_signin.html", 400, email=email, error="That doesn't look like an email address.")
        r = store.requester_by_email(email)
        since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)).replace(microsecond=0).isoformat()
        if r is not None and r["active"] and store.signin_tokens_since(r["id"], since) < LINKS_PER_HOUR:
            token = secrets.token_urlsafe(32)
            expires = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=LINK_MINUTES)).replace(microsecond=0)
            store.add_signin_token(r["id"], token_hash(token), expires.isoformat())
            link = f"{cfg.public_url}/request/link/{token}"
            text = (f"Hello {one_line(r['name'])},\n\nHere is your link to sign in:\n\n{link}\n\n"
                    f"It works once, within {LINK_MINUTES} minutes. If you didn't ask for it, you can ignore "
                    "this email.\n")
            # After the response, so a listed address takes no longer to answer than any other.
            background.add_task(send_quietly, letter(email, "your sign-in link", text))
        elif r is not None:
            logger.info("No sign-in link for requester %s: inactive or over %s links an hour", r["id"], LINKS_PER_HOUR)
        return portal(request, "portal_check_email.html", email=email, minutes=LINK_MINUTES)

    async def send_quietly(mail: Mail) -> None:
        try:
            await mailer.send(mail)
        except MailError:
            pass  # logged by the mailer

    @app.get("/request/link/{token}", response_class=HTMLResponse)
    async def portal_link(request: Request, token: str):
        """Shows a button and doesn't use the token: mail scanners open links before people do."""
        r = store.signin_token(token_hash(token))
        if r is None:
            return portal(request, "portal_signin.html", 410,
                          error="That sign-in link has expired or was already used. Ask for a new one below.")
        response = portal(request, "portal_link.html", person=one_line(r["name"]), token=token)
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.post("/request/link/{token}")
    async def portal_use_link(request: Request, token: str):
        ctx.same_origin(request)
        rid = store.use_signin_token(token_hash(token))
        if rid is None:
            return portal(request, "portal_signin.html", 410,
                          error="That sign-in link has expired or was already used. Ask for a new one below.")
        response = RedirectResponse("/request", status_code=303)
        ctx.sessions.requester_sign_in(response, rid)
        return response

    @app.post("/request/sign-out")
    async def portal_sign_out(request: Request):
        ctx.same_origin(request)
        response = RedirectResponse("/request?notice=Signed+out", status_code=303)
        ctx.sessions.requester_sign_out(response)
        return response

    # -- portal: asking and following ---------------------------------------------------------

    @app.get("/request/new", response_class=HTMLResponse)
    async def portal_new(request: Request):
        need_requester(request)
        min_due = dt.date.today().isoformat()
        return portal(request, "portal_new.html", items=the_catalog(), form={}, errors=[], min_due=min_due)

    @app.post("/request/new", response_class=HTMLResponse)
    async def portal_create(request: Request):
        r = need_requester(request)
        form = await request.form()
        items_ = the_catalog()
        today = dt.date.today()
        asked, due, notes, errors = parse_request(dict(form), {c.slug for c in items_}, today)
        if errors:
            return portal(request, "portal_new.html", 400, items=items_, form=dict(form), errors=errors,
                          min_due=today.isoformat())
        rid = store.add_request(r["id"], due=due, notes=notes, items=asked)
        total = sum(asked.values())
        unit = store.settings().unit(total)
        try:
            await ctx.extra["messenger"].send(f"New request from {who(r)}",
                                              f"{who(r)} asks for {total} {unit} by {due}. Accept or decline it in "
                                              "Platewright.", f"/requests/{rid}")
        except Exception:
            logger.exception("Couldn't announce request %s", rid)
        return RedirectResponse(f"/request/{rid}?notice=Sent.+You'll+get+an+email+when+it's+answered.", status_code=303)

    def own_request(request: Request, request_id: int):
        r = need_requester(request)
        q = store.request(request_id)
        if q is None or q["requester_id"] != r["id"]:
            raise HTTPException(404, "There's no request at this address.")
        return r, q

    @app.get("/request/{request_id:int}", response_class=HTMLResponse)
    async def portal_request(request: Request, request_id: int):
        _r, q = own_request(request, request_id)
        (q, prog), = with_progress([q])
        agreed = store.demand_needs(q["demand_slug"]) if q["demand_slug"] else {}
        return portal(request, "portal_request.html", q=q, prog=prog, asked=store.request_items(request_id),
                      agreed=agreed, models=ctx.models_by_slug())

    @app.post("/request/{request_id:int}/cancel")
    async def portal_cancel(request: Request, request_id: int):
        r, _q = own_request(request, request_id)
        if not store.cancel_request(request_id, r["id"]):
            return ctx.back(f"/request/{request_id}", "It was already answered, so it can't be cancelled here.", "warn")
        return ctx.back(f"/request/{request_id}", "Cancelled")

    @app.get("/request/thumb/{slug}")
    async def portal_thumb(request: Request, slug: str):
        need_requester(request)
        item = next((c for c in the_catalog() if c.slug == slug), None)
        if item is None or not item.file_id:
            return Response(status_code=404)
        try:
            res = await ctx.bambuddy._http.get(f"/library/files/{item.file_id}/thumbnail",
                                               headers={"X-API-Key": cfg.bambuddy_key})
        except Exception:
            return Response(status_code=502)
        if res.status_code != 200 or not res.headers.get("content-type", "").startswith("image/"):
            return Response(status_code=404)
        return Response(res.content, media_type=res.headers["content-type"],
                        headers={"Cache-Control": "private, max-age=3600"})

    # -- operator: answering requests ---------------------------------------------------------

    @app.get("/requests", response_class=HTMLResponse)
    async def requests_page(request: Request):
        user = ctx.user(request)
        await sugg.promote()
        return ctx.page(request, "requests.html", user=user, nav="demand", rows=with_progress(store.requests()),
                        suggested=sugg.rows(), mail_ready=mailer.ready, requesters=len(store.requesters()))

    @app.get("/requests/{request_id:int}", response_class=HTMLResponse)
    async def request_detail(request: Request, request_id: int):
        user = ctx.user(request)
        q = store.request(request_id)
        if q is None:
            raise HTTPException(404, "No such request")
        (q, prog), = with_progress([q])
        default_name = f"{one_line(q['requester_org'] or q['requester_name'], 60)} request #{q['id']}"
        return ctx.page(request, "request_detail.html", user=user, nav="demand", q=q, prog=prog,
                        asked=store.request_items(request_id), models=ctx.models_by_slug(),
                        agreed=store.demand_needs(q["demand_slug"]) if q["demand_slug"] else {},
                        default_name=default_name, today=dt.date.today().isoformat())

    async def tell_requester(q, subject: str, text: str) -> str:
        """Email the requester; '' when it went, else words for the notice."""
        try:
            await mailer.send(letter(q["requester_email"], subject, text))
            return ""
        except MailError:
            return f" The email to {q['requester_email']} didn't go out; let them know yourself."

    @app.post("/requests/{request_id:int}/accept")
    async def accept(request: Request, request_id: int):
        user = ctx.require(request, "admin")
        q = store.request(request_id)
        if q is None:
            raise HTTPException(404, "No such request")
        form = await request.form()
        asked = store.request_items(request_id)
        items = {}
        for slug in asked:
            raw = str(form.get(f"qty_{slug}", "")).strip()
            n = to_int(raw)
            if n is None:
                raise HTTPException(400, "Quantities are whole numbers")
            if n > 0:
                items[slug] = n
        if not items:
            return ctx.back(f"/requests/{request_id}", "Nothing left to make: decline it instead.", "warn")
        due = str(form.get("due", "")).strip()
        try:
            dt.date.fromisoformat(due)
        except ValueError:
            raise HTTPException(400, "Due date must look like YYYY-MM-DD")
        name = one_line(form.get("name", ""), 120) or f"Request #{request_id}"
        reply = str(form.get("reply", "")).strip()[:MAX_NOTES]
        slug = slugify(name) or f"request-{request_id}"
        base, n = slug, 2
        while store.demand(slug) or slug == "new":
            slug, n = f"{base}-{n}", n + 1
        if not store.accept_request(request_id, slug=slug, name=name, due=due, items=items, reply=reply,
                                    by=user["username"]):
            return ctx.back(f"/requests/{request_id}", "It was already answered or cancelled.", "warn")
        models = ctx.models_by_slug()
        unit = store.settings().unit()
        lines = "\n".join(f"  {models[s]['name']}: {n}" + (f" (you asked for {asked[s]})" if asked[s] != n else "")
                          for s, n in items.items())
        dropped = [models[s]["name"] for s in asked if s not in items]
        text = (f"Hello {one_line(q['requester_name'])},\n\nGood news: we'll make these {unit} for you by "
                f"{long_date(due)}.\n\n{lines}\n"
                + (f"\nWe can't include: {', '.join(dropped)}.\n" if dropped else "")
                + (f"\n{reply}\n" if reply else "")
                + f"\nSee how far along they are: {cfg.public_url}/request/{request_id}\n")
        warn = await tell_requester(q, "we said yes to your request", text)
        return ctx.back(f"/demand/{slug}", f"Accepted; it's now the demand \"{name}\".{warn}", "warn" if warn else "")

    @app.post("/requests/{request_id:int}/decline")
    async def decline(request: Request, request_id: int, reply: str = Form("")):
        user = ctx.require(request, "admin")
        q = store.request(request_id)
        if q is None:
            raise HTTPException(404, "No such request")
        reply = reply.strip()[:MAX_NOTES]
        if not reply:
            return ctx.back(f"/requests/{request_id}", "Say why, so they know what to do instead.", "warn")
        if not store.decline_request(request_id, reply, user["username"]):
            return ctx.back(f"/requests/{request_id}", "It was already answered or cancelled.", "warn")
        text = (f"Hello {one_line(q['requester_name'])},\n\nSorry, we can't do your request for "
                f"{long_date(q['due'])}:\n\n{reply}\n\nYour requests: {cfg.public_url}/request\n")
        warn = await tell_requester(q, "about your request", text)
        return ctx.back(f"/requests/{request_id}", f"Declined.{warn}", "warn" if warn else "")

    # -- operator: who may ask ----------------------------------------------------------------

    @app.get("/settings/requesters", response_class=HTMLResponse)
    async def requesters_page(request: Request):
        user = ctx.require(request, "admin")
        return ctx.page(request, "requesters.html", user=user, nav="settings", rows=store.requesters(),
                        mail_ready=mailer.ready, mail_configured=cfg.mail_configured,
                        portal_url=f"{cfg.public_url}/request", catalog=the_catalog())

    @app.post("/settings/requesters")
    async def add_requester(request: Request, email: str = Form(""), name: str = Form(""), org: str = Form("")):
        user = ctx.require(request, "admin")
        email = email.strip().lower()[:254]
        name, org = one_line(name), one_line(org)
        if not EMAIL_RE.match(email) or not name:
            return ctx.back("/settings/requesters", "Give an email address and a name.", "bad")
        try:
            store.add_requester(email, name, org, by=user["username"])
        except sqlite3.IntegrityError:
            return ctx.back("/settings/requesters", f"{email} is already on the list.", "warn")
        return ctx.back("/settings/requesters", f"Added {name}. Send them the address of the request page.")

    @app.post("/settings/requesters/page")
    async def save_page_text(request: Request, portal_title: str = Form(""), portal_intro: str = Form(""),
                             portal_contact: str = Form("")):
        ctx.require(request, "admin")
        store.set_settings({"portal_title": one_line(portal_title, 60) or "Requests",
                            "portal_intro": portal_intro.strip()[:600], "portal_contact": one_line(portal_contact, 120)})
        return ctx.back("/settings/requesters", "Saved")

    @app.post("/settings/requesters/{requester_id:int}")
    async def update_requester(request: Request, requester_id: int, name: str = Form(""), org: str = Form(""),
                               active: str = Form("")):
        ctx.require(request, "admin")
        r = store.requester(requester_id)
        if r is None:
            raise HTTPException(404, "No such requester")
        store.update_requester(requester_id, name=one_line(name) or r["name"], org=one_line(org),
                               active=active == "1")
        turned_off = r["active"] and active != "1"
        return ctx.back("/settings/requesters", f"{r['name']} can't sign in any more" if turned_off else "Saved")

    return sugg.promote


def waiting_count(store) -> int:
    return len(store.requests(status="requested")) + len(store.suggestions(status="suggested"))

