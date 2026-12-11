"""Request-shape tests for the real HTTP clients (no network: httpx.MockTransport)."""
import json

import httpx
import pytest

from outbound.clients.apollo import ApolloClient, normalize_domain
from outbound.clients.http import ApiError
from outbound.clients.instantly import InstantlyClient, strip_quoted, text_to_html
from outbound.clients.linkedin import ApifySignals


def recorder(handler):
    calls = []

    def h(req: httpx.Request):
        calls.append(req)
        return handler(req)
    return calls, httpx.MockTransport(h)


def test_normalize_domain():
    assert normalize_domain("https://www.Acme.com/about?x=1") == "acme.com"
    assert normalize_domain(None) is None


def test_apollo_org_search_and_people_fallback():
    def handler(req):
        if req.url.path.endswith("/mixed_companies/search"):
            return httpx.Response(200, json={"organizations": [{"id": "o1", "name": "Acme", "primary_domain": "acme.com"}],
                                             "accounts": [{"id": "a1", "organization_id": "o2", "website_url": "http://www.beta.io"}]})
        if req.url.path.endswith("/mixed_people/api_search"):
            return httpx.Response(404, json={"error": "not found"})
        if req.url.path.endswith("/mixed_people/search"):
            return httpx.Response(200, json={"people": [{"id": "p1", "first_name": "Ann", "title": "CTO"}]})
        if req.url.path.endswith("/people/match"):
            return httpx.Response(200, json={"person": {"id": "p1", "email": "Ann@Acme.com", "email_status": "verified",
                                                        "time_zone": "America/Chicago"}})
        return httpx.Response(500)
    calls, t = recorder(handler)
    c = ApolloClient("KEY", transport=t, sleep=lambda s: None)
    orgs = c.search_organizations({"organization_num_employees_ranges": ["21,50"]}, page=3)
    assert [o["domain"] for o in orgs] == ["acme.com", "beta.io"]
    assert orgs[1]["apollo_id"] == "o2"
    body = json.loads(calls[0].content)
    assert body["page"] == 3 and body["organization_num_employees_ranges"] == ["21,50"]
    assert calls[0].headers["x-api-key"] == "KEY"
    people = c.search_people("acme.com", {"person_titles": ["CTO"]})
    assert people[0]["apollo_id"] == "p1"
    assert c.people_search_path == "/mixed_people/search"  # fell back after 404
    assert json.loads(calls[-1].content)["q_organization_domains_list"] == ["acme.com"]
    p = c.enrich_person("p1")
    assert p["email"] == "ann@acme.com" and p["email_status"] == "verified" and p["time_zone"] == "America/Chicago"
    assert json.loads(calls[-1].content)["reveal_personal_emails"] is False


def test_retry_on_429_then_success():
    n = {"i": 0}

    def handler(req):
        n["i"] += 1
        return httpx.Response(429, headers={"retry-after": "0"}) if n["i"] < 3 else httpx.Response(200, json={"ok": 1})
    _, t = recorder(handler)
    c = ApolloClient("K", transport=t, sleep=lambda s: None)
    assert c.health() == {"ok": 1} and n["i"] == 3


def test_4xx_raises_with_body():
    _, t = recorder(lambda r: httpx.Response(422, json={"error": "bad filter"}))
    c = ApolloClient("K", transport=t, sleep=lambda s: None)
    with pytest.raises(ApiError) as e:
        c.search_organizations({})
    assert e.value.status == 422 and "bad filter" in str(e.value)


