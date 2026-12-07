import json

from permit_bot import analyst
from permit_bot.render import Digest, DigestItem, to_html, to_markdown, to_text
from permit_bot.sources import SOURCES, normalize_and_filter
from permit_bot.mock_data import MOCK_ROWS
from conftest import Recorder


def _permits():
    return normalize_and_filter(SOURCES["nyc"], MOCK_ROWS["nyc"], 100_000)


def test_llm_never_sees_facts_and_cannot_inject_them(settings, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    settings.llm_provider = "openai"
    permits = _permits()
    reply = {"results": [
        {"id": "p1", "single_family_only": False, "scope": "Permit #FAKE123 costs $9,999,999 at 1 Fake St",
         "fit": {"hvac": "New VAV zones and ductwork.", "plumbing": "not a trade we sell", "electrical": "Worth $5M"}},
        {"id": "p2", "single_family_only": False, "scope": "Restaurant fit-out with kitchen exhaust.", "fit": {"hvac": "Hood + MUA."}},
        {"id": "p99", "single_family_only": False, "scope": "invented permit", "fit": {}},
    ]}
    post = Recorder(data={"choices": [{"message": {"content": json.dumps(reply)}}],
                          "usage": {"prompt_tokens": 1000, "completion_tokens": 200}})
    results, stats = analyst.analyze(permits, settings, post=post)
    sent = post.calls[0]["json"]["messages"][1]["content"]
    for p in permits:  # the model is never given permit numbers, addresses, valuations or contacts
        assert p.permit_number not in sent and (p.address or "zzz") not in sent
    assert "425000" not in sent and "OWNER LLC" not in sent
    first = results[permits[0].key]
    assert "FAKE123" not in first.scope and "$" not in first.scope          # unsafe scope rejected -> rules text
    assert "plumbing" not in first.fit                                       # unknown trade dropped
    assert "$" not in first.fit.get("electrical", "")                        # money claim rejected -> rule reason
    assert results[permits[1].key].scope == "Restaurant fit-out with kitchen exhaust."
    assert len(results) == len(permits)                                      # p99 ignored; p3 fell back to rules
    assert stats["fallback_permits"] == 1
    assert stats["est_cost_usd"] > 0 and stats["input_tokens"] == 1000


def test_llm_failure_falls_back_to_rules(settings, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "g-test")
    settings.llm_provider = "gemini"
    results, stats = analyst.analyze(_permits(), settings, post=Recorder(status=500))
    assert stats["llm_failures"] == 1
    assert all(a.analyzed_by == "rules" for a in results.values())


def test_gemini_key_sent_in_header_not_url(settings, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "g-secret")
    settings.llm_provider = "gemini"
    post = Recorder(data={"candidates": [{"content": {"parts": [{"text": '{"results": []}'}]}}], "usageMetadata": {}})
    analyst.analyze(_permits()[:1], settings, post=post)
    assert "g-secret" not in post.calls[0]["url"]
    assert post.calls[0]["headers"]["x-goog-api-key"] == "g-secret"


def test_no_key_means_rules(settings):
    settings.llm_provider = "auto"
    results, stats = analyst.analyze(_permits(), settings)
    assert stats["llm"] is None and all(a.analyzed_by == "rules" for a in results.values())


def test_rendered_facts_come_from_record_and_missing_says_not_listed():
    p = _permits()[1]          # contact is missing in this record
    p.address = None
    d = Digest("Client", ["nyc"], ["hvac"], 100_000, "today", [DigestItem(p, "scope", {"hvac": "why"})])
    for text in (to_markdown(d), to_text(d), to_html(d)):
        assert p.permit_number in text and "$185,000" in text
        assert "Contact: not listed" in text or "</b> not listed" in text
    assert to_text(d).count("not listed") >= 2   # address and contact


def test_html_escapes_record_text():
    p = _permits()[0]
    p.contact = "<script>alert(1)</script>"
    html = to_html(Digest("C", ["nyc"], ["hvac"], 100_000, "today", [DigestItem(p, "s", {"hvac": "w"})]))
    assert "<script>" not in html and "&lt;script&gt;" in html
