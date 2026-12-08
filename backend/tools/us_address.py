"""Internally-consistent US addresses for SYNTHETIC personas (offline, deterministic).

Bug this fixes (2026-12-08): `synth_persona._postal` drew a uniformly random 5-digit ZIP, so a
persona could read «1426 W Hampton Ave, Mesa, Arizona 24506» (24506 = Lynchburg, VA). The ZIP is
now ALWAYS derived from the persona's (city, state) — never from the LLM:

  * a known city → that city's real ZIP (`CITY_ZIPS`, downtown ZIPs);
  * an unknown city in a known state → a real ZIP of a city in the SAME state (valid for the state);
  * the street is a plausible ``<number> <street>`` from a fixed bank.

Everything is seeded by a stable key (the persona e-mail), so the same persona always gets the same
address. `STATE_ZIP_PREFIXES` (USPS 3-digit prefix ranges) is the validator — every table ZIP is
checked against it in the tests, and the read-only audit uses it to flag inconsistent personas.
Phones are NOT touched here: personas keep the reserved-fiction 555-01xx numbers.
"""
from __future__ import annotations

import hashlib

# USPS 3-digit ZIP prefix ranges per state (inclusive). Used to VALIDATE a ZIP against a state.
STATE_ZIP_PREFIXES: dict[str, list[tuple[int, int]]] = {
    "Alabama": [(350, 369)], "Alaska": [(995, 999)], "Arizona": [(850, 865)],
    "Arkansas": [(716, 729)], "California": [(900, 961)], "Colorado": [(800, 816)],
    "Connecticut": [(60, 69)], "Delaware": [(197, 199)], "District of Columbia": [(200, 200), (202, 205)],
    "Florida": [(320, 339), (341, 349)], "Georgia": [(300, 319), (398, 399)],
    "Hawaii": [(967, 968)], "Idaho": [(832, 838)], "Illinois": [(600, 629)],
    "Indiana": [(460, 479)], "Iowa": [(500, 528)], "Kansas": [(660, 679)],
    "Kentucky": [(400, 427)], "Louisiana": [(700, 714)], "Maine": [(39, 49)],
    "Maryland": [(206, 219)], "Massachusetts": [(10, 27), (55, 55)], "Michigan": [(480, 499)],
    "Minnesota": [(550, 567)], "Mississippi": [(386, 397)], "Missouri": [(630, 658)],
    "Montana": [(590, 599)], "Nebraska": [(680, 693)], "Nevada": [(889, 898)],
    "New Hampshire": [(30, 38)], "New Jersey": [(70, 89)], "New Mexico": [(870, 884)],
    "New York": [(5, 5), (100, 149), (63, 63)], "North Carolina": [(270, 289)],
    "North Dakota": [(580, 588)], "Ohio": [(430, 459)], "Oklahoma": [(730, 749)],
    "Oregon": [(970, 979)], "Pennsylvania": [(150, 196)], "Rhode Island": [(28, 29)],
    "South Carolina": [(290, 299)], "South Dakota": [(570, 577)], "Tennessee": [(370, 385)],
    "Texas": [(750, 799), (885, 885)], "Utah": [(840, 847)], "Vermont": [(50, 54), (56, 59)],
    "Virginia": [(201, 201), (220, 246)], "Washington": [(980, 994)],
    "West Virginia": [(247, 268)], "Wisconsin": [(530, 549)], "Wyoming": [(820, 831)],
    "Puerto Rico": [(6, 9)],
}

