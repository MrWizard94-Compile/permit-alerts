"""Exclusive-seat zones + pest fulfilment. Fixture data only: no network, no real charges."""
import datetime as dt
import json
from pathlib import Path

import pytest

from permit_bot import db, pipeline, pest_fulfil, zones
from permit_bot.models import Permit
from permit_bot.stripe_billing import apply_event

FIX = Path(__file__).parent / "fixtures"


def chi(num, area, valuation=500_000):
    return Permit(source="chicago", city="Chicago", permit_number=num, address=f"{num} W TEST ST, Chicago, IL",
                  valuation=valuation, contact=None, event_date="2026-12-08", date_kind="Issued",
                  raw={"community_area": area, "permit_": num})


def bos(num, lat, lon, label="Boston"):
    return Permit(source="boston", city="Boston", permit_number=num, address=f"{num} TEST ST, Boston, MA",
                  valuation=400_000, contact=None, event_date="2026-12-08", date_kind="Issued",
                  raw={"y_latitude": str(lat), "x_longitude": str(lon), "city": label, "permitnumber": num})


def store(conn, p, fit):
    db.save_analyzed(conn, p, qualifies=True, scope="scope", fit=fit, analyzed_by="rules")


def client(conn, name, trades, plan="standard", zone=None, city="chicago"):
    return db.add_client(conn, name=name, email=f"{name}@example.com", cities=city, trades=trades,
                         min_valuation=50_000, channel="email", status="active", plan=plan, zone=zone)


def run_dry(conn, settings, tmp_path):
    sent = []
    summary = pipeline.run(conn, settings, mode="dry-run", out=sent.append, fetcher=lambda *a, **k: ([], 0))
    return "\n".join(sent), summary


# ------------------------------------------------------------------ zone lookup
def test_chicago_zone_from_community_area_field():
    assert zones.zone_of_permit(chi("A", "6")) == "chinorth"          # Lake View
    assert zones.zone_of_permit(chi("B", "32")) == "chicentralwest"   # Loop
    assert zones.zone_of_permit(chi("C", "67")) == "chisouth"
    assert zones.zone_of_permit(chi("D", "53")) == "chifarsouth"


def test_chicago_zone_falls_back_to_coordinates():
    p = chi("E", None)
    p.raw = {"latitude": "41.96454159095648", "longitude": "-87.65676255095977"}   # 4531 N Broadway, area 3
    assert zones.zone_of_permit(p) == "chinorth"
    q = chi("F", None)
    q.raw = {}
    assert zones.zone_of_permit(q) is None


def test_boston_zone_from_coordinates_beats_vague_label():
    # a point in the Back Bay / downtown area; label "Boston" alone is too vague
    p = bos("G", 42.3503, -71.0810)
    assert zones.zone_of_permit(p) == "boscentral"
    d = bos("H", 42.2965, -71.0590)     # Dorchester
    assert zones.zone_of_permit(d) == "bosdorroxmat"
    w = bos("I", 42.2790, -71.1620)     # West Roxbury
    assert zones.zone_of_permit(w) == "boswestsouth"


def test_other_cities_have_no_zones():
    p = Permit(source="nyc", city="New York City", permit_number="X", address=None, valuation=1, contact=None,
               event_date=None, date_kind="Filed", raw={})
    assert zones.zone_of_permit(p) is None


# ------------------------------------------------------------------ billing sync captures plan + zone
def checkout_event(eid, link, meta, fields, sub="sub_x", email="buyer@example.com"):
    cf = []
    for k, v in fields.items():
        cf.append({"key": k, "type": "dropdown" if k != "servicearea" else "text",
                   ("dropdown" if k != "servicearea" else "text"): {"value": v}})
    return {"id": eid, "type": "checkout.session.completed", "created": 1796820000,
            "data": {"object": {"id": "cs_" + eid, "mode": "subscription", "payment_status": "paid",
                                "payment_link": link, "metadata": meta, "custom_fields": cf,
                                "customer": "cus_" + eid, "subscription": sub,
                                "customer_details": {"email": email, "name": "Buyer Co"}}}}


SEAT = "plink_1UkizBLerQPRZ0MUrF3yX3Xy"
PEST = "plink_1UkiymLerQPRZ0MUXUZP9NVh"
STD = "plink_1UjxCtLerQPRZ0MUjzqjxS8E"


