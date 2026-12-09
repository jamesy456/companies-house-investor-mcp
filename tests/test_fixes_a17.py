def test_sic_ranking_puts_share_allotment_filers_first(svc, fake):
    fake.sh01 = {"10000009": 3, "10000004": 1}
    peers, _ = svc.find_peers(sic_codes=["11070"], limit=3)
    assert [p["number"] for p in peers] == ["10000009", "10000004", "10000001"]
    assert len(peers) == 3


def test_no_list_anywhere_gives_a_message(svc, fake):
    fake.sh01 = {}
    out = svc.rank_investors(sic_codes=["11070"], limit_companies=1, peer_companies=["10000010"])
    assert out["peers_with_shareholder_list"] == 0 and "has a shareholder list" in out.get("message", "")


def test_platforms_listed_on_their_own(svc):
    from ch_investors.analysis import investor_kind
    out = svc.rank_investors(sic_codes=["11070"], limit_companies=10)
    plats = out["platforms_and_nominees"]
    assert all(investor_kind(p["investor"]) != "Investor" for p in plats)
    assert [p["companies_held"] for p in plats] == sorted((p["companies_held"] for p in plats), reverse=True)


def test_ocr_survives_non_utf8_tesseract_output(tmp_path, monkeypatch):
    """A failing tesseract can echo raw PNG bytes into stderr; OCR must give up quietly, not crash the tool."""
    import os
    from ch_investors.extract import _tsv_lines
    fake = tmp_path / "tesseract"
    fake.write_text("#!/bin/sh\nprintf 'Error \\211PNG\\r\\n' >&2\nexit 1\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}")
    assert _tsv_lines(str(tmp_path / "page.png"), 5) == []
