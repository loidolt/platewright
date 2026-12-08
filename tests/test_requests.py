"""The request portal: requester sign-in by emailed link, asking, following, and the operator's answer."""

import dataclasses
import datetime as dt
import re

import httpx
import pytest
from fastapi.testclient import TestClient

from platewright.core.plan import Demand, DemandPlan
from platewright.core.requests import catalog, parse_request, progress
from platewright.web.app import create_app
from tests.test_phase2 import WritableBambuddy
from tests.test_web import CONFIG, lock_plate, make_store, sign_in

TODAY = dt.date.today()
DUE = (TODAY + dt.timedelta(days=14)).isoformat()


@pytest.fixture
def fake():
    return WritableBambuddy()


@pytest.fixture
def store():
    s = make_store()
    lock_plate(s)  # plate N makes Nunu, so Nunu is in the catalog
    s.add_model("kip", "Kip", status="qualified", distribution_ok="yes")  # on no plate
    s.add_model("rowan", "Rowan", status="new", distribution_ok="yes")  # not test-printed
    s.add_requester("ann@example.test", "Ann", "Kids ministry", by="chris")
    s.add_requester("bob@example.test", "Bob", by="chris")
    return s


def make_client(fake, store, tmp_path, **cfg):
    app = create_app(dataclasses.replace(CONFIG, data_dir=str(tmp_path), **{"dev": True, **cfg}),
                     transport=httpx.MockTransport(fake.handler), store=store)
    return app, TestClient(app, base_url="https://plates.example.test", follow_redirects=False)


@pytest.fixture
def app_client(fake, store, tmp_path):
    app, c = make_client(fake, store, tmp_path)
    with c:
        yield app, c


@pytest.fixture
def client(app_client):
    return app_client[1]


@pytest.fixture
def outbox(app_client):
    return app_client[0].state.mailer.sent


def link_in(mail) -> str:
    return re.search(r"https://plates\.example\.test(/request/link/\S+)", mail.text).group(1)


def requester_sign_in(client, outbox, email="ann@example.test"):
    client.post("/request/sign-in", data={"email": email})
    path = link_in(outbox[-1])
    r = client.post(path)
    assert r.status_code == 303 and r.headers["location"] == "/request"
    return r


# -- core -----------------------------------------------------------------------------------

def test_catalog_is_tested_shareable_and_on_an_active_plate(store):
    items = catalog(store.models(), store.active_plates(), {"nunu": 5})
    assert [(c.slug, c.on_hand, c.min_age) for c in items] == [("nunu", 5, 3)]


def test_parse_request():
    items, due, notes, errors = parse_request({"qty_nunu": "12", "qty_kip": "", "due": DUE, "notes": " hi "},
                                              {"nunu", "kip"}, TODAY)
    assert (items, due, notes, errors) == ({"nunu": 12}, DUE, "hi", [])
    *_, errors = parse_request({"qty_nunu": "0", "due": DUE}, {"nunu"}, TODAY)
    assert errors == ["Ask for at least one."]
    *_, errors = parse_request({"qty_nunu": "-3", "due": "2020-01-01"}, {"nunu"}, TODAY)
    assert errors == ["Quantities are whole numbers.", "The date has already passed."]
    items, *_ = parse_request({"qty_secret": "5", "qty_nunu": "1", "due": DUE}, {"nunu"}, TODAY)
    assert items == {"nunu": 1}  # only catalog models


def plan(total, delivered=0, covered=0, short=None):
    d = Demand(id=1, slug="d", name="D", due=DUE, target=0, needs={"nunu": total}, kind="order")
    short = total - delivered - covered if short is None else short
    return DemandPlan(demand=d, delivered=delivered, covered=covered, short=short, short_by_model={},
                      plates_by_model={}, plates=0, cumulative_plates=0, days=14, slots=14)


def test_progress_follows_the_demand():
    assert progress("requested", None, None, 0).stage == "waiting"
    assert progress("declined", None, None, 0).stage == "declined"
    p = progress("accepted", "open", plan(40, delivered=5, covered=13), 40)
    assert (p.stage, p.label, p.ready, p.total) == ("printing", "Being made: 18 of 40", 18, 40)
    assert progress("accepted", "open", plan(40, covered=40), 40).stage == "ready"
    assert progress("accepted", "open", plan(40, delivered=40), 40).stage == "delivered"
    assert progress("accepted", "done", None, 40).stage == "delivered"


# -- signing in -----------------------------------------------------------------------------

def test_portal_asks_for_an_email(client):
    r = client.get("/request")
    assert r.status_code == 200 and 'name="email"' in r.text
    assert "Sign In with Bambuddy" not in r.text and 'href="/demand"' not in r.text


def test_unknown_address_gets_the_same_answer_and_no_mail(client, outbox):
    r = client.post("/request/sign-in", data={"email": "nobody@example.test"})
    assert r.status_code == 200 and "If nobody@example.test is on our list" in r.text
    assert outbox == []