def test_seat_checkout_stores_zone(conn):
    a = apply_event(conn, checkout_event("e1", SEAT, {"app": "permit-alerts", "plan": "exclusive-seat"},
                                         {"city": "chicago", "trade": "roofing", "zone": "chinorth"}))
    row = conn.execute("SELECT * FROM clients").fetchone()
    assert "created" in a and row["plan"] == "exclusive_seat" and row["zone"] == "chinorth" and row["status"] == "active"


def test_seat_checkout_city_zone_mismatch_is_paused(conn):
    apply_event(conn, checkout_event("e2", SEAT, {"plan": "exclusive-seat"},
                                     {"city": "boston", "trade": "roofing", "zone": "chinorth"}))
    row = conn.execute("SELECT * FROM clients").fetchone()
    assert row["status"] == "paused" and "not in the chosen city" in row["notes"]


def test_second_buyer_of_same_seat_is_paused_for_refund(conn):
    apply_event(conn, checkout_event("e3", SEAT, {"plan": "exclusive-seat"},
                                     {"city": "chicago", "trade": "roofing", "zone": "chinorth"}, sub="sub_a"))
    apply_event(conn, checkout_event("e4", SEAT, {"plan": "exclusive-seat"},
                                     {"city": "chicago", "trade": "roofing", "zone": "chinorth"}, sub="sub_b"))
    rows = conn.execute("SELECT status, notes FROM clients ORDER BY id").fetchall()
    assert rows[0]["status"] == "active"
    assert rows[1]["status"] == "paused" and "SEAT TAKEN" in rows[1]["notes"]
    # same zone, different trade is fine
    apply_event(conn, checkout_event("e5", SEAT, {"plan": "exclusive-seat"},
                                     {"city": "chicago", "trade": "hvac", "zone": "chinorth"}, sub="sub_c"))
    assert conn.execute("SELECT status FROM clients ORDER BY id DESC").fetchone()["status"] == "active"


def test_standard_checkout_unchanged(conn):
    apply_event(conn, checkout_event("e6", STD, {"app": "permit-alerts"}, {"city": "chicago", "trade": "hvac"}))
    row = conn.execute("SELECT * FROM clients").fetchone()
    assert row["plan"] == "standard" and row["zone"] is None and row["status"] == "active"


def test_pest_checkout_goes_to_pest_table_not_clients(conn):
    a = apply_event(conn, checkout_event("e7", PEST, {"app": "pest-alerts"}, {"city": "boston", "servicearea": "02127"}))
    assert a.startswith("pest: created subscriber")
    assert conn.execute("SELECT COUNT(*) FROM clients").fetchone()[0] == 0
    s = conn.execute("SELECT * FROM pest_subscribers").fetchone()
    assert s["city"] == "boston" and s["service_area"] == "02127" and s["status"] == "active"


def test_pest_cancellation_pauses_pest_subscriber(conn):
    apply_event(conn, checkout_event("e8", PEST, {"app": "pest-alerts"}, {"city": "chicago"}, sub="sub_p"))
    a = apply_event(conn, {"id": "e9", "type": "customer.subscription.deleted", "created": 1796820100,
                           "data": {"object": {"id": "sub_p", "customer": "cus_e8", "status": "canceled"}}})
    assert a == "pest: paused subscriber 1"
    assert conn.execute("SELECT status FROM pest_subscribers").fetchone()["status"] == "paused"


# ------------------------------------------------------------------ pipeline zone rules
def setup_permits(conn):
    store(conn, chi("N1", "6"), {"roofing": "roof"})        # north
    store(conn, chi("N2", "7"), {"roofing": "roof"})        # north
    store(conn, chi("L1", "32"), {"roofing": "roof"})       # loop/central
    store(conn, chi("S1", "67"), {"roofing": "roof", "hvac": "hvac"})  # south, fits both trades
    store(conn, chi("U1", None), {"roofing": "roof"})       # can't be placed


def delivered_numbers(text):
    return {n for n in ("N1", "N2", "L1", "S1", "U1") if f"{n} " in text or f"{n}|" in text or f" {n}\n" in text or n in text}


def test_seat_holder_gets_only_their_zone(conn, settings, tmp_path):
    setup_permits(conn)
    client(conn, "seatnorth", "roofing", plan="exclusive_seat", zone="chinorth")
    text, summary = run_dry(conn, settings, tmp_path)
    got = delivered_numbers(text)
    assert {"N1", "N2"} <= got
    assert not ({"L1", "S1", "U1"} & got), text


