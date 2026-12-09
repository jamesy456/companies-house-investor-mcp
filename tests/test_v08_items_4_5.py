"""v0.8 items 4 and 5: staleness from SH01 allotments, one-hop look-through, nominee note."""
import httpx

from test_v07_history import item, install_extract, make_service, CS_UP, DOCBASE, NUM, Server, fixed_today  # noqa: F401
from v07_realfake import real_client

MADE_UP = "2025-06-30"


def sh01(tx, filed, allot=None):
    it = {"transaction_id": tx, "type": "SH01", "date": filed, "category": "capital", "description": "capital-allotment-shares",
          "links": {"self": f"/company/{NUM}/filing-history/{tx}", "document_metadata": DOCBASE + tx}}
    it["description_values"] = {"date": allot} if allot else {}
    return it


def cs(tx="CS1"):
    return item(tx, "CS01", "2025-07-15", CS_UP, made_up=MADE_UP)


class Multi(Server):
    """Several companies: items per company number, a title -> number search, SH01-style capital history."""

    def __init__(self, by_company, titles=None, capital_fail=False):
        super().__init__([])
        self.by, self.titles, self.capital_fail = by_company, titles or {}, capital_fail
        self.searches, self.fh_numbers = [], []
        self.creation_date = "2010-01-01"

    def handler(self, req):
        p = req.url.path
        if p.endswith("/search/companies"):
            q = req.url.params["q"]
            self.searches.append(q)
            n = self.titles.get(q.upper())
            hit = {"title": q, "company_number": n, "company_status": "active"}
            if self.creation_date:
                hit["date_of_creation"] = self.creation_date
            return httpx.Response(200, json={"items": [hit] if n else []})
        if p.endswith("/filing-history"):
            num = p.split("/")[2]
            self.fh_numbers.append(num)
            if self.capital_fail and req.url.params.get("category") == "capital":
                return httpx.Response(500)
            self.items = self.by.get(num, [])
        return super().handler(req)


def svc(srv):
    return make_service(srv.client())


def test_allotments_counted_after_list_date(monkeypatch):
    items = [cs(), sh01("S1", "2025-09-01", "2025-08-20"), sh01("S2", "2026-01-10", "2026-01-05"),
             sh01("S3", "2025-05-01", "2025-04-30"), sh01("S4", "2025-10-01")]  # S4: no allotment date -> filing date
    srv = Multi({NUM: items})
    install_extract(monkeypatch, {"CS1": [("ALPHA LIMITED", 100)]})
    r = svc(srv).shareholders(NUM)
    assert r["allotments_since"] == {"count": 3, "latest": "2026-01-05"}
    assert "3 share allotment(s) since the list date; the list is likely incomplete" in r["note"]
    assert not any(tx.startswith("S") for tx in srv.doc_txs)  # metadata only, no SH01 PDF


def test_allotments_none_found_and_no_list(monkeypatch):
    srv = Multi({NUM: [cs(), sh01("S3", "2025-05-01", "2025-04-30")]})
    install_extract(monkeypatch, {"CS1": [("ALPHA LIMITED", 100)]})
    r = svc(srv).shareholders(NUM)
    assert r["allotments_since"] == {"count": 0, "latest": None}
    assert "likely incomplete" not in str(r.get("note") or "")
    srv2 = Multi({NUM: [sh01("S1", "2026-01-10", "2026-01-05")]})
    install_extract(monkeypatch, {})
    assert svc(srv2).shareholders(NUM)["allotments_since"] is None


def test_capital_lookup_failure_keeps_list(monkeypatch):
    srv = Multi({NUM: [cs()]}, capital_fail=True)
    install_extract(monkeypatch, {"CS1": [("ALPHA LIMITED", 100)]})
    r = svc(srv).shareholders(NUM)
    assert r["allotments_since"] is None
    assert "share allotments since the list could not be checked" in r["note"]
    assert [h["shares"] for h in r["holdings"]] == [100]