def test_link_signs_in_once_and_only_by_button(client, outbox, store):
    client.post("/request/sign-in", data={"email": " Ann@Example.test "})
    assert [m.to for m in outbox] == ["ann@example.test"]
    path = link_in(outbox[0])
    assert client.get(path).status_code == 200  # a mail scanner opening it
    assert client.get(path).status_code == 200  # ...doesn't use it up
    assert "platewright_requester" not in client.cookies
    r = client.post(path)
    assert r.status_code == 303 and "platewright_requester" in r.headers["set-cookie"]
    assert "Hello, Ann" in client.get("/request").text
    assert store.requester_by_email("ann@example.test")["last_signin_at"]
    client.cookies.clear()
    assert client.post(path).status_code == 410
    assert client.get(path).status_code == 410


def test_links_per_hour_are_limited(client, outbox):
    for _ in range(5):
        client.post("/request/sign-in", data={"email": "bob@example.test"})
    assert len(outbox) == 3


def test_turning_a_requester_off_signs_them_out(client, outbox, store):
    requester_sign_in(client, outbox)
    client.post("/request/sign-in", data={"email": "ann@example.test"})
    unused = link_in(outbox[-1])
    ann = store.requester_by_email("ann@example.test")
    store.update_requester(ann["id"], name="Ann", org="", active=False)
    r = client.get("/request/new")
    assert r.status_code == 303 and r.headers["location"] == "/request"
    client.cookies.clear()
    assert client.post(unused).status_code == 410
    client.post("/request/sign-in", data={"email": "ann@example.test"})
    assert len(outbox) == 2  # no new link for a requester who is off


def test_portal_off_without_mail(fake, store, tmp_path):
    _app, c = make_client(fake, store, tmp_path, dev=False)
    with c:
        assert "This page isn't open yet" in c.get("/request").text
        r = c.post("/request/sign-in", data={"email": "ann@example.test"})
        assert r.status_code == 503 and "Sign In with Bambuddy" not in r.text


def test_cross_origin_posts_are_refused(client, outbox):
    r = client.post("/request/sign-in", data={"email": "ann@example.test"}, headers={"Origin": "https://evil.test"})
    assert r.status_code == 403 and outbox == []


# -- asking and following -------------------------------------------------------------------

def test_request_flow_for_the_requester(client, outbox, store, fake):
    requester_sign_in(client, outbox)
    page = client.get("/request/new").text
    assert "Nunu" in page and "Kip" not in page and "Rowan" not in page
    r = client.post("/request/new", data={"qty_nunu": "40", "due": DUE, "notes": "For the fall festival"})
    assert r.status_code == 303
    rid = int(r.headers["location"].split("?")[0].rsplit("/", 1)[1])
    page = client.get(f"/request/{rid}").text
    assert "Waiting for a reply" in page and "For the fall festival" in page
    assert any(c.endswith("/notifications/app-message") for c in fake.calls)
    bad = client.post("/request/new", data={"qty_nunu": "x", "due": DUE})
    assert bad.status_code == 400 and "whole numbers" in bad.text
    assert client.post(f"/request/{rid}/cancel").status_code == 303
    assert store.request(rid)["status"] == "cancelled"


def test_requesters_only_see_their_own(client, outbox, store):
    bob = store.requester_by_email("bob@example.test")
    rid = store.add_request(bob["id"], due=DUE, notes="", items={"nunu": 3})
    requester_sign_in(client, outbox)
    r = client.get(f"/request/{rid}")
    assert r.status_code == 404 and "Sign In with Bambuddy" not in r.text
    assert client.post(f"/request/{rid}/cancel").status_code == 404
    assert store.request(rid)["status"] == "requested"


def test_thumbnails_only_for_catalog_models(client, outbox, store):
    store.update_model("nunu", bambuddy_file_id=50)
    store.update_model("kip", bambuddy_file_id=50)
    assert client.get("/request/thumb/nunu").status_code == 303  # signed out
    requester_sign_in(client, outbox)
    assert client.get("/request/thumb/nunu").status_code == 200
    assert client.get("/request/thumb/kip").status_code == 404


def test_requester_cookie_opens_no_operator_page(client, outbox):
    requester_sign_in(client, outbox)
    for path in ("/", "/demand", "/requests", "/settings/requesters"):
        r = client.get(path)
        assert r.status_code == 303 and r.headers["location"].startswith("/auth/login"), path


# -- the operator's answer ------------------------------------------------------------------

def test_accept_makes_an_order_and_tells_the_requester(client, outbox, store, fake):
    ann = store.requester_by_email("ann@example.test")
    rid = store.add_request(ann["id"], due=DUE, notes="Fall festival", items={"nunu": 40})
    sign_in(client, fake)
    assert "Waiting for your reply" in client.get("/demand").text
    assert "Kids ministry request #" in client.get(f"/requests/{rid}").text
    r = client.post(f"/requests/{rid}/accept", data={"qty_nunu": "30", "due": DUE, "name": "Fall festival",
                                                     "reply": "30 is what we can do."})
    assert r.status_code == 303 and r.headers["location"].startswith("/demand/fall-festival")
    d = store.demand("fall-festival")
    assert (d["kind"], d["due"], store.demand_needs("fall-festival")) == ("order", DUE, {"nunu": 30})
    assert store.request_items(rid) == {"nunu": 40}  # what was asked stays
    mail = outbox[-1]
    assert mail.to == "ann@example.test" and "Nunu: 30 (you asked for 40)" in mail.text and "30 is what we can do." in mail.text
    again = client.post(f"/requests/{rid}/accept", data={"qty_nunu": "30", "due": DUE, "name": "x"})
    assert "already answered" in again.headers["location"].replace("+", " ")
    assert store.demand("x") is None


