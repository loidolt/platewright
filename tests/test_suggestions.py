"""Model suggestions: a requester links a model that isn't in the catalog; it becomes a request once ready."""

import datetime as dt
import hashlib
import io

from platewright.core.plates import check_plate
from platewright.core.requests import parse_suggestion, suggest_host, suggestion_progress
from platewright.core.threemf import read_sliced
from tests.test_requests import (DUE, app_client, client, fake, outbox, requester_sign_in,  # noqa: F401
                                 store)
from tests.test_web import sign_in
from tests.threemf_factory import sliced_3mf

TODAY = dt.date.today()
KRIN = "https://makerworld.com/en/models/3626238-zookis-krin-green-fox-93"


def make_ready(store, slug="krin", name="Krin"):
    """Test print passed, may be handed out, and on an active plate: in the catalog."""
    store.qualify(slug, "pass", by="chris")
    store.update_model(slug, distribution_ok="yes")
    data = sliced_3mf(objects=(name,) * 4)
    s = read_sliced(io.BytesIO(data))
    store.register_plate("K", check_plate(s, store.core_models(), store.settings()),
                         sha256=hashlib.sha256(data).hexdigest(), printer_model=s.printer_model, by="chris")


def suggest(client, **data):
    return client.post("/request/suggest", data={"url": KRIN, **data})


def sid_of(r) -> int:
    return int(r.headers["location"].split("?")[0].rsplit("/", 1)[1])


# -- core -----------------------------------------------------------------------------------

def test_only_model_sites_are_accepted():
    assert suggest_host(KRIN) == "makerworld.com"
    assert suggest_host("https://www.printables.com/model/1") == "printables.com"
    assert suggest_host("http://thingiverse.com/thing:1") == "thingiverse.com"
    for bad in ("https://makerworld.com.evil.test/x", "https://evil.test/?makerworld.com", "javascript:alert(1)",
                "ftp://makerworld.com/x", "https://user:pw@makerworld.com/x", ""):
        assert suggest_host(bad) is None, bad


def test_parse_suggestion():
    fields, errors = parse_suggestion({"url": KRIN, "title": " Fox ", "qty": "50", "due": DUE}, TODAY)
    assert errors == [] and (fields["title"], fields["qty"], fields["due"]) == ("Fox", 50, DUE)
    fields, errors = parse_suggestion({"url": KRIN}, TODAY)
    assert errors == [] and (fields["qty"], fields["due"]) == (0, None)
    _, errors = parse_suggestion({"url": KRIN, "qty": "5"}, TODAY)
    assert errors == ["Say by when you need them."]
    _, errors = parse_suggestion({"url": "https://example.test/fox"}, TODAY)
    assert "MakerWorld, Printables or Thingiverse" in errors[0]


def test_suggestion_progress_follows_the_model():
    assert suggestion_progress("suggested", None, False).label == "Waiting for a reply"
    assert suggestion_progress("added", "new", False).label == "Being tested"
    assert suggestion_progress("added", "failed-test", False).label == "Test print failed"
    assert suggestion_progress("added", "qualified", False).label == "Getting ready"
    assert suggestion_progress("added", "qualified", True).label == "Available"
    assert suggestion_progress("requested", "qualified", True).label == "Now a request"


# -- the whole way --------------------------------------------------------------------------

def test_suggestion_to_request(client, outbox, store, fake):
    requester_sign_in(client, outbox)
    assert "Suggest something new" in client.get("/request/new").text
    r = suggest(client, title="Green fox", description="For the zoo theme", qty="50", due=DUE)
    assert r.status_code == 303
    sid = sid_of(r)
    s = store.suggestion(sid)
    assert (s["status"], s["mw_title"], s["mw_designer"], s["qty"]) == \
        ("suggested", "Zookis - Krin (green fox) #93", "enr", 50)
    assert "Waiting for a reply" in client.get(f"/request/suggestions/{sid}").text
    assert "Green fox" in client.get("/request").text

    sign_in(client, fake)  # the operator, in the same browser for brevity
    assert "Suggestion · Green fox" in client.get("/demand").text
    page = client.get(f"/suggestions/{sid}").text
    assert "Zookis - Krin (green fox) #93" in page and 'rel="noopener noreferrer"' in page
    r = client.post(f"/suggestions/{sid}/add-model", data={"name": "Krin", "designer": "enr",
                                                           "license": "Standard Digital File License"})
    assert r.status_code == 303 and r.headers["location"].startswith("/models/krin/edit")
    m = store.model("krin")
    assert (m["status"], m["distribution_ok"], m["url"]) == ("new", "unknown", KRIN)
    assert store.suggestion(sid)["status"] == "added"
    assert outbox[-1].subject == "Requests: thanks for your suggestion" and "become a request by themselves" in outbox[-1].text
    assert "Being tested" in client.get(f"/request/suggestions/{sid}").text

    make_ready(store)
    page = client.get(f"/request/suggestions/{sid}").text  # a page load moves it on
    s = store.suggestion(sid)
    assert s["status"] == "requested" and f'href="/request/{s["request_id"]}"' in page
    q = store.request(s["request_id"])
    assert (q["status"], q["due"], store.request_items(q["id"])) == ("requested", DUE, {"krin": 50})
    assert outbox[-1].subject == "Requests: Krin is ready" and f"/request/{q['id']}" in outbox[-1].text
    sent = len(outbox)
    client.get(f"/request/suggestions/{sid}")
    assert len(outbox) == sent  # announced once


