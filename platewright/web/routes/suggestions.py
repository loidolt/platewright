"""Model suggestions in the request portal: a requester links a model that isn't in the catalog,
optionally with how many by when. An admin adds it as a model (or links one that exists), or
declines. Once the model is in the catalog, the suggestion becomes a request (when it asked for
a quantity) or is marked available, and the requester gets an email.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from dataclasses import dataclass
from typing import Callable

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from platewright.bambuddy.client import BambuddyError
from platewright.core.names import model_slug
from platewright.core.requests import (MAX_NOTES, MAX_OPEN_SUGGESTIONS, parse_suggestion, suggest_host,
                                       suggestion_progress)
from platewright.mailer import Mailer, MailError
from platewright.web.context import Ctx

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Helpers:
    """What the request routes share: the signed-in requester, portal pages, the catalog."""
    requester: Callable
    portal: Callable
    need_requester: Callable
    the_catalog: Callable
    who: Callable
    letter: Callable  # (to, subject, body) -> Mail


def _line(text, limit: int = 120) -> str:
    return " ".join(str(text or "").split())[:limit]


def label(s) -> str:
    """What to call a suggestion: the requester's words, MakerWorld's title, or the link."""
    return _line(s["title"]) or _line(s["mw_title"]) or _line(s["url"], 80)


class Suggestions:
    def __init__(self, ctx: Ctx, mailer: Mailer, h: Helpers):
        self.ctx, self.store, self.mailer, self.h = ctx, ctx.store, mailer, h
        self._lock = asyncio.Lock()

    def rows(self, requester_id: int | None = None) -> list[tuple]:
        slugs = {c.slug for c in self.h.the_catalog()}
        return [(s, suggestion_progress(s["status"], s["model_status"], s["model_slug"] in slugs))
                for s in self.store.suggestions(requester_id=requester_id)]

    async def promote(self) -> list[int]:
        """Moves on every added suggestion whose model is now in the catalog, and emails its
        requester once. Returns the suggestion ids moved (for tests and logs)."""
        async with self._lock:
            added = self.store.suggestions(status="added")
            if not added:
                return []
            slugs = {c.slug for c in self.h.the_catalog()}
            unit = self.store.settings().unit()
            moved = []
            for s in added:
                rid = self.store.promote_suggestion(s["id"], slugs)
                if rid is None:
                    continue
                moved.append(s["id"])
                url = self.ctx.cfg.public_url
                if rid:
                    text = (f"Hello {_line(s['requester_name'], 80)},\n\nGood news: {s['model_name']}, which you "
                            f"suggested, passed our test print. Your {s['qty']} {unit} are now a request, and we'll "
                            f"email you once we've looked at it:\n\n{url}/request/{rid}\n")
                    subject = f"{s['model_name']} is ready"
                    try:
                        await self.ctx.extra["messenger"].send(
                            f"Request from suggestion: {s['model_name']}",
                            f"Suggestion #{s['id']} for {s['qty']} {unit} of {s['model_name']} is now request #{rid}.",
                            f"/requests/{rid}")
                    except Exception:
                        logger.exception("Couldn't announce request %s", rid)
                else:
                    text = (f"Hello {_line(s['requester_name'], 80)},\n\nGood news: {s['model_name']}, which you "
                            f"suggested, is ready. You can ask for it any time:\n\n{url}/request/new\n")
                    subject = f"{s['model_name']} is ready"
                try:
                    await self.mailer.send(self.h.letter(s["requester_email"], subject, text))
                except MailError:
                    pass  # logged by the mailer; the page shows the same
            return moved


def register(app: FastAPI, ctx: Ctx, mailer: Mailer, h: Helpers) -> Suggestions:
    store = ctx.store
    cfg = ctx.cfg
    sugg = Suggestions(ctx, mailer, h)

    async def makerworld(url: str) -> dict:
        if suggest_host(url) != "makerworld.com":
            return {}
        try:
            return await ctx.bambuddy.makerworld(url)
        except BambuddyError:
            return {}

    async def tell(s, subject: str, text: str) -> str:
        try:
            await mailer.send(h.letter(s["requester_email"], subject, text))
            return ""
        except MailError:
            return f" The email to {s['requester_email']} didn't go out; let them know yourself."

    # -- portal -----------------------------------------------------------------------------

    @app.get("/request/suggest", response_class=HTMLResponse)
    async def portal_suggest(request: Request):
        r = h.need_requester(request)
        return h.portal(request, "portal_suggest.html", form={}, errors=[], min_due=dt.date.today().isoformat(),
                        full=store.open_suggestions(r["id"]) >= MAX_OPEN_SUGGESTIONS)

    @app.post("/request/suggest", response_class=HTMLResponse)
    async def portal_suggest_send(request: Request):
        r = h.need_requester(request)
        form = dict(await request.form())
        today = dt.date.today()
        fields, errors = parse_suggestion(form, today)
        if store.open_suggestions(r["id"]) >= MAX_OPEN_SUGGESTIONS:
            errors.append(f"You have {MAX_OPEN_SUGGESTIONS} suggestions waiting already; wait for a reply first.")
        if errors:
            return h.portal(request, "portal_suggest.html", 400, form=form, errors=errors, min_due=today.isoformat(),
                            full=False)
        sid = store.add_suggestion(r["id"], mw=await makerworld(fields["url"]), **fields)
        s = store.suggestion(sid)
        what = f"{s['qty']} of " if s["qty"] else ""
        try:
            await ctx.extra["messenger"].send(f"New suggestion from {h.who(r)}",
                                              f"{h.who(r)} suggests {what}{label(s)}. Add it as a model or decline it "
                                              "in Platewright.", f"/suggestions/{sid}")
        except Exception:
            logger.exception("Couldn't announce suggestion %s", sid)
        return RedirectResponse(f"/request/suggestions/{sid}?notice=Sent.+You'll+get+an+email+when+it's+answered.",
                                status_code=303)

    def own(request: Request, suggestion_id: int):
        r = h.need_requester(request)
        s = store.suggestion(suggestion_id)
        if s is None or s["requester_id"] != r["id"]:
            raise HTTPException(404, "There's no suggestion at this address.")
        return r, s

    @app.get("/request/suggestions/{suggestion_id:int}", response_class=HTMLResponse)
    async def portal_suggestion(request: Request, suggestion_id: int):
        own(request, suggestion_id)
        await sugg.promote()
        s = store.suggestion(suggestion_id)
        slugs = {c.slug for c in h.the_catalog()}
        prog = suggestion_progress(s["status"], s["model_status"], s["model_slug"] in slugs)
        return h.portal(request, "portal_suggestion.html", s=s, prog=prog, label=label(s))

    @app.post("/request/suggestions/{suggestion_id:int}/cancel")
    async def portal_suggestion_cancel(request: Request, suggestion_id: int):
        r, _s = own(request, suggestion_id)
        if not store.cancel_suggestion(suggestion_id, r["id"]):
            return ctx.back(f"/request/suggestions/{suggestion_id}", "It was already answered, so it can't be cancelled here.",
                            "warn")
        return ctx.back(f"/request/suggestions/{suggestion_id}", "Cancelled")

    # -- operator ---------------------------------------------------------------------------

    @app.get("/suggestions/{suggestion_id:int}", response_class=HTMLResponse)
    async def suggestion_detail(request: Request, suggestion_id: int):
        user = ctx.user(request)
        await sugg.promote()
        s = store.suggestion(suggestion_id)
        if s is None:
            raise HTTPException(404, "No such suggestion")
        slugs = {c.slug for c in h.the_catalog()}
        prog = suggestion_progress(s["status"], s["model_status"], s["model_slug"] in slugs)
        return ctx.page(request, "suggestion_detail.html", user=user, nav="demand", s=s, prog=prog, label=label(s),
                        models=store.models(), host=suggest_host(s["url"]))

    def waiting(suggestion_id: int):
        s = store.suggestion(suggestion_id)
        if s is None:
            raise HTTPException(404, "No such suggestion")
        return s

    def added_text(s, model_name: str, reply: str) -> str:
        return (f"Hello {_line(s['requester_name'], 80)},\n\nThanks for suggesting {label(s)}! We added it as "
                f"\"{model_name}\" and will test-print it first."
                + (f" Once it passes, your {s['qty']} become a request by themselves." if s["qty"] else
                   " We'll email you when you can ask for it.")
                + (f"\n\n{reply}" if reply else "")
                + f"\n\nFollow it here: {cfg.public_url}/request/suggestions/{s['id']}\n")

    @app.post("/suggestions/{suggestion_id:int}/add-model")
    async def add_model(request: Request, suggestion_id: int, name: str = Form(""), designer: str = Form(""),
                        license: str = Form(""), reply: str = Form("")):
        user = ctx.require(request, "admin")
        s = waiting(suggestion_id)
        if s["status"] != "suggested":
            return ctx.back(f"/suggestions/{suggestion_id}", "It was already answered or cancelled.", "warn")
        name = _line(name) or label(s)
        try:
            slug = model_slug(name)
        except ValueError as exc:
            return ctx.back(f"/suggestions/{suggestion_id}", str(exc).capitalize(), "bad")
        if store.model(slug):
            return ctx.back(f"/suggestions/{suggestion_id}", f"A model called {name} is already registered: link it "
                                                             "instead, or pick another name.", "warn")
        store.add_model(slug, name, by=user["username"], url=s["url"], designer=_line(designer),
                        license=_line(license, 200),
                        notes=f"Suggested by {s['requester_name']} (suggestion #{suggestion_id})."
                              + (f" {s['description']}" if s["description"] else ""))
        reply = reply.strip()[:MAX_NOTES]
        store.link_suggestion(suggestion_id, slug, reply, user["username"])
        warn = await tell(s, "thanks for your suggestion", added_text(s, name, reply))
        return ctx.back(f"/models/{slug}/edit", f"{name} added from the suggestion. Check its license and safety "
                                                f"labels, then test-print it.{warn}", "warn" if warn else "")

    @app.post("/suggestions/{suggestion_id:int}/link")
    async def link_model(request: Request, suggestion_id: int, model: str = Form(""), reply: str = Form("")):
        user = ctx.require(request, "admin")
        s = waiting(suggestion_id)
        m = store.model(model)
        if m is None:
            raise HTTPException(400, "Pick a model")
        reply = reply.strip()[:MAX_NOTES]
        if not store.link_suggestion(suggestion_id, model, reply, user["username"]):
            return ctx.back(f"/suggestions/{suggestion_id}", "It was already answered or cancelled.", "warn")
        moved = await sugg.promote()
        warn = "" if suggestion_id in moved else await tell(s, "thanks for your suggestion",
                                                            added_text(s, m["name"], reply))
        return ctx.back(f"/suggestions/{suggestion_id}", f"Linked to {m['name']}.{warn}", "warn" if warn else "")

    @app.post("/suggestions/{suggestion_id:int}/decline")
    async def decline(request: Request, suggestion_id: int, reply: str = Form("")):
        user = ctx.require(request, "admin")
        s = waiting(suggestion_id)
        reply = reply.strip()[:MAX_NOTES]
        if not reply:
            return ctx.back(f"/suggestions/{suggestion_id}", "Say why, so they know what to do instead.", "warn")
        if not store.decline_suggestion(suggestion_id, reply, user["username"]):
            return ctx.back(f"/suggestions/{suggestion_id}", "It was already answered or cancelled.", "warn")
        text = (f"Hello {_line(s['requester_name'], 80)},\n\nThanks for suggesting {label(s)}. Sorry, we can't "
                f"make it:\n\n{reply}\n\n"
                f"See it here: {cfg.public_url}/request/suggestions/{suggestion_id}\n")
        warn = await tell(s, "about your suggestion", text)
        return ctx.back(f"/suggestions/{suggestion_id}", f"Declined.{warn}", "warn" if warn else "")

    return sugg
