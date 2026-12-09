"""Charges register summary. Imports only from .client."""
from __future__ import annotations

BASE = "https://find-and-update.company-information.service.gov.uk"
SATISFIED = {"fully-satisfied", "satisfied"}


def _d(v) -> dict:
    return v if isinstance(v, dict) else {}


def summarise_charge(item: dict) -> dict:
    part = _d(item.get("particulars"))
    desc = part.get("description")
    cls = _d(item.get("classification")).get("description")
    link = _d(item.get("links")).get("self")
    pe = item.get("persons_entitled")
    names = [p["name"] for p in pe if isinstance(p, dict) and isinstance(p.get("name"), str)] if isinstance(pe, list) else []
    return {"charge_number": item.get("charge_number"), "charge_code": item.get("charge_code"),
            "status": item.get("status"), "created_on": item.get("created_on"),
            "delivered_on": item.get("delivered_on"), "satisfied_on": item.get("satisfied_on"),
            "persons_entitled": names, "classification": cls if isinstance(cls, str) else None,
            "particulars": desc[:300] if isinstance(desc, str) else None,
            "contains_fixed_charge": part.get("contains_fixed_charge"),
            "contains_floating_charge": part.get("contains_floating_charge"),
            "contains_negative_pledge": part.get("contains_negative_pledge"),
            "floating_charge_covers_all": part.get("floating_charge_covers_all"),
            "link": BASE + link if isinstance(link, str) else None}


def _sort_key(c: dict):
    n = c["charge_number"]
    return (c["created_on"] or "", n if isinstance(n, int) and not isinstance(n, bool) else -1)


def charges_summary(client, number: str, include_satisfied: bool = True) -> dict:
    data = client.charges(number)
    charges = [summarise_charge(i) for i in data.get("items", []) if isinstance(i, dict)]
    charges.sort(key=_sort_key, reverse=True)
    out_l = [c for c in charges if c["status"] not in SATISFIED]
    sat_l = [c for c in charges if c["status"] in SATISFIED]

    def cnt(k):
        v = data.get(k)
        return v if isinstance(v, int) and not isinstance(v, bool) else 0
    complete = data.get("complete", True) is not False
    supplied = data.get("counts_supplied", "total_count" in data and "satisfied_count" in data)
    total = max(len(charges), cnt("total_count"))
    part = max(sum(1 for c in charges if c["status"] == "part-satisfied"), cnt("part_satisfied_count"))
    sat_n = max(len(sat_l), cnt("satisfied_count"))
    if supplied:
        outstanding_count = max(0, total - cnt("satisfied_count"))
    else:
        outstanding_count = len(out_l) if complete else None
    groups: dict = {}
    for c in charges:
        seen = set()
        for n in c["persons_entitled"]:
            k = " ".join(n.split()).casefold()
            if not k or k in seen:
                continue
            seen.add(k)
            g = groups.setdefault(k, {"name": " ".join(n.split()), "outstanding": 0, "total": 0})
            g["total"] += 1
            if c["status"] not in SATISFIED:
                g["outstanding"] += 1
    lenders = sorted(groups.values(), key=lambda g: (-g["outstanding"], -g["total"]))
    if not complete:
        lenders = [{**g, "partial": True} for g in lenders]
        note = (f"incomplete: read {len(charges)} of {total} charges; lenders and outstanding list are partial. "
                "persons entitled are lenders or security trustees, not shareholders")
    elif total == 0:
        note = "no charges registered"
    else:
        note = "persons entitled are lenders or security trustees, not shareholders"
    return {"company": number, "total": total, "outstanding_count": outstanding_count,
            "outstanding_listed": len(out_l), "complete": complete, "counts_exact": bool(supplied),
            "error": data.get("error"), "part_satisfied_count": part,
            "satisfied_count": sat_n, "outstanding": out_l, "satisfied": sat_l if include_satisfied else [],
            "lenders": lenders, "note": note, "source": "Companies House charges register"}