def test_standard_client_loses_zones_held_by_a_seat(conn, settings, tmp_path):
    setup_permits(conn)
    client(conn, "seatroof", "roofing", plan="exclusive_seat", zone="chinorth")
    client(conn, "stdroof", "roofing")
    text, summary = run_dry(conn, settings, tmp_path)
    std = text.split("client 2 ")[-1] if "client 2 " in text else text
    # the standard roofer must not see the north-side permits
    blocks = text.split("DRY-RUN: would send to")
    std_block = next(b for b in blocks if "client 2 " in b)
    assert "N1" not in std_block and "N2" not in std_block
    assert "L1" in std_block and "S1" in std_block
    assert "U1" not in std_block          # unplaceable + a roofing seat exists in Chicago -> held back


def test_standard_client_other_trade_keeps_permit_in_seated_zone(conn, settings, tmp_path):
    setup_permits(conn)
    client(conn, "seatroof", "roofing", plan="exclusive_seat", zone="chisouth")
    client(conn, "stdboth", "roofing,hvac")
    text, _ = run_dry(conn, settings, tmp_path)
    blocks = text.split("DRY-RUN: would send to")
    std_block = next(b for b in blocks if "client 2 " in b)
    assert "S1" in std_block              # S1 also fits hvac, which has no seat in chisouth
    seat_block = next(b for b in blocks if "client 1 " in b)
    assert "S1" in seat_block


def test_no_seats_means_no_change(conn, settings, tmp_path):
    setup_permits(conn)
    client(conn, "std", "roofing")
    text, summary = run_dry(conn, settings, tmp_path)
    for n in ("N1", "N2", "L1", "S1", "U1"):
        assert n in text
    assert "zone_filter" not in summary


# ------------------------------------------------------------------ pest fulfilment
def fake_fetch_factory(records):
    def fetch(city, since, **kw):
        return [r for r in records[city] if r["inspection_date"] >= since.isoformat()]
    return fetch


def rec(city, key, date, name="BIZ"):
    return {"city": city.title(), "business": name, "facility_type": "Grocery Store", "address": "1 MAIN ST",
            "zip": "60600", "inspection_date": date, "inspection_type": "Canvass", "result": "Fail",
            "license_inspection": "", "pest_note": "OBSERVED MOUSE DROPPINGS", "record_key": f"{city}:{key}:{date}",
            "source": "src"}


def add_sub(conn, city="chicago", subscribed="2026-12-09T15:00:00+00:00", sub="sub_1"):
    conn.execute("""INSERT INTO pest_subscribers (name,email,city,status,stripe_subscription_id,subscribed_at,updated_at)
                    VALUES ('Pest Co',?,?,'active',?,?,'x')""", (f"{sub}@example.com", city, sub, subscribed))
    conn.commit()


def test_first_digest_built_once_and_due_within_one_business_day(conn, tmp_path):
    add_sub(conn)
    recs = {"chicago": [rec("chicago", "1", "2026-12-08"), rec("chicago", "2", "2026-12-01")], "boston": []}
    now = dt.datetime(2026, 12, 9, 18, 0, tzinfo=dt.timezone.utc)      # Wednesday
    s = pest_fulfil.build(conn, now=now, outdir=tmp_path, fetch=fake_fetch_factory(recs), out=lambda *_: None)
    # first digest covers the last 7 days only: the Dec 1 record is outside the window
    assert len(s["drafts"]) == 1 and s["drafts"][0]["kind"] == "first" and s["drafts"][0]["rows"] == 1
    due = pest_fulfil.first_digest_due("2026-12-09T15:00:00+00:00")
    assert due.date() == dt.date(2026, 12, 10)                          # next business day
    # Friday signup -> Monday
    assert pest_fulfil.first_digest_due("2026-12-11T15:00:00+00:00").date() == dt.date(2026, 12, 14)
    again = pest_fulfil.build(conn, now=now, outdir=tmp_path, fetch=fake_fetch_factory(recs), out=lambda *_: None)
    assert again["drafts"] == []                                       # no duplicate first digest
    files = sorted(p.name for p in tmp_path.iterdir())
    assert any(f.endswith(".csv") for f in files) and any(f.endswith(".md") for f in files)


