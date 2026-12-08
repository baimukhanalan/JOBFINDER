"""Synthetic-persona US address consistency: the ZIP must belong to the stated city/state."""
from backend.tools import us_address as ua
from backend.tools.synth_persona import _US_STATE_BY_CODE, _US_CITY_STATE


def test_every_table_zip_matches_its_state():
    for state, cities in ua.CITY_ZIPS.items():
        assert state in ua.STATE_ZIP_PREFIXES, state
        for city, z in cities.items():
            assert ua.zip_valid_for_state(z, state) is True, (city, state, z)


def test_every_us_state_has_cities():
    for full in _US_STATE_BY_CODE.values():
        assert ua.CITY_ZIPS.get(full), full


def test_zip_for_every_state_unknown_city_is_in_state():
    for state in ua.CITY_ZIPS:
        for seed in ("a@takhet.com", "b@takhet.com", "zz"):
            z = ua.zip_for("Nowheresville", state, seed)
            assert ua.zip_valid_for_state(z, state) is True, (state, z)


def test_known_city_gets_its_real_zip():
    assert ua.zip_for("Mesa", "Arizona", "ruby.york@takhet.com") == "85201"
    assert ua.zip_for("Lynchburg", "Virginia") == "24504"
    assert ua.zip_for("St. Louis", "Missouri") == "63101"


def test_job_city_map_cities_are_consistent():
    for city, state in _US_CITY_STATE.items():
        z = ua.zip_for(city.title(), state, "seed")
        assert ua.zip_valid_for_state(z, state) is True, (city, state, z)


def test_deterministic_per_seed():
    a = ua.address_for("Lawrence", "Kansas", "x.y123@takhet.com")
    assert a == ua.address_for("Lawrence", "Kansas", "x.y123@takhet.com")
    streets = {ua.street_for(f"p{i}@takhet.com") for i in range(50)}
    assert len(streets) > 40
    assert ua.street_for("p1@takhet.com")[0].isdigit()


def test_validator_flags_the_reported_bug():
    assert ua.zip_valid_for_state("24506", "Arizona") is False
    assert ua.zip_valid_for_state("24506", "Virginia") is True
    assert ua.zip_valid_for_state("bad", "Arizona") is None


def test_relocate_rederives_zip():
    prof = {"email": "q@takhet.com", "city": "Austin", "state": "Texas", "zip_code": "78701",
            "zip": "78701", "resume": {"personal_info": {"zip_code": "78701"}}}
    ua.relocate(prof, "Mesa", "Arizona")
    assert prof["zip_code"] == prof["zip"] == "85201"
    assert prof["resume"]["personal_info"]["zip_code"] == "85201"
    assert (prof["city"], prof["state"]) == ("Mesa", "Arizona")


def test_build_candidate_us_zip_consistent(monkeypatch):
    from backend.tools import synth_persona as sp
    raw = {"full_name": "Ruby York", "city": "Mesa, AZ", "street_address": "1426 W Hampton Ave",
           "zip_code": "24506", "experience": [], "skills": []}
    for _ in range(20):
        c = sp._build_candidate(raw, "United States", {"title": "CSR", "location": ""})
        p = c["profile"]
        assert ua.zip_valid_for_state(p["zip_code"], p["state"]) is True, p
        assert p["zip_code"] == c["profile"]["resume"]["personal_info"]["zip_code"]
    # pinned identity -> identical address
    a = sp._build_candidate(raw, "United States", {"title": "CSR"}, email="r.y1@takhet.com", pid="demo_r")
    b = sp._build_candidate(raw, "United States", {"title": "CSR"}, email="r.y1@takhet.com", pid="demo_r")
    assert (a["profile"]["street_address"], a["profile"]["zip_code"]) == \
           (b["profile"]["street_address"], b["profile"]["zip_code"])
    assert a["profile"]["zip_code"] == "85201"
