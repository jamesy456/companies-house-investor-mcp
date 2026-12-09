import httpx

from ch_investors.client import CompaniesHouseClient, RateLimiter
from ch_investors.db import Cache
from ch_investors.funding import aggregate_news_investors, extract_investors, funding_leads, parse_feed
from ch_investors.service import InvestorService
from conftest import FakeCH


def rss(*items):
    body = "".join(f"<item><title>{t}</title><link>https://news.example/{i}</link><pubDate>{d}</pubDate><source>Pub</source></item>"
                   for i, (t, d) in enumerate(items))
    return f'<?xml version="1.0"?><rss><channel>{body}</channel></rss>'


D = "Wed, 25 Aug 2021 07:00:00 GMT"


def test_extract_investors_from_headlines():
    assert extract_investors("Burda Invests in Sustainable Food Platform Oddbox", "Oddbox Limited") == ["Burda"]
    assert extract_investors("Acme secures £5m round led by Northstar Ventures", "Acme Ltd") == ["Northstar Ventures"]
    assert extract_investors("Revolut backer Glade Brook raises fresh funds", "Revolut Ltd") == ["Glade Brook"]
    assert extract_investors("Mercia-backed Acme grows", "Acme Ltd") == ["Mercia"]
    assert extract_investors("Acme raises £2m", "Acme Ltd") == []
    assert extract_investors("Acme Invests in new factory", "Acme Ltd") == []          # the company itself is not an investor


def test_feed_keeps_only_named_funding_headlines():
    x = rss(("Oddbox raises £16M to fight food waste - UKTN", D), ("Innocent Kaia raises his bat", D),
            ("Oddbox launches new box", D), ("Oddbox review: investment advice", D), ("Oddbox secures £3m investment - Bdaily", D))
    out = parse_feed(x, "Oddbox Limited")
    assert sorted(o["headline"] for o in out) == ["Oddbox raises £16M to fight food waste", "Oddbox secures £3m investment"]
    assert all(o["date"] == "2021-08-25" and o["url"].startswith("https://news.example/") for o in out)
    assert parse_feed("<not xml", "Oddbox") == []


def test_single_word_names_are_flagged_ambiguous():
    out = parse_feed(rss(("Innocent raises £5m from Acme Capital", D)), "Innocent Limited")
    assert out[0]["name_match"].startswith("single-word") and out[0]["investors_named"] == []   # too easy to be another entity
    out = parse_feed(rss(("Oxford Nanopore Technologies secures £70m investment", D)), "Oxford Nanopore Technologies plc")
    assert out[0]["name_match"] == "full name in headline"


def test_bare_round_word_is_not_funding():
    assert parse_feed(rss(("Shares round-up: Fever Tree Drinks slumps", D)), "Fever-Tree Drinks plc") == []
    assert parse_feed(rss(("Fever Tree Drinks closes seed round", D)), "Fever-Tree Drinks plc")


def test_group_suffix_ignored_when_matching():
    assert parse_feed(rss(("Moneybox hits £800m valuation after share sale", D)), "MONEYBOX GROUP LIMITED")


def test_fetch_failure_returns_note_not_exception():
    def boom(url, params):
        raise httpx.ConnectError("down")
    r = funding_leads("Oddbox Limited", boom)
    assert r["leads"] == [] and "failed" in r["note"]


def test_news_is_opt_in(monkeypatch):
    fake = FakeCH()
    c = CompaniesHouseClient("k", transport=httpx.MockTransport(fake.handler), limiter=RateLimiter(10_000), sleep=lambda s: None)
    called = []
    s = InvestorService(c, Cache(":memory:"), news_fetch=lambda u, p: called.append(1) or "")
    monkeypatch.delenv("CH_INVESTORS_NEWS", raising=False)
    out = s.rank_investors(peer_companies=["10000016"])
    assert not called and "funding_leads" not in out["peers_without_list"][0]
    monkeypatch.setenv("CH_INVESTORS_NEWS", "1")
    s.rank_investors(peer_companies=["10000016"])
    assert called
    called.clear()
    monkeypatch.setenv("CH_INVESTORS_NEWS", "0")
    s.rank_investors(peer_companies=["10000016"])
    assert not called
    s.rank_investors(peer_companies=["10000016"], funding_news=True)     # an explicit argument beats the env
    assert called