def test_requester_sees_progress_after_acceptance(client, outbox, store, fake):
    ann = store.requester_by_email("ann@example.test")
    rid = store.add_request(ann["id"], due=DUE, notes="", items={"nunu": 10})
    store.accept_request(rid, slug="ann", name="Ann", due=DUE, items={"nunu": 10}, reply="", by="chris")
    store.add_ledger(TODAY.isoformat(), "adjust", "nunu", 4, notes="made before")
    requester_sign_in(client, outbox)
    page = client.get(f"/request/{rid}").text
    assert "Being made: 4 of 10" in page and "4 of 10 done so far" in page


def test_decline_needs_a_reason(client, outbox, store, fake):
    bob = store.requester_by_email("bob@example.test")
    rid = store.add_request(bob["id"], due=DUE, notes="", items={"nunu": 3})
    sign_in(client, fake)
    client.post(f"/requests/{rid}/decline", data={"reply": " "})
    assert store.request(rid)["status"] == "requested"
    client.post(f"/requests/{rid}/decline", data={"reply": "We're out of filament until March."})
    assert store.request(rid)["status"] == "declined"
    assert outbox[-1].to == "bob@example.test" and "until March" in outbox[-1].text


def test_waiting_requests_count_on_the_badge(app_client, store):
    app, _c = app_client
    ann = store.requester_by_email("ann@example.test")
    before = app.state.badge.count()
    rid = store.add_request(ann["id"], due=DUE, notes="", items={"nunu": 3})
    assert app.state.badge.count() == before + 1
    store.decline_request(rid, "no", "chris")
    assert app.state.badge.count() == before


def test_admin_adds_and_turns_off_requesters(client, store, fake):
    sign_in(client, fake)
    r = client.post("/settings/requesters", data={"email": "Cy@Example.test", "name": "Cy", "org": "Youth"})
    assert r.status_code == 303
    cy = store.requester_by_email("cy@example.test")
    assert (cy["name"], cy["org"], cy["active"]) == ("Cy", "Youth", 1)
    dup = client.post("/settings/requesters", data={"email": "cy@example.test", "name": "Cy"})
    assert "already on the list" in dup.headers["location"].replace("+", " ")
    client.post(f"/settings/requesters/{cy['id']}", data={"name": "Cy", "org": "Youth"})
    assert store.requester(cy["id"])["active"] == 0
    assert "cy@example.test" in client.get("/settings/requesters").text


def test_page_name_welcome_and_contact(client, outbox, store, fake):
    sign_in(client, fake)
    assert 'action="/settings/requesters/page"' in client.get("/settings/requesters").text
    r = client.post("/settings/requesters/page", data={"portal_title": "Toy Requests",
                                                       "portal_intro": "Ask us for toys for your class.",
                                                       "portal_contact": "Chris, 555-0100"})
    assert r.status_code == 303
    page = client.get("/request").text
    assert "Toy Requests" in page and "Ask us for toys for your class." in page and "Not added yet? Ask Chris, 555-0100" in page
    client.post("/request/sign-in", data={"email": "ann@example.test"})
    mail = outbox[-1]
    assert (mail.sender, mail.subject) == ("Toy Requests", "Toy Requests: your sign-in link")
    assert mail.text.rstrip().endswith("Toy Requests\nQuestions? Chris, 555-0100")


def test_rep_pages_speak_plainly(client, outbox, store):
    store.add_ledger(TODAY.isoformat(), "adjust", "nunu", 7)
    requester_sign_in(client, outbox)
    page = client.get("/request/new").text
    assert "on hand" not in page and "Small parts" not in page and "Ages 3+" in page
    assert 'data-total' in page and "When do you need them?" in page
    r = client.post("/request/new", data={"qty_nunu": "12", "due": DUE})
    rid = int(r.headers["location"].split("?")[0].rsplit("/", 1)[1])
    page = client.get(f"/request/{rid}").text
    assert "12 Nunu" in page and "Cancel this request" in page and "Request #" not in page
    assert "12 Nunu" in client.get("/request").text


def test_rep_sees_what_we_will_make(client, outbox, store, fake):
    ann = store.requester_by_email("ann@example.test")
    rid = store.add_request(ann["id"], due=DUE, notes="", items={"nunu": 40})
    sign_in(client, fake)
    client.post(f"/requests/{rid}/accept", data={"qty_nunu": "30", "due": DUE, "name": "Fall festival", "reply": ""})
    requester_sign_in(client, outbox)
    for page in (client.get("/request").text, client.get(f"/request/{rid}").text):
        assert "30 Nunu" in page and "40 Nunu" not in page