# Real city → ZIP per state (a central ZIP of each city). The FIRST city is the state's default.
CITY_ZIPS: dict[str, dict[str, str]] = {
    "Alabama": {"Birmingham": "35203", "Montgomery": "36104", "Huntsville": "35801",
                "Mobile": "36602", "Tuscaloosa": "35401"},
    "Alaska": {"Anchorage": "99501", "Fairbanks": "99701", "Juneau": "99801"},
    "Arizona": {"Phoenix": "85004", "Tucson": "85701", "Mesa": "85201", "Chandler": "85225",
                "Scottsdale": "85251", "Glendale": "85301", "Tempe": "85281", "Gilbert": "85234"},
    "Arkansas": {"Little Rock": "72201", "Fayetteville": "72701", "Fort Smith": "72901",
                 "Jonesboro": "72401"},
    "California": {"Los Angeles": "90012", "San Diego": "92101", "San Jose": "95113",
                   "San Francisco": "94102", "Fresno": "93721", "Sacramento": "95814",
                   "Long Beach": "90802", "Oakland": "94612", "Bakersfield": "93301",
                   "Anaheim": "92805", "Riverside": "92501"},
    "Colorado": {"Denver": "80202", "Colorado Springs": "80903", "Aurora": "80012",
                 "Fort Collins": "80521", "Boulder": "80302"},
    "Connecticut": {"Hartford": "06103", "New Haven": "06510", "Bridgeport": "06604",
                    "Stamford": "06901"},
    "Delaware": {"Wilmington": "19801", "Dover": "19901", "Newark": "19711"},
    "District of Columbia": {"Washington": "20001"},
    "Florida": {"Orlando": "32801", "Jacksonville": "32202", "Miami": "33130", "Tampa": "33602",
                "St. Petersburg": "33701", "Tallahassee": "32301", "Fort Lauderdale": "33301",
                "Gainesville": "32601"},
    "Georgia": {"Atlanta": "30303", "Savannah": "31401", "Augusta": "30901", "Columbus": "31901",
                "Macon": "31201", "Athens": "30601"},
    "Hawaii": {"Honolulu": "96813", "Hilo": "96720"},
    "Idaho": {"Boise": "83702", "Meridian": "83642", "Nampa": "83651", "Idaho Falls": "83402"},
    "Illinois": {"Chicago": "60602", "Aurora": "60505", "Naperville": "60540", "Rockford": "61101",
                 "Springfield": "62701", "Peoria": "61602"},
    "Indiana": {"Indianapolis": "46204", "Fort Wayne": "46802", "Evansville": "47708",
                "South Bend": "46601"},
    "Iowa": {"Des Moines": "50309", "Cedar Rapids": "52401", "Davenport": "52801",
             "Iowa City": "52240"},
    "Kansas": {"Wichita": "67202", "Overland Park": "66210", "Kansas City": "66101",
               "Topeka": "66603", "Lawrence": "66044"},
    "Kentucky": {"Louisville": "40202", "Lexington": "40507", "Bowling Green": "42101",
                 "Frankfort": "40601"},
    "Louisiana": {"Baton Rouge": "70802", "New Orleans": "70112", "Shreveport": "71101",
                  "Lafayette": "70501"},
    "Maine": {"Portland": "04101", "Bangor": "04401", "Augusta": "04330"},
    "Maryland": {"Baltimore": "21201", "Frederick": "21701", "Rockville": "20850",
                 "Annapolis": "21401"},
    "Massachusetts": {"Boston": "02108", "Worcester": "01608", "Springfield": "01103",
                      "Cambridge": "02139", "Lowell": "01852"},
    "Michigan": {"Detroit": "48226", "Grand Rapids": "49503", "Lansing": "48933",
                 "Ann Arbor": "48104", "Flint": "48502"},
    "Minnesota": {"Minneapolis": "55401", "St. Paul": "55102", "Rochester": "55902",
                  "Duluth": "55802"},
    "Mississippi": {"Jackson": "39201", "Gulfport": "39501", "Hattiesburg": "39401"},
    "Missouri": {"Kansas City": "64106", "St. Louis": "63101", "Springfield": "65806",
                 "Columbia": "65201"},
    "Montana": {"Billings": "59101", "Missoula": "59801", "Helena": "59601", "Bozeman": "59715"},
    "Nebraska": {"Omaha": "68102", "Lincoln": "68508"},
    "Nevada": {"Las Vegas": "89101", "Henderson": "89015", "Reno": "89501"},
    "New Hampshire": {"Manchester": "03101", "Nashua": "03060", "Concord": "03301"},
    "New Jersey": {"Newark": "07102", "Jersey City": "07302", "Trenton": "08608",
                   "Paterson": "07505", "Camden": "08102"},
    "New Mexico": {"Albuquerque": "87102", "Santa Fe": "87501", "Las Cruces": "88001"},
    "New York": {"New York": "10001", "Buffalo": "14202", "Rochester": "14604",
                 "Syracuse": "13202", "Albany": "12207", "Yonkers": "10701"},
    "North Carolina": {"Charlotte": "28202", "Raleigh": "27601", "Greensboro": "27401",
                       "Durham": "27701", "Winston-Salem": "27101"},
    "North Dakota": {"Fargo": "58102", "Bismarck": "58501", "Grand Forks": "58201"},
    "Ohio": {"Columbus": "43215", "Cleveland": "44113", "Cincinnati": "45202", "Toledo": "43604",
             "Akron": "44308", "Dayton": "45402"},
    "Oklahoma": {"Oklahoma City": "73102", "Tulsa": "74103", "Norman": "73069"},
    "Oregon": {"Portland": "97204", "Salem": "97301", "Eugene": "97401"},
    "Pennsylvania": {"Philadelphia": "19107", "Pittsburgh": "15222", "Allentown": "18101",
                     "Harrisburg": "17101", "Erie": "16501"},
    "Rhode Island": {"Providence": "02903", "Warwick": "02886", "Cranston": "02910"},
    "South Carolina": {"Columbia": "29201", "Charleston": "29401", "Greenville": "29601"},
    "South Dakota": {"Sioux Falls": "57104", "Rapid City": "57701", "Pierre": "57501"},
    "Tennessee": {"Nashville": "37203", "Memphis": "38103", "Knoxville": "37902",
                  "Chattanooga": "37402"},
    "Texas": {"Houston": "77002", "San Antonio": "78205", "Dallas": "75201", "Austin": "78701",
              "Fort Worth": "76102", "El Paso": "79901", "Arlington": "76010", "Plano": "75074",
              "Lubbock": "79401", "Corpus Christi": "78401"},
    "Utah": {"Salt Lake City": "84101", "Provo": "84601", "Ogden": "84401",
             "West Valley City": "84119"},
    "Vermont": {"Burlington": "05401", "Montpelier": "05602", "Rutland": "05701"},
    "Virginia": {"Richmond": "23219", "Virginia Beach": "23451", "Norfolk": "23510",
                 "Chesapeake": "23320", "Arlington": "22201", "Roanoke": "24011",
                 "Lynchburg": "24504"},
    "Washington": {"Seattle": "98101", "Spokane": "99201", "Tacoma": "98402",
                   "Vancouver": "98660", "Bellevue": "98004"},
    "West Virginia": {"Charleston": "25301", "Huntington": "25701", "Morgantown": "26505"},
    "Wisconsin": {"Milwaukee": "53202", "Madison": "53703", "Green Bay": "54301"},
    "Wyoming": {"Cheyenne": "82001", "Casper": "82601", "Laramie": "82070"},
    "Puerto Rico": {"San Juan": "00901"},
}