def test_suggestion_without_quantity_becomes_available(client, outbox, store, fake):
    requester_sign_in(client, outbox)
    sid = sid_of(suggest(client))
    store.add_model("krin", "Krin", status="new")
    sign_in(client, fake)
    client.post(f"/suggestions/{sid}/link", data={"model": "krin"})
    assert store.suggestion(sid)["status"] == "added"
    make_ready(store)
    client.get("/requests")  # the operator's page runs the same step as each sync pass
    assert store.suggestion(sid)["status"] == "available"
    assert store.requests(requester_id=store.suggestion(sid)["requester_id"]) == []
    assert outbox[-1].subject == "Requests: Krin is ready" and "/request/new" in outbox[-1].text


def test_linking_a_model_already_in_the_catalog_moves_on_at_once(client, outbox, store, fake):
    requester_sign_in(client, outbox)
    sid = sid_of(suggest(client, qty="8", due=DUE))
    sign_in(client, fake)
    client.post(f"/suggestions/{sid}/link", data={"model": "nunu"})  # Nunu is in the catalog
    s = store.suggestion(sid)
    assert s["status"] == "requested" and store.request_items(s["request_id"]) == {"nunu": 8}
    assert outbox[-1].subject == "Requests: Nunu is ready" and f"/request/{s['request_id']}" in outbox[-1].text


def test_decline_and_cancel(client, outbox, store, fake):
    requester_sign_in(client, outbox)
    a = sid_of(suggest(client))
    b = sid_of(suggest(client))
    assert client.post(f"/request/suggestions/{a}/cancel").status_code == 303
    assert store.suggestion(a)["status"] == "cancelled"
    sign_in(client, fake)
    client.post(f"/suggestions/{b}/decline", data={"reply": ""})
    assert store.suggestion(b)["status"] == "suggested"
    client.post(f"/suggestions/{b}/decline", data={"reply": "Its license doesn't allow giving prints away."})
    assert store.suggestion(b)["status"] == "declined" and "license" in outbox[-1].text


def test_bad_links_and_limits(client, outbox, store):
    requester_sign_in(client, outbox)
    r = suggest(client, url="https://evil.test/fox")
    assert r.status_code == 400 and store.suggestions() == []
    for _ in range(10):
        suggest(client)
    r = suggest(client)
    assert r.status_code == 400 and "wait for a reply" in r.text
    assert len(store.suggestions()) == 10


def test_requesters_only_see_their_own_suggestions(client, outbox, store):
    bob = store.requester_by_email("bob@example.test")
    sid = store.add_suggestion(bob["id"], url=KRIN, title="", description="", qty=0, due=None)
    requester_sign_in(client, outbox)
    assert client.get(f"/request/suggestions/{sid}").status_code == 404
    assert client.post(f"/request/suggestions/{sid}/cancel").status_code == 404


def test_operator_actions_need_admin(client, outbox, store, fake):
    ann = store.requester_by_email("ann@example.test")
    sid = store.add_suggestion(ann["id"], url=KRIN, title="", description="", qty=0, due=None)
    requester_sign_in(client, outbox)
    r = client.post(f"/suggestions/{sid}/add-model", data={"name": "Krin"})
    assert r.status_code == 303 and r.headers["location"].startswith("/auth/login")
    assert store.model("krin") is None


def test_suggestions_count_on_the_badge(app_client, store):
    app, _c = app_client
    before = app.state.badge.count()
    ann = store.requester_by_email("ann@example.test")
    store.add_suggestion(ann["id"], url=KRIN, title="", description="", qty=0, due=None)
    assert app.state.badge.count() == before + 1