def test_news_investors_exclude_ambiguous_and_rank_by_company():
    a = parse_feed(rss(("Alpha Drinks Co raises £3m led by Northstar Ventures", D)), "Alpha Drinks Co Limited")
    b = parse_feed(rss(("Beta Soda Works secures £2m round backed by Northstar Ventures", D)), "Beta Soda Works Ltd")
    c = parse_feed(rss(("Innocent raises £5m led by Northstar Ventures", D)), "Innocent Limited")
    out = aggregate_news_investors({"ALPHA": a, "BETA": b, "INNOCENT": c})
    assert out[0]["investor"] == "Northstar Ventures" and out[0]["companies_mentioned"] == 2 and out[0]["status"] == "unverified news lead"


def test_rank_investors_adds_leads_for_no_list_peers_only():
    fake = FakeCH()
    c = CompaniesHouseClient("k", transport=httpx.MockTransport(fake.handler), limiter=RateLimiter(10_000), sleep=lambda s: None)
    seen = []

    def fetch(url, params):
        seen.append(params["q"])
        return rss(("Tau Quiet raises £4m round led by Brightseed Capital - FT", D))
    s = InvestorService(c, Cache(":memory:"), news_fetch=fetch)
    out = s.rank_investors(peer_companies=["10000001", "10000016"], funding_news=True)
    assert len(seen) == 1 and "Tau Quiet" in seen[0]                       # list found for 10000001: no news lookup
    nl = out["peers_without_list"][0]
    assert nl["company"] == "10000016" and nl["funding_leads"][0]["investors_named"] == ["Brightseed Capital"]
    assert out["news_investors"][0]["investor"] == "Brightseed Capital"
    assert "BRIGHTSEED CAPITAL" in {i["normalised"] for i in out["investors"]}   # filing ranking unaffected by news
    off = s.rank_investors(peer_companies=["10000016"], funding_news=False)
    assert "funding_leads" not in off["peers_without_list"][0] and off["news_investors"] == []


def test_hedged_headlines_name_no_investor():
    for h in ("Acme denies being backed by Northstar Ventures", "Acme in talks on round led by Northstar Ventures",
              "Acme could be backed by Northstar Ventures", "Northstar Ventures reportedly invests in Acme", "Acme rumoured to be backed by Northstar"):
        assert extract_investors(h, "Acme Ltd") == [], h


def test_two_investors_are_split_and_generic_names_dropped():
    assert extract_investors("Acme secures £5m round led by Northstar Ventures and Beacon Capital", "Acme Ltd") == ["Northstar Ventures", "Beacon Capital"]
    assert extract_investors("Acme secures £5m round led by Northstar Ventures, Beacon Capital", "Acme Ltd") == ["Northstar Ventures", "Beacon Capital"]
    assert extract_investors("Acme funded by Government", "Acme Ltd") == []
    assert extract_investors("Acme raises £5m round led by Bank", "Acme Ltd") == []


def test_weak_funding_words_need_money():
    for h in ("Acme replaces seed oil in recipes", "Acme valuation looks cheap, analysts say", "Acme secures contract", "Acme backs new bill"):
        assert parse_feed(rss((h, D)), "Acme Limited") == [], h
    for h in ("Acme secures £3m", "Acme hits £800m valuation", "Acme takes £2m stake sale", "Acme raises £5m", "Acme closes Series A"):
        assert parse_feed(rss((h, D)), "Acme Limited"), h


def test_urls_and_lengths_are_sanitised():
    x = rss(("Acme raises £5m " + "x" * 400, D))
    x = x.replace("https://news.example/0", "javascript:alert(1)")
    out = parse_feed(x, "Acme Limited")
    assert out[0]["url"] == "" and len(out[0]["headline"]) <= 200


def test_single_word_leads_are_capped():
    x = rss(*[(f"Innocent raises £{i}m", D) for i in range(1, 9)])
    assert len(parse_feed(x, "Innocent Limited")) == 5
    assert len(parse_feed(rss(*[(f"Odd Box raises £{i}m", D) for i in range(1, 9)]), "Odd Box Limited")) == 8


def test_single_word_name_needs_a_business_word():
    out = parse_feed(rss(("UK Army funds new Grenade programme with round of funding", D), ("Grenade brand raises £5m from investors", D)), "Grenade (UK) Limited")
    assert [o["headline"] for o in out] == ["Grenade brand raises £5m from investors"]