def test_weekly_only_on_monday_and_skips_records_already_sent(conn, tmp_path):
    add_sub(conn)
    recs = {"chicago": [rec("chicago", "1", "2026-12-08")], "boston": []}
    wed = dt.datetime(2026, 12, 9, 18, 0, tzinfo=dt.timezone.utc)
    pest_fulfil.build(conn, now=wed, fetch=fake_fetch_factory(recs), out=lambda *_: None)
    conn.execute("UPDATE pest_outbox SET status='sent'")   # reviewer approved + sent the first draft
    conn.commit()
    thu = wed + dt.timedelta(days=1)
    assert pest_fulfil.build(conn, now=thu, fetch=fake_fetch_factory(recs), out=lambda *_: None)["drafts"] == []
    mon = dt.datetime(2026, 12, 14, 13, 0, tzinfo=dt.timezone.utc)
    # nothing new -> no weekly draft
    assert pest_fulfil.build(conn, now=mon, fetch=fake_fetch_factory(recs), out=lambda *_: None)["drafts"] == []
    recs["chicago"].append(rec("chicago", "9", "2026-12-11", "NEW BIZ"))
    s = pest_fulfil.build(conn, now=mon, fetch=fake_fetch_factory(recs), out=lambda *_: None)
    assert len(s["drafts"]) == 1 and s["drafts"][0]["kind"] == "weekly" and s["drafts"][0]["rows"] == 1
    body = conn.execute("SELECT body_text FROM pest_outbox ORDER BY id DESC").fetchone()[0]
    assert "NEW BIZ" in body and "unsubscribe" in body and "AI" in body


def test_boston_subscriber_only_gets_boston(conn):
    add_sub(conn, city="boston")
    recs = {"chicago": [rec("chicago", "1", "2026-12-08")], "boston": [rec("boston", "5", "2026-12-05")]}
    s = pest_fulfil.build(conn, now=dt.datetime(2026, 12, 9, 18, 0, tzinfo=dt.timezone.utc),
                          fetch=fake_fetch_factory(recs), out=lambda *_: None)
    assert s["drafts"][0]["rows"] == 1
    body = conn.execute("SELECT body_text FROM pest_outbox").fetchone()[0]
    assert "Boston" in body and "Chicago" not in body


# ------------------------------------------------------------------ automatic pest delivery
WED = dt.datetime(2026, 12, 9, 12, 5, tzinfo=dt.timezone.utc)


class Sent:
    def __init__(self, fail_first=False):
        self.calls, self.fail_first = [], fail_first

    def __call__(self, settings, to, subject, text, html_body, **kw):
        if self.fail_first and not self.calls:
            self.calls.append("failed")
            raise RuntimeError("Resend returned HTTP 500")
        self.calls.append({"to": to, "subject": subject, "text": text, "kw": kw})


def test_no_pest_subscribers_means_no_network_call_and_no_email(conn, settings):
    def boom(*a, **k):
        raise AssertionError("must not touch city data or email")
    out = pest_fulfil.run_all(conn, settings, now=WED, fetch=boom, send=boom, out=lambda *_: None)
    assert out == {"build": None, "send": None, "errors": []}


def test_paid_digest_is_sent_automatically_with_csv_and_ai_disclosure(conn, settings):
    add_sub(conn)
    recs = {"chicago": [rec("chicago", "1", "2026-12-08", "ACME DELI")], "boston": []}
    sent = Sent()
    out = pest_fulfil.run_all(conn, settings, now=WED, fetch=fake_fetch_factory(recs), send=sent, out=lambda *_: None)
    assert out["errors"] == [] and len(sent.calls) == 1
    c = sent.calls[0]
    assert c["to"] == "sub_1@example.com" and "ACME DELI" in c["text"] and "OBSERVED MOUSE DROPPINGS" in c["text"]
    assert "AI assistance" in c["text"] and "unsubscribe" in c["text"]
    assert c["kw"]["attachments"][0][2] == "text/csv" and b"ACME DELI" in c["kw"]["attachments"][0][1]
    assert c["kw"]["idempotency_key"] == "pest-outbox-1"
    row = conn.execute("SELECT status, sent_at FROM pest_outbox").fetchone()
    assert row["status"] == "sent" and row["sent_at"]
    # same day again: nothing more is sent
    out2 = pest_fulfil.run_all(conn, settings, now=WED, fetch=fake_fetch_factory(recs), send=sent, out=lambda *_: None)
    assert len(sent.calls) == 1 and out2["send"]["sent"] == []