_STREETS = [
    "Main St", "Oak St", "Maple Ave", "Cedar Ln", "Pine St", "Elm St", "Washington Ave",
    "Lake Dr", "Hillcrest Dr", "Park Ave", "Sunset Blvd", "Highland Ave", "Jefferson St",
    "Lincoln Ave", "Willow Way", "Meadow Ln", "River Rd", "Church St", "Spring St",
    "Forest Ave", "Center St", "Walnut St", "Chestnut St", "Birch Rd", "Franklin St",
    "Madison Ave", "Ridge Rd", "Valley View Dr", "Cherry Ln", "Prospect Ave",
]


def _h(*parts: str) -> int:
    return int(hashlib.sha256("|".join(p or "" for p in parts).encode()).hexdigest()[:12], 16)


def _norm(s: str) -> str:
    return " ".join((s or "").replace("Saint ", "St. ").split()).lower()


def zip_valid_for_state(zipc: str, state: str) -> bool | None:
    """True/False when both are recognisable; None when the state is unknown or the ZIP malformed."""
    z = (zipc or "").strip()[:5]
    ranges = STATE_ZIP_PREFIXES.get((state or "").strip())
    if not ranges or len(z) != 5 or not z.isdigit():
        return None
    p = int(z[:3])
    return any(lo <= p <= hi for lo, hi in ranges)


def zip_for(city: str, state: str, seed: str = "") -> str:
    """A real ZIP consistent with (city, state). Known city → its ZIP; else a real ZIP from the
    same state chosen deterministically by `seed`. '' when the state is unknown."""
    cities = CITY_ZIPS.get((state or "").strip())
    if not cities:
        return ""
    want = _norm(city)
    for c, z in cities.items():
        if _norm(c) == want:
            return z
    zips = list(cities.values())
    return zips[_h("zip", seed, state) % len(zips)]


def default_city(state: str, seed: str = "") -> str:
    cities = CITY_ZIPS.get((state or "").strip())
    if not cities:
        return ""
    names = list(cities)
    return names[_h("city", seed, state) % len(names)]


def street_for(seed: str) -> str:
    h = _h("street", seed)
    return f"{100 + h % 9800} {_STREETS[(h // 9800) % len(_STREETS)]}"


def address_for(city: str, state: str, seed: str) -> dict:
    """{'street_address','city','state','zip_code'} — internally consistent, deterministic per seed."""
    return {"street_address": street_for(seed), "city": city, "state": state,
            "zip_code": zip_for(city, state, seed)}


def relocate(prof: dict, city: str, state: str, seed: str = "") -> dict:
    """Move a persona profile to (city, state) and re-derive a ZIP that belongs there (so a later
    relocation by a lane can't leave the old, now-foreign ZIP behind). Mutates + returns `prof`."""
    seed = seed or prof.get("email") or prof.get("id") or ""
    zc = zip_for(city, state, seed)
    prof["city"], prof["state"] = city, state
    if zc:
        prof["zip_code"] = zc
        if "zip" in prof:
            prof["zip"] = zc
    pi = (prof.get("resume") or {}).get("personal_info")
    if isinstance(pi, dict) and zc:
        pi["zip_code"] = zc
    return prof
