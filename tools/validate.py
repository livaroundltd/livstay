"""Validate LivStay objects (spec §16).

  python3 tools/validate.py                         # check every fixture behaves as its manifest says
  python3 tools/validate.py Quote my-quote.json --keys keys.json   # check one object of your own
  python3 tools/validate.py Home my-home.json --keys keys.json     # a Home, with its Facts provenance and attestation

Needs: pip install jsonschema cryptography
"""
import datetime as dt, json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from jsonschema import Draft202012Validator, FormatChecker
from livstay_jws import verify, verify_quote, facts_hash, VerifyError
from reconcile import quote_problems, booking_terms_problems

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCHEMA = json.load(open(os.path.join(ROOT, "schemas", "livstay-0.2.schema.json")))


def validator(defname):
    s = {"$schema": SCHEMA["$schema"], "$defs": SCHEMA["$defs"], "$ref": f"#/$defs/{defname}"}
    return Draft202012Validator(s, format_checker=FormatChecker())


def schema_errors(defname, obj):
    return [f"{'/'.join(map(str, e.absolute_path)) or '$'}: {e.message}" for e in validator(defname).iter_errors(obj)]


# §6.2: reviews, ratings, badges and commissioned photos are never Facts. Only member names (reviews, ratings, badges)
# can be checked by a machine; the same rule covers a Fact's text, and photos, which are for people to check.
NOT_FACTS = {"rating", "ratings", "review", "reviews", "review_count", "review_score", "badge", "badges",
             "superhost", "guest_favourite", "guest_favorite"}


def claims_problems(claims):
    """§13.7: an attestation is signed after the confirmation it states, never before."""
    # Compare the exact instant: truncating a fractional confirmed_at to whole seconds would let an attestation
    # signed up to a second before the confirmation pass.
    confirmed = dt.datetime.fromisoformat(claims["confirmed_at"].replace("Z", "+00:00"))
    if claims["iat"] < confirmed.timestamp():
        return [f"iat {claims['iat']} is earlier than confirmed_at {claims['confirmed_at']}"]
    return []


def home_problems(home, jwks=None):
    """Cross-field rules for a Home (§6.2, §6.2.1, §13.7). Returns (stage, problems) or ('valid', [])."""
    facts = home["facts"]
    bad = sorted(k for k in facts if k.lower() in NOT_FACTS)
    if bad:
        return "facts_content", [f"facts.{k}: reviews, ratings, badges and commissioned photos are not Facts (§6.2)" for k in bad]
    missing = sorted(k for k in home.get("facts_provenance", {}) if k not in facts)
    if missing:
        return "provenance", [f"facts_provenance.{k}: names no member of facts (§6.2.1)" for k in missing]
    jws = home.get("facts_attestation")
    if jws is None or jwks is None:
        return "valid", []
    try:
        claims = verify(jws, jwks, "livstay-facts+jws")
    except VerifyError as e:
        return "signature", [f"facts_attestation: {e}"]
    errs = schema_errors("FactsAttestationClaims", claims)
    if errs:
        return "schema", [f"facts_attestation: {x}" for x in errs]
    errs = claims_problems(claims)
    if errs:
        return "claims", [f"facts_attestation: {x}" for x in errs]
    p = []
    if claims["home_id"] != home["home_id"]:
        p.append(f"facts_attestation: home_id {claims['home_id']!r} is not this Home ({home['home_id']!r})")
    if claims["facts_version"] != facts["facts_version"]:
        p.append(f"facts_attestation: facts_version {claims['facts_version']} is not the Home's {facts['facts_version']}")
    if claims["facts_hash"] != facts_hash(facts):
        p.append("facts_attestation: facts_hash does not match the Home's facts")
    return ("attestation_binding", p) if p else ("valid", [])


def check(defname, obj, jwks=None, quote=None, typ=None):
    """Returns (stage, problems): stage is where it first failed, or 'valid'."""
    p = schema_errors(defname, obj)
    if p:
        return "schema", p
    if defname == "Quote":
        if jwks is not None:
            try:
                verify_quote(obj, jwks)
            except VerifyError as e:
                return "signature", [str(e)]
        p = quote_problems(obj)
        if p:
            return "reconcile", p
    if defname == "FactsAttestationClaims":
        p = claims_problems(obj)
        if p:
            return "claims", p
    if defname == "Home":
        stage, p = home_problems(obj, jwks)
        if p:
            return stage, p
    if defname == "HomesPage":
        for i, h in enumerate(obj["homes"]):
            stage, p = home_problems(h, jwks)
            if p:
                return stage, [f"homes/{i}: {x}" for x in p]
    if defname == "BookingOperation" and quote is not None:
        p = booking_terms_problems(obj["terms"]["livstay"], quote)
        if p:
            return "quote_binding", p
    return "valid", []


def run_fixtures():
    F = os.path.join(ROOT, "fixtures", "0.2")
    man = json.load(open(os.path.join(F, "manifest.json")))
    jwks = json.load(open(os.path.join(F, man["keys"])))
    quote = json.load(open(os.path.join(F, man["quote"])))
    failures = 0
    for fx in man["fixtures"]:
        obj = json.load(open(os.path.join(F, fx["file"])))
        if fx.get("jws_map_typ"):
            stage, probs = "valid", []
            for name, jws in obj.items():
                try:
                    payload = verify(jws, jwks, fx["jws_map_typ"])
                except VerifyError as e:
                    stage, probs = "signature", [f"{name}: {e}"]; break
                errs = schema_errors("ReceiptClaims", payload)
                if errs:
                    stage, probs = "schema", [f"{name}: {x}" for x in errs]; break
        else:
            stage, probs = check(fx["def"], obj, jwks, quote)
        ok = stage == fx["expect"]
        failures += not ok
        mark = "ok  " if ok else "FAIL"
        detail = "" if stage == "valid" else f" ({stage}: {probs[0][:160]}{'...' if len(probs[0]) > 160 else ''})"
        print(f"{mark} {fx['file']}: expected {fx['expect']}, got {stage}{detail}")
    print(f"\n{len(man['fixtures']) - failures}/{len(man['fixtures'])} fixtures behave as expected")
    return failures == 0


if __name__ == "__main__":
    if len(sys.argv) >= 3:
        defname, path = sys.argv[1], sys.argv[2]
        jwks = json.load(open(sys.argv[sys.argv.index("--keys") + 1])) if "--keys" in sys.argv else None
        stage, probs = check(defname, json.load(open(path)), jwks)
        print(stage); [print(" -", p) for p in probs]
        sys.exit(stage != "valid")
    sys.exit(0 if run_fixtures() else 1)