def test_failed_send_stays_queued_and_retries_without_a_duplicate_build(conn, settings):
    add_sub(conn)
    recs = {"chicago": [rec("chicago", "1", "2026-12-08")], "boston": []}
    sent = Sent(fail_first=True)
    out = pest_fulfil.run_all(conn, settings, now=WED, fetch=fake_fetch_factory(recs), send=sent, out=lambda *_: None)
    assert out["errors"] and conn.execute("SELECT status FROM pest_outbox").fetchone()[0] == "draft"
    out2 = pest_fulfil.run_all(conn, settings, now=WED + dt.timedelta(days=1), fetch=fake_fetch_factory(recs), send=sent,
                               out=lambda *_: None)
    assert out2["errors"] == [] and conn.execute("SELECT COUNT(*) FROM pest_outbox").fetchone()[0] == 1
    assert conn.execute("SELECT status FROM pest_outbox").fetchone()[0] == "sent" and len(sent.calls) == 2


def test_subscriber_cancelled_before_send_gets_nothing(conn, settings):
    add_sub(conn)
    recs = {"chicago": [rec("chicago", "1", "2026-12-08")], "boston": []}
    pest_fulfil.build(conn, now=WED, fetch=fake_fetch_factory(recs), out=lambda *_: None)
    conn.execute("UPDATE pest_subscribers SET status='paused'")
    conn.commit()
    sent = Sent()
    out = pest_fulfil.send_pending(conn, settings, send=sent, out=lambda *_: None)
    assert sent.calls == [] and out["cancelled"] == [1]


def test_boston_first_window_counts_back_from_its_newest_record(conn, settings):
    add_sub(conn, city="boston")
    recs = {"chicago": [], "boston": [rec("boston", "a", "2026-12-02"), rec("boston", "b", "2026-11-27"),
                                     rec("boston", "c", "2026-11-20")]}
    sent = Sent()
    pest_fulfil.run_all(conn, settings, now=WED, fetch=fake_fetch_factory(recs), send=sent, out=lambda *_: None)
    body = sent.calls[0]["text"]
    assert body.count("- BIZ") == 2 and "2026-11-20" not in body      # Dec 2 back to Nov 25: a and b, not c


def test_email_goes_through_the_normal_provider_and_from_address(conn, settings):
    from permit_bot import dispatch
    add_sub(conn)
    recs = {"chicago": [rec("chicago", "1", "2026-12-08")], "boston": []}
    posted = []

    class R:
        status_code = 200

    def post(url, json=None, headers=None, timeout=None):
        posted.append((url, json, headers))
        return R()
    settings.manage_url = "https://example.com/manage"
    send = lambda st, to, sub, text, html_body, **kw: dispatch.send_email(st, to, sub, text, html_body, post=post, **kw)
    pest_fulfil.run_all(conn, settings, now=WED, fetch=fake_fetch_factory(recs), send=send, out=lambda *_: None)
    url, body, headers = posted[0]
    assert url == "https://api.resend.com/emails" and body["from"] == "digest@example.com"
    assert body["attachments"] and headers["Idempotency-Key"] == "pest-outbox-1"
    assert body["headers"]["List-Unsubscribe"] == "<https://example.com/manage>"
    assert "https://example.com/manage" in body["text"]


def test_cli_dry_run_sends_and_saves_nothing(conn, settings, tmp_path, monkeypatch, capsys):
    from permit_bot import __main__ as cli
    add_sub(conn)
    conn.close()
    recs = {"chicago": [rec("chicago", "1", "2026-12-08")], "boston": []}
    monkeypatch.setattr(pest_fulfil, "fetch_records", fake_fetch_factory(recs))
    monkeypatch.setattr("permit_bot.dispatch.send_email", lambda *a, **k: (_ for _ in ()).throw(AssertionError("sent")))
    monkeypatch.setattr(pest_fulfil, "ET", pest_fulfil.ET)
    rc = cli.main(["pest", "run", "--dry-run", "--db", str(settings.db_path), "--outbox", str(tmp_path / "o")])
    assert rc == 0 and "nothing was sent" in capsys.readouterr().out
    c2 = db.connect(settings.db_path)
    assert c2.execute("SELECT COUNT(*) FROM pest_outbox").fetchone()[0] == 0