def test_present_passes_allotments_and_verdict():
    from ch_investors import holders
    base = {"holdings": [{"name": "ALPHA LIMITED", "shares": 10, "share_class": "ORDINARY"}], "total_shares": 10,
            "made_up_date": MADE_UP, "source_form": "CS01"}
    p = holders.present({**base, "allotments_since": {"count": 2, "latest": "2026-01-05"}})
    assert p["allotments_since"] == {"count": 2, "latest": "2026-01-05"}
    assert p["verdict"].endswith("; 2 allotments since, list likely incomplete")
    p1 = holders.present({**base, "allotments_since": {"count": 1, "latest": "2026-01-05"}})
    assert p1["verdict"].endswith("; 1 allotment since, list likely incomplete")
    p0 = holders.present({**base, "allotments_since": {"count": 0, "latest": None}})
    assert "allotment" not in p0["verdict"]


def corp_world(n_corp=5):
    by = {NUM: [cs()]}
    titles, lists = {}, {"CS1": [(f"HOLDCO {chr(65 + i)} LIMITED", 1000 - i * 100) for i in range(n_corp)] + [("JANE PERSON", 5)]}
    for i in range(n_corp):
        num = f"0000000{i + 1}"
        titles[f"HOLDCO {chr(65 + i)} LIMITED"] = num
        by[num] = [item(f"T{i}", "CS01", "2025-08-01", CS_UP, made_up="2025-07-01")]
        lists[f"T{i}"] = [(f"UNDERLYING {j:02d} LIMITED", 100 - j) for j in range(12)]
    return by, titles, lists


def test_look_through_default_makes_no_extra_calls(monkeypatch):
    by, titles, lists = corp_world()
    srv = Multi(by, titles)
    install_extract(monkeypatch, lists)
    r = svc(srv).shareholders(NUM)
    assert srv.searches == [] and set(srv.fh_numbers) == {NUM}
    assert all("look_through" not in h for h in r["holdings"])


def test_look_through_top3_one_hop(monkeypatch):
    by, titles, lists = corp_world()
    srv = Multi(by, titles)
    log = []
    install_extract(monkeypatch, lists, log)
    r = svc(srv).shareholders(NUM, look_through=True)
    lt = {h["name"]: h["look_through"] for h in r["holdings"] if "look_through" in h}
    assert set(lt) == {"HOLDCO A LIMITED", "HOLDCO B LIMITED", "HOLDCO C LIMITED"}  # top 3 by shares only
    a = lt["HOLDCO A LIMITED"]
    assert a["company_number"] == "00000001" and a["as_of"] == "2025-07-01"
    assert len(a["holders"]) == 10
    assert a["holders"][0] == {"name": "UNDERLYING 00 LIMITED", "shares": 100, "holder_type": "company"}
    assert set(srv.fh_numbers) == {NUM, "00000001", "00000002", "00000003"}  # no recursion into UNDERLYING holders
    assert len(srv.searches) <= 3
    assert sum(1 for tx, *_ in log if tx.startswith("T")) == 3


def test_look_through_failure_isolated(monkeypatch):
    by, titles, lists = corp_world(2)
    class Boom(Multi):
        def handler(self, req):
            if "/company/00000001/" in req.url.path:
                return httpx.Response(500)
            return super().handler(req)
    srv = Boom(by, titles)
    install_extract(monkeypatch, lists)
    r = svc(srv).shareholders(NUM, look_through=True)
    rows = {h["name"]: h for h in r["holdings"]}
    bad = rows["HOLDCO A LIMITED"]["look_through"]
    assert bad["company_number"] == "00000001" and bad["error"]
    assert rows["HOLDCO B LIMITED"]["look_through"]["holders"]
    assert len(r["holdings"]) == 3


def test_present_keeps_look_through_and_nominee_note():
    from ch_investors import holders
    lt = {"company_number": "00000001", "basis": "full", "as_of": "2025-07-01",
          "holders": [{"name": "X LIMITED", "shares": 5, "holder_type": "company"}]}
    res = {"holdings": [{"name": "HOLDCO A LIMITED", "shares": 10, "share_class": "ORDINARY", "look_through": lt},
                        {"name": "HARGREAVES NOMINEES LIMITED", "shares": 5, "share_class": "ORDINARY"}],
           "total_shares": 15, "made_up_date": MADE_UP, "source_form": "CS01"}
    p = holders.present(res)
    assert p["holders"][0]["look_through"] == lt
    assert "nominee" in p["nominee_note"] and "hide the underlying investors" in p["nominee_note"]
    res["holdings"] = res["holdings"][:1]
    assert "nominee_note" not in holders.present(res)