def test_instantly_shapes():
    def handler(req):
        p = req.url.path
        if p.endswith("/leads"):
            return httpx.Response(200, json={"id": "L1"})
        if p.endswith("/campaigns/analytics"):
            return httpx.Response(200, json=[{"campaign_id": "C1", "leads_count": 50, "contacted_count": 20,
                                              "emails_sent_count": 100, "bounced_count": 2, "reply_count": 3}])
        if p.endswith("/emails") and req.method == "GET":
            return httpx.Response(200, json={"items": [
                {"id": "e2", "timestamp_email": "2026-12-02T10:00:00Z", "from_address_email": "Bob@x.com",
                 "subject": "Re: hi", "body": {"html": "<p>Sounds good</p><p>On Tue, Alex wrote:</p><p>&gt; old</p>"},
                 "eaccount": "alex@try.com"},
                {"id": "e1", "timestamp_email": "2026-12-01T10:00:00Z", "from_address_email": "alex@try.com",
                 "subject": "hi", "body": {"text": "Hello Bob"}, "eaccount": "alex@try.com"}]})
        return httpx.Response(200, json={"ok": True})
    calls, t = recorder(handler)
    c = InstantlyClient("TOKEN", transport=t, sleep=lambda s: None)
    c.add_lead("C1", email="bob@x.com", first_name="Bob", last_name=None, company_name="X", website="x.com",
               personalization="hi", custom_variables={"subject_line": "s", "email_step_1": "b"})
    b = json.loads(calls[-1].content)
    assert calls[-1].headers["authorization"] == "Bearer TOKEN"
    assert b["campaign"] == "C1" and b["skip_if_in_workspace"] is True and "last_name" not in b
    assert b["custom_variables"]["email_step_1"] == "b"
    a = c.campaign_analytics("C1", "2026-11-29", "2026-12-02")
    assert a["sent"] == 100 and a["leads"] - a["contacted"] == 30
    assert calls[-1].url.params["id"] == "C1" and calls[-1].url.params["start_date"] == "2026-11-29"
    th = c.list_emails("bob@x.com", "C1")
    assert [m["id"] for m in th] == ["e1", "e2"]  # sorted oldest first
    assert th[1]["direction"] == "inbound" and th[1]["text"] == "Sounds good"
    c.reply(reply_to_uuid="e2", eaccount="alex@try.com", subject="Re: hi", text="Line one\n\nLine two")
    rb = json.loads(calls[-1].content)
    assert calls[-1].url.path.endswith("/emails/reply")
    assert rb["reply_to_uuid"] == "e2" and rb["body"]["html"] == "Line one<br><br>Line two"
    c.block("Bob@X.com")
    assert calls[-1].url.path.endswith("/block-lists-entries") and json.loads(calls[-1].content) == {"bl_value": "bob@x.com"}
    c.pause_campaign("C1")
    assert calls[-1].url.path.endswith("/campaigns/C1/pause") and calls[-1].method == "POST"


def test_strip_quoted_and_html():
    assert strip_quoted("Yes please.\n\nOn Mon, Dec 1, 2026 at 9:00 AM Alex <a@b.com> wrote:\n> hi") == "Yes please."
    assert text_to_html("a & b\n\nc") == "a &amp; b<br><br>c"


def test_apify_normalizes_various_shapes():
    def handler(req):
        if "profile" in req.url.path:
            return httpx.Response(200, json=[{"headline": "VP Growth", "summary": "I build teams",
                                              "posts": [{"commentary": "Hiring 3 SDRs", "postedAt": "2026-11-01"}]}])
        return httpx.Response(200, json=[])
    _, t = recorder(handler)
    s = ApifySignals("tok", "me~profile", "", lambda w, u: {"profileUrls": [u]}, transport=t)
    out = s.fetch("https://linkedin.com/in/x")
    assert out["headline"] == "VP Growth" and out["about"] == "I build teams"
    assert out["recent_posts"][0]["text"] == "Hiring 3 SDRs"


def test_zoho_send_and_inbox():
    from outbound.clients.zoho import ZohoMailClient
    seen = []

    def handler(req):
        seen.append(req)
        p = req.url.path
        if p == "/oauth/v2/token":
            return httpx.Response(200, json={"access_token": "AT", "expires_in": 3600})
        assert req.headers["authorization"] == "Zoho-oauthtoken AT"
        if p == "/api/accounts":
            return httpx.Response(200, json={"data": [{"accountId": 111, "primaryEmailAddress": "me@x.com"}]})
        if p == "/api/accounts/111/folders":
            return httpx.Response(200, json={"data": [{"folderId": 5, "folderType": "Inbox"}, {"folderId": 6, "folderType": "Sent"}]})
        if p == "/api/accounts/111/messages" and req.method == "POST":
            return httpx.Response(200, json={"data": {"messageId": "m1"}})
        if p == "/api/accounts/111/messages/view":
            assert req.url.params["folderId"] == "5"
            return httpx.Response(200, json={"data": [{"messageId": 9, "folderId": 5, "fromAddress": "Ann@Acme.com",
                                                        "subject": "Re: hi", "receivedTime": "1700000000000"}]})
        if p == "/api/accounts/111/folders/5/messages/9/content":
            return httpx.Response(200, json={"data": {"content": "<p>Sounds good</p><p>On Mon, Bob wrote:</p><p>old</p>"}})
        return httpx.Response(500)

    calls, t = recorder(handler)
    z = ZohoMailClient(client_id="c", client_secret="s", refresh_token="r", from_email="me@x.com", transport=t)
    r = z.send(to="you@y.com", subject="Hello", text="Line one\n\nLine two")
    assert r["message_id"] == "m1"
    send = next(c for c in calls if c.method == "POST" and c.url.path.endswith("/messages"))
    body = json.loads(send.content)
    assert body["fromAddress"] == "me@x.com" and body["toAddress"] == "you@y.com" and body["mailFormat"] == "html"
    inbox = z.list_inbox()
    assert inbox[0]["from"] == "ann@acme.com" and inbox[0]["id"] == "9"
    assert z.get_text("5", "9") == "Sounds good"
    assert sum(1 for c in calls if c.url.path == "/oauth/v2/token") == 1  # token cached
