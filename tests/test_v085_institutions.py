"""v0.8.5: universities and public bodies hold shares without a legal-form suffix (made-up names only)."""
import pytest
from ch_investors.holders import classify_holder

@pytest.mark.parametrize("name", ["UNIVERSITY OF NORTHWICK", "The University Court of the University of Example", "EXAMPLE COLLEGE LONDON",
                                  "NHS Innovations Example", "Northwick Enterprise", "Secretary of State for Example"])
def test_institution_is_not_a_person(name):
    assert classify_holder(name) == "company"

@pytest.mark.parametrize("name", ["John College", "Mr John Hospital", "DR JANE SMITH", "Prof Ann Council"])
def test_people_stay_people(name):
    assert classify_holder(name) == "individual"
