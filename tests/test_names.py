
from ch_investors.names import clean_holdings, match_name, person_variants


def test_person_variants_handles_ch_and_psc_formats():
    assert person_variants("SUMNER, Neil Peter") == ["NEIL PETER SUMNER", "NEIL SUMNER"]
    assert person_variants("Mr Alan Martin Dickie") == ["ALAN MARTIN DICKIE", "ALAN DICKIE"]
    assert person_variants("James Bruce Watt")[0] == "JAMES BRUCE WATT"


def test_match_confirms_corrects_or_leaves():
    c = ["NEIL SUMNER", "JANE DOE SMITH"]
    assert match_name("Neil Sumner", c) == ("confirmed", "Neil Sumner")
    assert match_name("Neit Sumner", c) == ("corrected", "NEIL SUMNER")
    assert match_name("Bob Jones", c)[0] == "unchecked"
    assert match_name("Neit Sumnex Jr", c)[0] == "unchecked"          # too far
    assert match_name("Mr Neil Sumner", c)[0] == "confirmed"          # leading title ignored
    assert match_name("Al Li", ["AL LI"]) == ("confirmed", "Al Li")
    assert match_name("Al Lo", ["AL LI"])[0] == "unchecked"             # too short to correct
    assert match_name("Johm Smithh", ["JOHN SMITH", "JOHN SMYTH"])[0] == "unchecked"   # ambiguous: do not guess
    assert match_name("Anne Smith", ["ANNA SMITH"])[0] == "corrected"      # 1 edit: only a suggestion
    assert match_name("Anne Smyth", ["ANNA SMITH"])[0] == "unchecked"      # 2 edits on a short name: too loose
    assert match_name("Neit Sumner", [["NEIL SUMNER", "NEIL PETER SUMNER"]])[0] == "corrected"   # one officer, two variants: not ambiguous
    assert match_name("Dr Martens PLC", ["DR MARTENS PLC"], titles=False)[0] == "confirmed"



class _Client:
    def officers(self, n):
        return [{"name": "SUMNER, Neil Peter", "officer_role": "director"}, {"name": "ACME CORPORATE LTD", "officer_role": "corporate-director"}]

    def pscs(self, n):
        return [{"name": "Mr Alan Martin Dickie", "kind": "individual-person-with-significant-control"}]

    def search_companies(self, q, limit=5):
        return [{"title": "TOPCO HOLDINGS LIMITED"}]


def _h(name, typ):
    return {"raw_name": name, "normalised": name.upper(), "entity_type": typ, "share_class": "O", "shares": 1}


def test_clean_holdings_only_marks_ocr_names_and_never_rewrites():
    rows = [_h("Neit Sumner", "individual"), _h("Alan Dickie", "individual"), _h("TOPC0 HOLDINGS LIMITED", "company"), _h("Zed Quux", "individual")]
    assert clean_holdings(_Client(), "X", rows, "text") == rows          # text layer: untouched
    out = clean_holdings(_Client(), "X", rows, "ocr")
    assert out[0]["raw_name"] == "Neit Sumner" and out[0]["name_suggestion"] == "NEIL SUMNER" and out[0]["name_check"] == "possible_misread"
    assert out[0]["normalised"] == "NEIT SUMNER"                       # unchanged: ranking is not affected
    assert out[1]["name_check"] == "confirmed" and "name_suggestion" not in out[1]
    assert out[2]["raw_name"] == "TOPC0 HOLDINGS LIMITED" and out[2]["name_suggestion"] == "TOPCO HOLDINGS LIMITED"
    assert out[3]["name_check"] == "unchecked" and out[3]["raw_name"] == "Zed Quux"


def test_api_failure_leaves_names_unchecked():
    class Bad:
        def officers(self, n): raise RuntimeError("boom")
        def pscs(self, n): raise RuntimeError("boom")
    out = clean_holdings(Bad(), "X", [_h("Neit Sumner", "individual")], "ocr")
    assert out[0]["name_check"] == "unchecked" and out[0]["raw_name"] == "Neit Sumner"


def test_names_memo_expires(monkeypatch):
    from ch_investors import names
    calls = []

    class C:
        def officers(self, n):
            calls.append(n)
            return []

        def pscs(self, n):
            return []
    memo = {}
    rows = [_h("Zed Quux", "individual")]
    clean_holdings(C(), "X", rows, "ocr", memo)
    clean_holdings(C(), "X", rows, "ocr", memo)
    assert calls == ["X"]
    memo["X"] = (memo["X"][0] - names.MEMO_TTL - 1, memo["X"][1])
    clean_holdings(C(), "X", rows, "ocr", memo)
    assert calls == ["X", "X"]


def test_roman_numeral_misreads_are_suggested_not_applied():
    from ch_investors.names import numeral_misread
    out = clean_holdings(_Client(), "X", [_h("TSG7 A AIV IJ Holdings (Cayman), L.P.", "investment_vehicle"), _h("TSG7 A AIV II Holdings (Cayman), L.P.", "investment_vehicle")], "ocr")
    assert out[0]["name_check"] == "possible_misread" and out[0]["name_suggestion"] == "TSG7 A AIV II Holdings (Cayman), L.P." and out[0]["raw_name"].endswith("L.P.") and "IJ" in out[0]["raw_name"]
    assert "name_suggestion" not in out[1]
    assert numeral_misread("Fund I1 LP") == "Fund II LP" and numeral_misread("Fund 11 LP") is None and numeral_misread("Fund LI LP") is None and numeral_misread("Fund II LP") is None
    assert [clean_holdings(_Client(), "X", [_h("Fund IJ", "individual")], "ocr")[0]["name_check"]] == ["unchecked"]


def test_a_name_that_matches_the_register_is_not_second_guessed_by_the_numeral_rule():
    class C(_Client):
        def officers(self, n):
            return [{"name": "FUND IL LIMITED", "officer_role": "corporate-director"}]
    out = clean_holdings(C(), "X", [_h("FUND IL LIMITED", "company")], "ocr")
    assert out[0]["name_check"] == "confirmed" and "name_suggestion" not in out[0]
