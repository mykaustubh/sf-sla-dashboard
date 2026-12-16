#!/usr/bin/env python3
"""
Case SLA Dashboard - local server.

Serves index.html at http://127.0.0.1:8767/sf-sla and proxies read-only Salesforce
REST calls (Case, CaseMilestone, CaseHistory, EmailMessage) using the OAuth 2.0
Client Credentials flow.

Credentials are looked up in this order and never written to disk by this script:
  1. Entered in the dashboard (Settings) - kept in this process's memory only
  2. Environment variables  SF_CLIENT_ID / SF_CLIENT_SECRET / SF_DOMAIN_URL
  3. A .env file next to this script
  4. macOS Keychain, service "sf-case-dashboard", accounts SF_CLIENT_ID,
     SF_CLIENT_SECRET, SF_DOMAIN_URL

Optional AI case brief (Claude): ANTHROPIC_API_KEY from the same four places
(Keychain account ANTHROPIC_API_KEY). Without it the dashboard uses a
rule-based summary and sentiment instead.

Only the Python standard library is used.

Usage:
  python3 server.py               # real data
  python3 server.py --demo        # sample data, no Salesforce call
  python3 server.py --port 8767
"""
import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
import webbrowser
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
KEYCHAIN_SERVICE = "sf-case-dashboard"
KEYS = ("SF_CLIENT_ID", "SF_CLIENT_SECRET", "SF_DOMAIN_URL")
API_VERSION = os.environ.get("SF_API_VERSION", "62.0")
APP_ID = "sf-sla-dashboard"
VERSION = "2026.12.16-hideowners"  # bump when the page needs new server endpoints
BASE = "/sf-sla"  # every page and API path lives under this prefix

_lock = threading.Lock()
_state = {
    "creds": None,          # dict with the three keys
    "source": None,         # where they came from
    "token": None,          # access token
    "instance_url": None,
    "describe": None,       # cached Case describe (labels/types)
    "acc_describe": None,   # cached Account describe
    "ai_key": None,         # Anthropic key entered in the dashboard (memory only)
    "cases": {},            # last fetched data per case id (memory only, for the AI brief)
    "ai_cache": {},         # AI brief per case id + thread fingerprint (memory only)
    "files": set(),         # file ids that loaded cases reference (only these are served)
}
AI_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5-5")
DEMO = False


# ---------------------------------------------------------------- credentials
def _read_env_file():
    p = HERE / ".env"
    out = {}
    if not p.exists():
        return out
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _read_keychain(name):
    if sys.platform != "darwin":
        return None
    try:
        r = subprocess.run(
            ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", name, "-w"],
            capture_output=True, text=True, timeout=10,
        )
        return r.stdout.strip() or None if r.returncode == 0 else None
    except Exception:
        return None


def _write_keychain(name, value):
    if sys.platform != "darwin":
        raise RuntimeError("Keychain saving works on macOS only.")
    r = subprocess.run(
        ["security", "add-generic-password", "-U", "-s", KEYCHAIN_SERVICE, "-a", name, "-w", value],
        capture_output=True, text=True, timeout=10,
    )
    if r.returncode != 0:
        raise RuntimeError("Keychain refused the save: " + (r.stderr.strip() or "unknown error"))


def _complete(d):
    return d and all(d.get(k) for k in KEYS)


def load_creds():
    """Return (creds, source) from the first complete source, or (None, None)."""
    if _complete(_state["creds"]):
        return _state["creds"], _state["source"]
    env = {k: os.environ.get(k) for k in KEYS}
    if _complete(env):
        return env, "environment variables"
    dot = _read_env_file()
    if _complete(dot):
        return {k: dot[k] for k in KEYS}, ".env file"
    kc = {k: _read_keychain(k) for k in KEYS}
    if _complete(kc):
        return kc, "macOS Keychain"
    return None, None


def load_ai_key():
    """Anthropic key: dashboard (memory) > env > .env > Keychain. Returns (key, source)."""
    if _state["ai_key"]:
        return _state["ai_key"], "entered in dashboard (memory only)"
    if os.environ.get("ANTHROPIC_API_KEY"):
        return os.environ["ANTHROPIC_API_KEY"], "environment variable"
    v = _read_env_file().get("ANTHROPIC_API_KEY")
    if v:
        return v, ".env file"
    v = _read_keychain("ANTHROPIC_API_KEY")
    if v:
        return v, "macOS Keychain"
    return None, None


def normalise_domain(url):
    url = (url or "").strip().rstrip("/")
    if not url:
        return url
    if not url.startswith("http"):
        url = "https://" + url
    # Lightning URLs (*.lightning.force.com) do not serve the OAuth endpoint;
    # map them to the My Domain login host.
    url = re.sub(r"\.lightning\.force\.com$", ".my.salesforce.com", url)
    return url


# --------------------------------------------------------------- salesforce
class SFError(Exception):
    def __init__(self, msg, status=500):
        super().__init__(msg)
        self.status = status


def _http(method, url, data=None, headers=None):
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read().decode() or "null")
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        try:
            body = json.loads(body)
        except Exception:
            pass
        return e.code, body
    except urllib.error.URLError as e:
        raise SFError(f"Could not reach Salesforce: {e.reason}", 502)


def get_token(force=False):
    with _lock:
        if _state["token"] and not force:
            return _state["token"], _state["instance_url"]
        creds, source = load_creds()
        if not creds:
            raise SFError("No Salesforce credentials yet. Open Settings in the dashboard.", 401)
        domain = normalise_domain(creds["SF_DOMAIN_URL"])
        body = urllib.parse.urlencode({
            "grant_type": "client_credentials",
            "client_id": creds["SF_CLIENT_ID"],
            "client_secret": creds["SF_CLIENT_SECRET"],
        }).encode()
        status, data = _http("POST", domain + "/services/oauth2/token", body,
                             {"Content-Type": "application/x-www-form-urlencoded"})
        if status != 200 or not isinstance(data, dict) or "access_token" not in data:
            detail = data.get("error_description") or data.get("error") if isinstance(data, dict) else str(data)[:200]
            raise SFError(f"Salesforce sign-in failed ({status}): {detail}", 401)
        _state["token"] = data["access_token"]
        _state["instance_url"] = data.get("instance_url") or domain
        _state["source"] = _state["source"] or source
        return _state["token"], _state["instance_url"]


def sf_get(path):
    for attempt in (0, 1):
        token, inst = get_token(force=attempt == 1)
        url = path if path.startswith("http") else inst + path
        status, data = _http("GET", url, headers={"Authorization": "Bearer " + token,
                                                    "Accept": "application/json"})
        if status == 401 and attempt == 0:
            continue
        if status >= 400:
            msg = data[0].get("message") if isinstance(data, list) and data else str(data)[:300]
            raise SFError(msg, status)
        return data


def soql(q):
    path = f"/services/data/v{API_VERSION}/query?q=" + urllib.parse.quote(q)
    data = sf_get(path)
    recs = list(data.get("records", []))
    while not data.get("done", True) and data.get("nextRecordsUrl"):
        data = sf_get(data["nextRecordsUrl"])
        recs.extend(data.get("records", []))
    return recs


def soql_first_working(queries, warnings, label):
    """Try queries from richest to simplest; keep the first that runs."""
    last = None
    for q in queries:
        try:
            return soql(q)
        except SFError as e:
            last = e
            if e.status in (401,):
                raise
    warnings.append(f"{label}: {last}")
    return []


def case_describe():
    if _state["describe"] is None:
        d = sf_get(f"/services/data/v{API_VERSION}/sobjects/Case/describe")
        _state["describe"] = [
            {"name": f["name"], "label": f["label"], "type": f["type"], "custom": f["custom"], "rel": f.get("relationshipName")}
            for f in d.get("fields", [])
        ]
    return _state["describe"]


TAMISH = re.compile(r"\bTAM\b|technical account manager|customer success manager|\bCSM\b", re.I)
ID_RE = re.compile(r"\b(500[A-Za-z0-9]{12}(?:[A-Za-z0-9]{3})?)\b")


NUM_RE = re.compile(r"^\s*(?:case(?:\s*(?:number|no\.?|#))?\s*[:#]?\s*)?#?\s*(\d{1,10})\s*$", re.I)


def resolve_case_id(ref):
    """Accepts a Case link (Lightning, Classic, Console or support portal), a Case Id
    (15 or 18 characters, starts with 500) or a Case Number (e.g. 00012345, 12345, "Case #00012345")."""
    ref = (ref or "").strip()
    if not ref:
        raise SFError("Paste a Case link, Case Id (500…) or Case Number.", 400)
    m = NUM_RE.match(ref)
    if m:
        raw = m.group(1)
        variants = sorted({raw, raw.lstrip("0") or "0", raw.zfill(8)})
        inlist = ",".join("'" + v + "'" for v in variants)
        rows = soql(f"SELECT Id FROM Case WHERE CaseNumber IN ({inlist}) LIMIT 1")
        if not rows:
            raise SFError(f"No case with number {raw}, or the integration user can't see it.", 404)
        return rows[0]["Id"]
    m = ID_RE.search(ref)
    if m:
        return m.group(1)
    if "://" in ref or "/" in ref:
        raise SFError("That link has no Case Id in it (500…). Open the case and copy its address, or paste the Case Number.", 400)
    raise SFError("Couldn't read that. Paste a Case link, Case Id (500…) or Case Number.", 400)


def strip_attrs(o):
    if isinstance(o, dict):
        return {k: strip_attrs(v) for k, v in o.items() if k != "attributes"}
    if isinstance(o, list):
        return [strip_attrs(x) for x in o]
    return o


def fetch_case(ref):
    warnings = []
    cid = resolve_case_id(ref)
    safe = re.sub(r"[^A-Za-z0-9]", "", cid)

    # Every field on the record (custom ones included, for Jira/ARR/TAM/Due date)
    rows = soql(f"SELECT FIELDS(ALL) FROM Case WHERE Id = '{safe}' LIMIT 1")
    if not rows:
        raise SFError("Case not found, or the integration user cannot see it.", 404)
    case = strip_attrs(rows[0])

    rel = soql_first_working([
        f"SELECT Owner.Name, Owner.Email, Account.Name, Account.Owner.Name, Contact.Name, Contact.Email, CreatedBy.Name, "
        f"Entitlement.Name, Entitlement.SlaProcess.Name, BusinessHours.Name FROM Case WHERE Id = '{safe}'",
        f"SELECT Owner.Name, Account.Name, Account.Owner.Name, Contact.Name, Contact.Email, CreatedBy.Name FROM Case WHERE Id = '{safe}'",
        f"SELECT Owner.Name, Account.Name, Contact.Name, Contact.Email, CreatedBy.Name FROM Case WHERE Id = '{safe}'",
    ], warnings, "Related names")
    related = strip_attrs(rel[0]) if rel else {}

    milestones = soql_first_working([
        "SELECT Id, MilestoneType.Name, StartDate, TargetDate, CompletionDate, IsCompleted, IsViolated, "
        "TargetResponseInMins, TargetResponseInHrs, TargetResponseInDays, ElapsedTimeInMins, "
        "ActualElapsedTimeInMins, StoppedTimeInMins, TimeRemainingInMins, TimeSinceTargetInMins, BusinessHoursId "
        f"FROM CaseMilestone WHERE CaseId = '{safe}' ORDER BY StartDate",
        "SELECT Id, MilestoneType.Name, StartDate, TargetDate, CompletionDate, IsCompleted, IsViolated, "
        f"TargetResponseInMins FROM CaseMilestone WHERE CaseId = '{safe}' ORDER BY StartDate",
    ], warnings, "Milestones")

    history = soql_first_working([
        "SELECT Id, Field, DataType, OldValue, NewValue, CreatedDate, CreatedBy.Name "
        f"FROM CaseHistory WHERE CaseId = '{safe}' ORDER BY CreatedDate ASC, Id ASC",
    ], warnings, "Case history")

    emails = soql_first_working([
        "SELECT Id, Incoming, MessageDate, FromName, FromAddress, ToAddress, CcAddress, Subject, Status, "
        "HasAttachment, TextBody, HtmlBody "
        f"FROM EmailMessage WHERE ParentId = '{safe}' ORDER BY MessageDate ASC",
        "SELECT Id, Incoming, MessageDate, FromName, FromAddress, ToAddress, Subject, Status, TextBody "
        f"FROM EmailMessage WHERE ParentId = '{safe}' ORDER BY MessageDate ASC",
    ], warnings, "Emails")
    emails = strip_attrs(emails)
    for e in emails:
        body = (e.pop("TextBody", None) or "").strip()
        html = e.pop("HtmlBody", None) or ""
        if html and (not body or "\n" not in body):
            body = html_to_text(html) or body   # plain text without line breaks reads badly
        e["Body"] = body[:60000]
        e["Html"] = rewrite_file_links(html[:600000]) if html else ""
        e["Clean"] = strip_quoted(body)[:12000]
        e["Snippet"] = re.sub(r"\s+", " ", e["Clean"] or body)[:280]

    # Titles of our people who wrote emails (e.g. "Customer Success Architect")
    senders = sorted({(e.get("FromAddress") or "").lower() for e in emails if not e.get("Incoming") and e.get("FromAddress")})
    users = []
    if senders:
        inlist = ",".join("'" + re.sub(r"[^A-Za-z0-9@._+-]", "", a) + "'" for a in senders[:100])
        users = strip_attrs(soql_first_working([f"SELECT Name, Email, Title FROM User WHERE Email IN ({inlist})"], warnings, "Sender titles"))

    # Account record (ARR, Tenant, TAM often live here)
    account, account_fields = {}, []
    acc_id = case.get("AccountId")
    if acc_id:
        acc_rows = soql_first_working([f"SELECT FIELDS(ALL) FROM Account WHERE Id = '{re.sub(r'[^A-Za-z0-9]', '', acc_id)}' LIMIT 1"], warnings, "Account")
        if acc_rows:
            account = strip_attrs(acc_rows[0])
            try:
                if _state["acc_describe"] is None:
                    d = sf_get(f"/services/data/v{API_VERSION}/sobjects/Account/describe")
                    _state["acc_describe"] = [{"name": f["name"], "label": f["label"], "type": f["type"], "custom": f["custom"], "rel": f.get("relationshipName")} for f in d.get("fields", [])]
                account_fields = [f for f in _state["acc_describe"] if f["name"] in account]
            except SFError as ex:
                warnings.append(f"Account field labels: {ex}")

    # Files on the case and on its emails
    ids = [safe] + [re.sub(r"[^A-Za-z0-9]", "", e["Id"]) for e in emails][:150]
    attachments = strip_attrs(soql_first_working([
        "SELECT ContentDocumentId, LinkedEntityId, ContentDocument.Title, ContentDocument.FileExtension, "
        "ContentDocument.FileType, ContentDocument.ContentSize, ContentDocument.CreatedDate, "
        "ContentDocument.LatestPublishedVersionId FROM ContentDocumentLink "
        "WHERE LinkedEntityId IN (" + ",".join("'" + i + "'" for i in ids) + ")",
        "SELECT ContentDocumentId, LinkedEntityId, ContentDocument.Title, ContentDocument.FileExtension, "
        "ContentDocument.ContentSize, ContentDocument.CreatedDate FROM ContentDocumentLink "
        "WHERE LinkedEntityId IN (" + ",".join("'" + i + "'" for i in ids) + ")",
    ], warnings, "Attachments"))
    # Older orgs keep email attachments in the Attachment object instead of Files
    legacy = strip_attrs(soql_first_working([
        "SELECT Id, Name, ContentType, BodyLength, ParentId, CreatedDate FROM Attachment "
        "WHERE ParentId IN (" + ",".join("'" + i + "'" for i in ids) + ")",
    ], warnings, "Email attachments (legacy)"))
    for a in legacy:
        name = a.get("Name") or "file"
        attachments.append({
            "ContentDocumentId": a["Id"], "LinkedEntityId": a.get("ParentId"), "Legacy": True,
            "ContentDocument": {"Title": name.rsplit(".", 1)[0], "FileExtension": name.rsplit(".", 1)[-1] if "." in name else "",
                                "ContentSize": a.get("BodyLength"), "CreatedDate": a.get("CreatedDate"),
                                "ContentType": a.get("ContentType")}})
    # Remember which files this page may fetch through /api/file
    allowed = set()
    for a in attachments:
        allowed.add(a.get("ContentDocumentId"))
        v = (a.get("ContentDocument") or {}).get("LatestPublishedVersionId")
        if v:
            allowed.add(v)
    for e in emails:
        allowed.update(re.findall(r"/sf-sla/api/file\?id=([A-Za-z0-9]{15,18})", e.get("Html") or ""))
    _state["files"].update(x for x in allowed if x)

    try:
        fields = [f for f in case_describe() if f["name"] in case]
    except SFError as e:
        fields = []
        warnings.append(f"Field labels: {e}")

    ref_names = {}
    for obj, rec, flist in (("Case", case, fields), ("Account", account, account_fields)):
        refs = [f for f in flist if f["type"] == "reference" and f.get("rel") and rec.get(f["name"]) and TAMISH.search(f["label"])]
        if refs and rec.get("Id"):
            rid = re.sub(r"[^A-Za-z0-9]", "", rec["Id"])
            rows = soql_first_working([f"SELECT {', '.join(f['rel'] + '.Name' for f in refs)} FROM {obj} WHERE Id = '{rid}'"], warnings, "TAM name")
            if rows:
                for f in refs:
                    nm = (rows[0].get(f["rel"]) or {}).get("Name")
                    if nm:
                        ref_names[f"{obj}.{f['name']}"] = nm

    data = {
        "case": case,
        "related": related,
        "fields": fields,
        "account": account,
        "accountFields": account_fields,
        "refNames": ref_names,
        "users": users,
        "attachments": attachments,
        "milestones": apply_first_response(strip_attrs(milestones), case.get("CreatedDate"), case.get("IsClosed"), case.get("ClosedDate"), emails),
        "businessDayMins": bh_day_minutes([m.get("BusinessHoursId") for m in milestones]),
        "history": strip_attrs(history),
        "emails": emails,
        "instanceUrl": _state["instance_url"],
        "lightningUrl": (_state["instance_url"] or "").replace(".my.salesforce.com", ".lightning.force.com")
        + f"/lightning/r/Case/{cid}/view",
        "fetchedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "warnings": warnings,
        "demo": False,
    }
    _state["cases"][cid] = data
    data["ai"] = _state["ai_cache"].get(ai_fingerprint(data))
    return data


# ---------------------------------------------------------------- overview / accounts / case lists
_overview_cache = {}


_ARR_LABEL = re.compile(r"\bARR\b|annual recurring revenue|recurring revenue", re.I)
_ARR_DOUBT = re.compile(r"competit|previous|prior|target|potential|forecast|expected|\bold\b|lost|churn|delta|change|upsell|%", re.I)
_NUM_TYPES = ("currency", "double", "int", "long")


def account_describe():
    if _state["acc_describe"] is None:
        d = sf_get(f"/services/data/v{API_VERSION}/sobjects/Account/describe")
        _state["acc_describe"] = [{"name": f["name"], "label": f["label"], "type": f["type"], "custom": f["custom"], "rel": f.get("relationshipName")} for f in d.get("fields", [])]
    return _state["acc_describe"]


def arr_candidates():
    """Every number field labelled ARR on Account and Case, with how many records have it filled in.
    The best-filled one wins, so an empty field such as "Competition ARR" is not used by mistake."""
    c = _state.get("arr_cands")
    if c and time.time() - c[0] < 3600:
        return c[1]
    cands = []
    for obj, fields in (("Account", account_describe()), ("Case", case_describe())):
        for f in fields:
            if f["type"] in _NUM_TYPES and _ARR_LABEL.search(f["label"]):
                where = f"{f['name']} != null" + (" AND CreatedDate = LAST_N_DAYS:90" if obj == "Case" else "")
                try:
                    rows = soql(f"SELECT COUNT(Id) c FROM {obj} WHERE {where}")
                    n = int((rows[0] if rows else {}).get("c") or 0)
                except SFError:
                    n = 0
                cands.append({"obj": obj, "name": f["name"], "label": f["label"], "filled": n, "key": f"{obj}.{f['name']}"})
    def score(x):
        s_ = x["filled"]
        if _ARR_DOUBT.search(x["label"]):
            s_ /= 10
        if re.fullmatch(r"\s*(account\s+)?ARR\s*", x["label"], re.I):
            s_ *= 1.5
        return s_
    cands.sort(key=score, reverse=True)
    _state["arr_cands"] = (time.time(), cands)
    return cands


def arr_field(choice=None):
    """The ARR field: the one picked in Settings, else SF_ARR_FIELD, else the best-filled candidate."""
    cands = arr_candidates()
    want = (choice or os.environ.get("SF_ARR_FIELD") or "").strip()
    if want:
        obj, _, name = want.rpartition(".")
        hit = next((c for c in cands if c["name"].lower() == name.lower() and (not obj or c["obj"] == obj)), None)
        if hit:
            return hit
        for o, fields in (("Account", account_describe()), ("Case", case_describe())):
            if obj and o != obj:
                continue
            f = next((f for f in fields if f["name"].lower() == name.lower()), None)
            if f:
                return {"obj": o, "name": f["name"], "label": f["label"], "filled": None, "key": f"{o}.{f['name']}"}
    return cands[0] if cands else None


def account_arr(ids, field, warnings):
    out = {}
    if not field:
        return out
    ids = [i for i in ids if i]
    for k in range(0, len(ids), 200):
        chunk = ",".join("'" + re.sub(r"[^A-Za-z0-9]", "", i) + "'" for i in ids[k:k + 200])
        rows = soql_first_working([f"SELECT Id, {field['name']} FROM Account WHERE Id IN ({chunk})"], warnings, "Account ARR")
        for r in rows:
            out[r["Id"]] = r.get(field["name"])
    return out


_DT_RE = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z$")
_arr_cache = {}


def product_field():
    """The Case field used for the Product filter: SF_PRODUCT_FIELD, else the field labelled Product."""
    fields = case_describe()
    want = os.environ.get("SF_PRODUCT_FIELD")
    if want:
        return next((f for f in fields if f["name"].lower() == want.lower()), None)
    for pat in (r"^product$", r"^product\b", r"product"):
        f = next((f for f in fields if re.search(pat, f["label"], re.I) and f["type"] in ("picklist", "string", "multipicklist")), None)
        if f:
            return f
    return None


def period_where(start, end):
    """SOQL CreatedDate filter for an ISO UTC range; 30 days when none is given."""
    if not (start and _DT_RE.match(start)):
        start = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 30 * 86400))
    out = [f"CreatedDate >= {start}"]
    if end and _DT_RE.match(end):
        out.append(f"CreatedDate < {end}")
    return out, start, end


def sf_minutes(v):
    """Salesforce datetime string -> minutes since the epoch (UTC), or -1."""
    if not v:
        return -1
    try:
        import calendar
        return int(calendar.timegm(time.strptime(str(v)[:19], "%Y-%m-%dT%H:%M:%S")) // 60)
    except Exception:
        return -1


def norm_product(v):
    return re.sub(r"[^a-z0-9]", "", (v or "").lower())


# ---------------------------------------------------------------- hidden ticket owners
# Owners whose tickets are left out everywhere. Kept in hidden_owners.txt next to this file (one name per line;
# git-ignored, so names never reach the repo) and edited from Settings → Hide these ticket owners.
HIDDEN_FILE = HERE / "hidden_owners.txt"
_hidden = {"names": []}


def _clean_name(n):
    return re.sub(r"\s+", " ", str(n)).strip()


def load_hidden():
    try:
        lines = HIDDEN_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    _hidden["names"] = list(dict.fromkeys(_clean_name(x) for x in lines if _clean_name(x) and not x.lstrip().startswith("#")))


def save_hidden(names):
    names = list(dict.fromkeys(_clean_name(x) for x in names if _clean_name(x)))
    HIDDEN_FILE.write_text("# Ticket owners hidden from the dashboard, one per line\n" + "".join(n + "\n" for n in names), encoding="utf-8")
    _hidden["names"] = names


def hidden_set():
    return {n.casefold() for n in _hidden["names"]}


def owner_name(r):
    o = r.get("Owner") or ((r.get("Case") or {}).get("Owner")) or {}
    return o.get("Name") or ""


def visible(rows):
    """Drop rows (Case, or CaseMilestone via Case.Owner) owned by a hidden owner."""
    h = hidden_set()
    if not h:
        return rows
    return [r for r in rows if re.sub(r"\s+", " ", owner_name(r)).strip().casefold() not in h]


def make_pod_of(pods_raw):
    """pods_raw: JSON {"Kaustubh": ["Real Device", ...], ...}. Returns product value -> POD name ("General" when no POD lists it).
    Names are compared without case, spaces or punctuation, and near-misses ("Accessbility" / "Accessibility") still match."""
    import difflib
    try:
        pods = json.loads(pods_raw) if pods_raw else {}
    except Exception:
        pods = {}
    table = [(str(name), {norm_product(p) for p in (prods or []) if norm_product(p)}) for name, prods in pods.items() if str(name).strip()]
    if not table:
        return None
    memo = {}
    def pod_of(value):
        if value in memo:
            return memo[value]
        n = norm_product(value)
        hit = "General"
        if n and value != "(none)":
            hit = next((name for name, norms in table if n in norms), None)
            if not hit:
                best = (0.0, "General")
                for name, norms in table:
                    for x in norms:
                        r = difflib.SequenceMatcher(None, n, x).ratio()
                        if r > best[0]:
                            best = (r, name)
                hit = best[1] if best[0] >= 0.9 else "General"
        memo[value] = hit
        return hit
    return pod_of


def aggregate(rows, prod_name, product, arr_lookup, series=False, pod_of=None, pod=""):
    """Accounts with ticket counts per status, product counts and status totals.
    With series=True also a compact row per ticket for the charts:
    [account#, status#, created (epoch min), closed (epoch min or -1), owner#, priority#, isClosed]."""
    products, acc, n = {}, {}, 0
    kept = []
    for r in rows:
        pv = (r.get(prod_name) if prod_name else None) or "(none)"
        products[pv] = products.get(pv, 0) + 1
        if product and pv != product:
            continue
        if pod and pod_of and pod_of(pv) != pod:
            continue
        n += 1
        kept.append(r)
        aid = r.get("AccountId") or r.get("_acc") or "none"
        a = acc.setdefault(aid, {"id": aid, "name": (r.get("Account") or {}).get("Name") or "(No account)", "total": 0, "open": 0, "byStatus": {}})
        a["total"] += 1
        a["open"] += 0 if r.get("IsClosed") else 1
        st = r.get("Status") or "(blank)"
        a["byStatus"][st] = a["byStatus"].get(st, 0) + 1
    arr = arr_lookup([k for k in acc if k != "none"])
    for k, a in acc.items():
        v = arr.get(k)
        a["arr"] = float(v) if isinstance(v, (int, float)) else None
    totals = {}
    for a in acc.values():
        for st, c in a["byStatus"].items():
            totals[st] = totals.get(st, 0) + c
    out = {
        "accounts": sorted(acc.values(), key=lambda a: (-(a["arr"] or -1), -a["total"])),
        "statuses": [x for x, _ in sorted(totals.items(), key=lambda kv: -kv[1])],
        "openCases": n,
        "products": [{"value": k, "count": c, "pod": pod_of(k) if pod_of else None} for k, c in sorted(products.items(), key=lambda kv: -kv[1])],
    }
    closes = sorted(m for m in ((sf_minutes(r.get("ClosedDate")) - sf_minutes(r.get("CreatedDate"))) for r in kept
                                if r.get("IsClosed") and r.get("ClosedDate") and r.get("CreatedDate")) if m >= 0)
    out["medianCloseMin"] = closes[len(closes) // 2] if closes else None
    out["closedCount"] = len(closes)
    if series:
        aidx = {a["id"]: i for i, a in enumerate(out["accounts"])}
        sidx = {x: i for i, x in enumerate(out["statuses"])}
        owners, oidx, prios, pidx = [], {}, [], {}
        rows_out = []
        for r in kept:
            on = ((r.get("Owner") or {}).get("Name")) or "(unassigned)"
            if on not in oidx:
                oidx[on] = len(owners); owners.append(on)
            pr = r.get("Priority") or "(none)"
            if pr not in pidx:
                pidx[pr] = len(prios); prios.append(pr)
            rows_out.append([aidx.get(r.get("AccountId") or r.get("_acc") or "none", -1), sidx.get(r.get("Status") or "(blank)", -1),
                             sf_minutes(r.get("CreatedDate")), sf_minutes(r.get("ClosedDate")) if r.get("IsClosed") else -1,
                             oidx[on], pidx[pr], 1 if r.get("IsClosed") else 0])
        out["series"] = {"cases": rows_out, "owners": owners, "priorities": prios}
    return out


def prev_window(start, end):
    """The same-length window just before [start, end)."""
    import calendar
    s_ = calendar.timegm(time.strptime(start[:19], "%Y-%m-%dT%H:%M:%S"))
    e_ = calendar.timegm(time.strptime(end[:19], "%Y-%m-%dT%H:%M:%S")) if end else time.time()
    fmt = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
    return fmt(s_ - (e_ - s_)), fmt(s_)


# ---------------------------------------------------------------- SLA targets (set in the dashboard)
# SLA compliance matrix by severity. Units: m = minutes, h = hours, d = working days (business time).
DEFAULT_MATRIX = {
    "Critical": {"fr": "30m", "wa": "2h", "res": "6h"},
    "High":     {"fr": "1h",  "wa": "6h", "res": "2d"},
    "Medium":   {"fr": "8h",  "wa": "2d", "res": "7d"},
    "Low":      {"fr": "24h", "wa": "2d", "res": "30d"},   # resolution: earlier of 30 days or next update
}
SEVERITIES = ["Critical", "High", "Medium", "Low"]
_bh_cache = {}


def parse_targets(raw):
    """The SLA matrix sent by the page (JSON, same shape as DEFAULT_MATRIX); anything missing falls back to the default."""
    m = {k: dict(v) for k, v in DEFAULT_MATRIX.items()}
    try:
        got = json.loads(raw) if isinstance(raw, str) and raw else (raw or {})
        for sev, row in (got or {}).items():
            if sev in m and isinstance(row, dict):
                for k in ("fr", "wa", "res"):
                    if parse_dur(row.get(k)) is not None:
                        m[sev][k] = str(row[k])
    except Exception:
        pass
    return m


def parse_dur(v):
    """"30m" / "2h" / "7d" -> (number, unit)."""
    mm = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(m|min|mins|minutes?|h|hr|hrs|hours?|d|days?|wd|working\s*days?)\s*", str(v or ""), re.I)
    if not mm:
        return None
    u = mm.group(2).lower()
    return float(mm.group(1)), ("m" if u.startswith("m") else "h" if u.startswith("h") else "d")


def severity_of(priority, milestone_name=""):
    """Case priority (or the milestone's name suffix) -> Critical / High / Medium / Low."""
    for txt in (priority, milestone_name):
        t = (txt or "").lower()
        if re.search(r"critical|urgent|blocker|sev(?:erity)?\s*-?\s*1\b|\bp1\b", t):
            return "Critical"
        if re.search(r"\bhigh\b|sev(?:erity)?\s*-?\s*2\b|\bp2\b", t):
            return "High"
        if re.search(r"medium|normal|sev(?:erity)?\s*-?\s*3\b|\bp3\b", t):
            return "Medium"
        if re.search(r"\blow\b|sev(?:erity)?\s*-?\s*4\b|\bp4\b", t):
            return "Low"
    return None


def milestone_kind(name):
    n = (name or "").lower()
    if re.search(r"first\s*response|\bresponse\b", n):
        return "fr"
    if "workaround" in n:
        return "wa"
    if re.search(r"resolution|resolve", n):
        return "res"
    return None


_bh_sched = {}


def bh_load(ids):
    """Fetch BusinessHours schedules: time zone and the working window (start, end minutes) for each weekday."""
    want = [i for i in {i for i in ids if i} if i not in _bh_sched]
    if not want:
        return
    days = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    cols = ", ".join(f"{d}StartTime, {d}EndTime" for d in days)
    inlist = ",".join("'" + re.sub(r"[^A-Za-z0-9]", "", i) + "'" for i in want)
    rows = []
    for q in (f"SELECT Id, TimeZoneSidKey, {cols} FROM BusinessHours WHERE Id IN ({inlist})",
              f"SELECT Id, {cols} FROM BusinessHours WHERE Id IN ({inlist})"):
        try:
            rows = soql(q)
            break
        except SFError:
            rows = []
    def tmin(v):
        hh, mm = str(v)[:5].split(":")
        return int(hh) * 60 + int(mm)
    for r in rows:
        win = []
        for d in days:
            a, b = r.get(f"{d}StartTime"), r.get(f"{d}EndTime")
            if a is None or b is None:
                win.append(None)
                continue
            x, y = tmin(a), tmin(b)
            win.append((0, 1440) if x == y else (x, y if y > x else 1440))
        _bh_sched[r["Id"]] = {"tz": r.get("TimeZoneSidKey") or "UTC", "win": win}
    for i in want:
        _bh_sched.setdefault(i, None)   # unknown: fall back to calendar time


def bh_day_minutes(ids):
    """Length of a working day (minutes) for each BusinessHours record; 1440 for 24-hour days."""
    bh_load(ids)
    out = {}
    for i in ids:
        if not i:
            continue
        sc = _bh_sched.get(i)
        lens = [w[1] - w[0] for w in (sc or {}).get("win", []) if w]
        out[i] = round(sum(lens) / len(lens)) if lens else 1440
    return out


def sf_dt(v):
    """Salesforce datetime text -> aware UTC datetime."""
    import datetime as _dt
    try:
        return _dt.datetime.strptime(str(v)[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=_dt.timezone.utc)
    except Exception:
        return None


def biz_minutes(a, b, bh_id):
    """Business minutes between two aware datetimes under a BusinessHours schedule (calendar minutes if unknown).
    Holidays are not subtracted."""
    import datetime as _dt
    if not a or not b or b <= a:
        return 0.0
    sc = _bh_sched.get(bh_id) if bh_id else None
    if not sc:
        return (b - a).total_seconds() / 60
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(sc["tz"])
    except Exception:
        tz = _dt.timezone.utc
    la, lb = a.astimezone(tz), b.astimezone(tz)
    total, day, n = 0.0, la.date(), 0
    while day <= lb.date() and n < 800:
        w = sc["win"][day.weekday()]
        if w:
            base = _dt.datetime(day.year, day.month, day.day, tzinfo=tz)
            ws, we = base + _dt.timedelta(minutes=w[0]), base + _dt.timedelta(minutes=w[1])
            lo, hi = max(la, ws), min(lb, we)
            if hi > lo:
                total += (hi - lo).total_seconds() / 60
        day += _dt.timedelta(days=1); n += 1
    return total


_AUTO_ACK_SUBJ = re.compile(r"auto(mated|matic)?[- ]?(reply|response|acknowledg)|do not reply|we (have )?received your|"
                            r"(ticket|case|request) (has been|was|is) (created|logged|registered|received)", re.I)
_AUTO_ACK_BODY = re.compile(r"auto(mated|matically generated|matic)[- ](reply|response|message|acknowledg)|please do not reply to this (e-?mail|message)", re.I)


def first_reply(created, emails):
    """First email we sent after the case opened, skipping drafts and instant auto-acknowledgements.
    emails: dicts with Incoming, MessageDate, Subject, Status and optional text."""
    c = sf_dt(created)
    best = None
    for e in emails:
        if e.get("Incoming") or str(e.get("Status")) == "5":      # 5 = draft
            continue
        t = sf_dt(e.get("MessageDate"))
        if not t or not c or t < c:
            continue
        body = (e.get("Clean") or e.get("Snippet") or e.get("TextBody") or "")[:600]
        if (t - c).total_seconds() < 90 or _AUTO_ACK_SUBJ.search(e.get("Subject") or "") or _AUTO_ACK_BODY.search(body) \
                or re.search(r"no-?reply", e.get("FromAddress") or "", re.I):
            continue
        if best is None or t < best:
            best = t
    return best


def apply_first_response(milestones, case_created, is_closed, closed_date, emails):
    """Measure First Response milestones from the email thread (case opened -> our first reply) instead of the
    Salesforce milestone clock, which some flows only complete when the case closes."""
    import datetime as _dt
    bh_load([m.get("BusinessHoursId") for m in milestones])
    reply = first_reply(case_created, emails)
    c = sf_dt(case_created)
    for m in milestones:
        if milestone_kind((m.get("MilestoneType") or {}).get("Name")) != "fr" or not c:
            continue
        bh = m.get("BusinessHoursId")
        if reply:
            m["FirstReplyAt"] = reply.strftime("%Y-%m-%dT%H:%M:%S.000+0000")
            m["FirstReplyMins"] = round(biz_minutes(c, reply, bh), 1)
            m["FirstReplyCalMins"] = round((reply - c).total_seconds() / 60, 1)
            m["FirstReplyDone"] = True
        elif not is_closed:
            now = _dt.datetime.now(_dt.timezone.utc)
            m["FirstReplyMins"] = round(biz_minutes(c, now, bh), 1)
            m["FirstReplyCalMins"] = round((now - c).total_seconds() / 60, 1)
            m["FirstReplyDone"] = False
    return milestones


def mins_val(v):
    """CaseMilestone minute fields come as numbers or as "mmm:ss" text."""
    if v is None or v == "":
        return None
    try:
        return float(v) if not isinstance(v, str) else float(v.split(":")[0])
    except ValueError:
        return None


def target_for(type_name, targets, day_mins, priority=None):
    """Business minutes allowed for this milestone under the matrix, or None."""
    kind, sev = milestone_kind(type_name), severity_of(priority, type_name)
    if not kind or not sev:
        return None
    d = parse_dur(targets.get(sev, {}).get(kind))
    if not d:
        return None
    n, u = d
    return n if u == "m" else n * 60 if u == "h" else n * (day_mins or 1440)


def milestone_state(m, targets, day_mins, priority=None):
    """("met" | "violated" | "open", business minutes elapsed, target minutes) against the dashboard's targets.
    Elapsed time is Salesforce's own business-hours clock for the milestone."""
    tgt = target_for((m.get("MilestoneType") or {}).get("Name"), targets, day_mins, priority if priority is not None else (m.get("Case") or {}).get("Priority"))
    sf_t = mins_val(m.get("TargetResponseInMins"))
    if m.get("FirstReplyMins") is not None and tgt is not None:   # first response measured from the email thread
        el = float(m["FirstReplyMins"])
        if m.get("FirstReplyDone"):
            return ("met" if el <= tgt else "violated"), el, tgt
        return ("violated" if el > tgt else "open"), el, tgt
    elapsed = None
    if m.get("IsCompleted"):
        elapsed = mins_val(m.get("ActualElapsedTimeInMins"))
        if elapsed is None:
            elapsed = mins_val(m.get("ElapsedTimeInMins"))
    if elapsed is None and sf_t is not None:
        since, rem = mins_val(m.get("TimeSinceTargetInMins")), mins_val(m.get("TimeRemainingInMins"))
        if since:
            elapsed = sf_t + since
        elif rem is not None:
            elapsed = max(0.0, sf_t - rem)
    if tgt is None or elapsed is None:   # not one of the three, or no clock: keep Salesforce's verdict
        return ("violated" if m.get("IsViolated") else "met" if m.get("IsCompleted") else "open"), elapsed, sf_t
    if m.get("IsCompleted"):
        return ("met" if elapsed <= tgt else "violated"), elapsed, tgt
    return ("violated" if elapsed > tgt else "open"), elapsed, tgt


def sla_counts(start, end, pf, product, warnings, values=None, targets=None):
    """Milestones met / violated / still running for cases created in the window, per milestone type.
    values: the product values of the selected POD (when a POD rather than one product is chosen)."""
    targets = targets or parse_targets(None)
    key = f"sla|{'~'.join(sorted(hidden_set()))}|{start}|{end}|{product}|{'~'.join(sorted(values)) if values is not None else '*'}|{json.dumps(targets, sort_keys=True)}"
    c = _overview_cache.get(key)
    if c and time.time() - c["at"] < 180:
        return c["rows"]
    where = [f"Case.CreatedDate >= {start}"] + ([f"Case.CreatedDate < {end}"] if end else [])
    if product and pf:
        where.append(f"Case.{pf['name']} = null" if product == "(none)" else f"Case.{pf['name']} = '{soql_text(product)}'")
    elif values is not None and pf:
        real = [v for v in values if v != "(none)"]
        parts = ([f"Case.{pf['name']} IN (" + ",".join("'" + soql_text(v) + "'" for v in real) + ")"] if real else []) \
            + ([f"Case.{pf['name']} = null"] if "(none)" in values else [])
        if not parts:
            return []
        where.append("(" + " OR ".join(parts) + ")")
    w = " AND ".join(where)
    # one row per milestone, so each can be judged against the dashboard's targets
    rows = soql_first_working([
        f"SELECT CaseId, MilestoneType.Name, Case.Priority, Case.CreatedDate, Case.IsClosed, Case.Owner.Name, IsCompleted, IsViolated, TargetResponseInMins, ElapsedTimeInMins, ActualElapsedTimeInMins, "
        f"TimeRemainingInMins, TimeSinceTargetInMins, BusinessHoursId FROM CaseMilestone WHERE {w}",
        f"SELECT CaseId, MilestoneType.Name, Case.Priority, Case.CreatedDate, Case.IsClosed, Case.Owner.Name, IsCompleted, IsViolated, TargetResponseInMins, ElapsedTimeInMins, BusinessHoursId FROM CaseMilestone WHERE {w}",
        f"SELECT CaseId, MilestoneType.Name, Case.Priority, Case.CreatedDate, Case.IsClosed, IsCompleted, IsViolated, TargetResponseInMins, ElapsedTimeInMins, BusinessHoursId FROM CaseMilestone WHERE {w}",
    ], warnings, "SLA milestones")
    if hidden_set() and rows and not any(owner_name(r) for r in rows):   # owner not readable through the milestone: look it up on the cases
        ids = list({r["CaseId"] for r in rows if r.get("CaseId")})
        own = {}
        for i in range(0, len(ids), 200):
            chunk = ",".join(f"'{x}'" for x in ids[i:i + 200])
            for c in soql(f"SELECT Id, Owner.Name FROM Case WHERE Id IN ({chunk})"):
                own[c["Id"]] = c.get("Owner")
        for r in rows:
            r.setdefault("Case", {})["Owner"] = own.get(r.get("CaseId"))
    rows = visible(rows)
    days = bh_day_minutes([r.get("BusinessHoursId") for r in rows])
    # First Response comes from the email thread: our first outgoing email after the case opened
    fr_rows = [r for r in rows if milestone_kind((r.get("MilestoneType") or {}).get("Name")) == "fr" and r.get("CaseId")]
    if fr_rows:
        case_w = w.replace("Case.", "")
        mails = {}
        try:
            for e in soql("SELECT ParentId, MessageDate, Subject, Status, Incoming, FromAddress FROM EmailMessage WHERE Incoming = false "
                          f"AND ParentId IN (SELECT Id FROM Case WHERE {case_w}) ORDER BY MessageDate ASC"):
                mails.setdefault(e.get("ParentId"), []).append(e)
        except SFError as ex:
            warnings.append(f"First replies: {ex}")
            mails = None
        if mails is not None:
            for r in fr_rows:
                cs = r.get("Case") or {}
                apply_first_response([r], cs.get("CreatedDate"), cs.get("IsClosed"), None, mails.get(r["CaseId"], []))
    by = {}
    for r in rows:
        nm = (r.get("MilestoneType") or {}).get("Name") or "Milestone"
        pr = (r.get("Case") or {}).get("Priority")
        state, el, tg = milestone_state(r, targets, days.get(r.get("BusinessHoursId")), pr)
        sev = severity_of(pr, nm) or "Other"
        x = by.setdefault((nm, sev), {"type": nm, "sev": sev, "kind": milestone_kind(nm), "met": 0, "violated": 0, "open": 0, "cases": []})
        x["violated" if state == "violated" else state] += 1
        if r.get("CaseId"):   # for the click-through ticket list: [case id, m/v/o, elapsed, target] (business minutes)
            x["cases"].append([r["CaseId"], state[0], None if el is None else round(el), None if tg is None else round(tg)])
    out = sorted(by.values(), key=lambda x: -(x["met"] + x["violated"] + x["open"]))
    _overview_cache[key] = {"at": time.time(), "rows": out}
    return out


def overview(start=None, end=None, product="", scope="all", refresh=False, arr=None, pods_raw="", pod="", targets_raw=""):
    targets = parse_targets(targets_raw)
    pod_of = make_pod_of(pods_raw)
    pod = pod if pod_of else ""
    where, start, end = period_where(start, end)
    if scope == "open":
        where.append("IsClosed = false")
    key = ("|".join(where))
    warnings = []
    try:
        pf = product_field()
    except SFError as e:
        pf = None
        warnings.append(f"Case fields: {e}")
    try:
        field = arr_field(arr)
    except SFError as e:
        field = None
        warnings.append(f"ARR fields: {e}")
    if not field:
        warnings.append("No ARR field found on Account or Case. Set SF_ARR_FIELD to its API name, or pick one in Settings.")
    case_arr = field["name"] if field and field["obj"] == "Case" else None
    key += "|" + (case_arr or "")
    cached = _overview_cache.get(key) if isinstance(_overview_cache.get(key), dict) else None
    if refresh or not cached or time.time() - cached["at"] > 180:
        extra = (f", {pf['name']}" if pf else "") + (f", {case_arr}" if case_arr else "")
        rows = soql(f"SELECT Id, AccountId, Account.Name, Status, IsClosed, CreatedDate, ClosedDate, Priority, Owner.Name{extra} FROM Case WHERE "
                    + " AND ".join(where) + " ORDER BY CreatedDate DESC")
        cached = {"at": time.time(), "rows": rows}
        _overview_cache[key] = cached
    # the same-length window before, for "vs previous period"
    pstart, pend = prev_window(start, end)
    pkey = f"prev2|{pstart}|{pend}|{scope}|{case_arr or ''}"
    pc = _overview_cache.get(pkey)
    if refresh or not pc or time.time() - pc["at"] > 600:
        extra = (f", {pf['name']}" if pf else "") + (f", {case_arr}" if case_arr else "")
        pw = [f"CreatedDate >= {pstart}", f"CreatedDate < {pend}"] + (["IsClosed = false"] if scope == "open" else [])
        try:
            prow = soql(f"SELECT Id, AccountId, Status, IsClosed, CreatedDate, ClosedDate, Owner.Name{extra} FROM Case WHERE " + " AND ".join(pw) + " ORDER BY CreatedDate DESC")
        except SFError as e:
            prow = []
            warnings.append(f"Previous period: {e}")
        pc = {"at": time.time(), "rows": prow}
        _overview_cache[pkey] = pc

    if case_arr:   # ARR stored on the case: use the newest case's value per account
        per_acc = {}
        for r in cached["rows"]:
            v = r.get(case_arr)
            if r.get("AccountId") and isinstance(v, (int, float)) and r["AccountId"] not in per_acc:
                per_acc[r["AccountId"]] = v
        lookup = lambda ids: {i: per_acc.get(i) for i in ids}
    else:
        def lookup(ids):
            fk = field["name"] if field else ""
            missing = [i for i in ids if (fk, i) not in _arr_cache or time.time() - _arr_cache[(fk, i)][1] > 900]
            if missing:
                got = account_arr(missing, field, warnings)
                for i in missing:
                    _arr_cache[(fk, i)] = (got.get(i), time.time())
            return {i: _arr_cache[(fk, i)][0] for i in ids}

    if case_arr:   # previous-period accounts may only have ARR on their older cases
        for r in pc["rows"]:
            v = r.get(case_arr)
            if r.get("AccountId") and isinstance(v, (int, float)) and r["AccountId"] not in per_acc:
                per_acc[r["AccountId"]] = v
    pname = pf["name"] if pf else None
    cur_rows, prev_rows = visible(cached["rows"]), visible(pc["rows"])
    data = aggregate(cur_rows, pname, product, lookup, series=True, pod_of=pod_of, pod=pod)
    prev = aggregate(prev_rows, pname, product, lookup, pod_of=pod_of, pod=pod)
    pod_values = None
    if pod and not product and pname:
        pod_values = sorted({(r.get(pname) or "(none)") for r in cur_rows + prev_rows if pod_of((r.get(pname) or "(none)")) == pod})
    data["prev"] = {"start": pstart, "end": pend, "openCases": prev["openCases"], "medianCloseMin": prev["medianCloseMin"],
                    "accounts": [{"arr": a["arr"], "total": a["total"], "byStatus": a["byStatus"]} for a in prev["accounts"]]}
    try:
        data["sla"] = sla_counts(start, end, pf, product, warnings, pod_values, targets)
        data["prevSla"] = [{k: v for k, v in x.items() if k != "cases"} for x in sla_counts(pstart, pend, pf, product, warnings, pod_values, targets)]
        data["slaTargets"] = targets
    except SFError as e:
        warnings.append(f"SLA milestones: {e}")
    try:
        cands = arr_candidates()
    except SFError:
        cands = []
    data.update(pod=pod, arrField=field, arrCandidates=cands, productField=pf, period={"start": start, "end": end}, scope=scope, product=product,
                generatedAt=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(cached["at"])), warnings=warnings)
    if not pf:
        warnings.append("No Product field found on Case. Set SF_PRODUCT_FIELD to its API name to use the Product filter.")
    return data


def soql_text(v):
    return v.replace("\\", "\\\\").replace("'", "\\'")


def account_search(q, arr=None):
    q = (q or "").strip()
    if len(q) < 2:
        raise SFError("Type at least 2 letters of the account name.", 400)
    warnings = []
    like = soql_text(q).replace("%", "\\%").replace("_", "\\_")
    try:
        field = arr_field(arr)
    except SFError:
        field = None
    acc_f = field["name"] if field and field["obj"] == "Account" else None
    case_f = field["name"] if field and field["obj"] == "Case" else None
    extra = f", {acc_f}" if acc_f else ""
    rows = soql(f"SELECT Id, Name{extra} FROM Account WHERE Name LIKE '%{like}%' ORDER BY Name LIMIT 25")
    ids = [r["Id"] for r in rows]
    counts, case_vals = {}, {}
    if ids:
        inlist = ",".join("'" + i + "'" for i in ids)
        if case_f:
            for r in soql(f"SELECT AccountId, {case_f} FROM Case WHERE AccountId IN ({inlist}) AND {case_f} != null ORDER BY CreatedDate DESC LIMIT 2000"):
                case_vals.setdefault(r["AccountId"], r.get(case_f))
        for r in visible(soql(f"SELECT AccountId, Status, Owner.Name FROM Case WHERE IsClosed = false AND AccountId IN ({inlist})")):
            c = counts.setdefault(r["AccountId"], {"total": 0, "byStatus": {}})
            c["total"] += 1
            c["byStatus"][r["Status"]] = c["byStatus"].get(r["Status"], 0) + 1
    out = []
    for r in rows:
        v = r.get(acc_f) if acc_f else (case_vals.get(r["Id"]) if case_f else None)
        c = counts.get(r["Id"], {"total": 0, "byStatus": {}})
        out.append({"id": r["Id"], "name": r["Name"], "arr": float(v) if isinstance(v, (int, float)) else None, **c})
    return {"accounts": out, "warnings": warnings}


def case_list(account, status=None, scope="open", start=None, end=None, product="", pods_raw="", pod=""):
    pod_of = make_pod_of(pods_raw) if pod else None
    aid = re.sub(r"[^A-Za-z0-9]", "", account or "")
    where = ["AccountId = null" if aid in ("", "none") else f"AccountId = '{aid}'"]
    if start or end:
        where += period_where(start, end)[0]
    if scope != "all":
        where.append("IsClosed = false")
    if status:
        where.append(f"Status = '{soql_text(status)}'")
    pf = None
    if product or pod_of:
        try:
            pf = product_field()
        except SFError:
            pf = None
        if pf and product:
            where.append(f"{pf['name']} = '{soql_text(product)}'" if product != "(none)" else f"{pf['name']} = null")
    by_pod = bool(pod_of and pf and not product)
    rows = soql_first_working([
        "SELECT Id, CaseNumber, Subject, Status, Priority, CreatedDate, LastModifiedDate, IsClosed, ClosedDate, "
        "Owner.Name, Contact.Name, Account.Name" + (f", {pf['name']}" if by_pod else "") + " FROM Case WHERE " + " AND ".join(where) +
        f" ORDER BY IsClosed ASC, CreatedDate DESC LIMIT {2000 if by_pod else 300}",
    ], [], "Cases")
    rows = visible(rows)
    if by_pod:   # keep only this POD's products
        rows = [r for r in rows if pod_of(r.get(pf["name"]) or "(none)") == pod][:300]
    return {"cases": strip_attrs(rows)}


def cases_by_id(ids):
    """Case rows (same shape as case_list) for the given Ids, e.g. the tickets behind an SLA matrix cell."""
    out = []
    for i in range(0, len(ids), 200):
        chunk = ",".join(f"'{x}'" for x in ids[i:i + 200])
        out += soql("SELECT Id, CaseNumber, Subject, Status, Priority, CreatedDate, LastModifiedDate, IsClosed, ClosedDate, "
                    f"Owner.Name, Contact.Name, Account.Name, AccountId FROM Case WHERE Id IN ({chunk})")
    return {"cases": strip_attrs(visible(out))}


# ---------------------------------------------------------------- text helpers
def html_to_text(html):
    t = re.sub(r"(?is)<(script|style).*?</\1>", "", html)
    t = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>|</tr>", "\n", t)
    t = re.sub(r"<[^>]+>", "", t)
    for a, b in (("&nbsp;", " "), ("&amp;", "&"), ("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'), ("&#39;", "'")):
        t = t.replace(a, b)
    return re.sub(r"\n{3,}", "\n\n", t).strip()


_FILE_LINK_RE = re.compile(
    r"""(?:https?://[^"'\s>]*)?/(?:servlet/servlet\.FileDownload\?file=|sfc/servlet\.shepherd/version/download/|"""
    r"""sfc/servlet\.shepherd/document/download/)((?:068|069|00P)[A-Za-z0-9]{12,15})[^"'\s>]*""")


def rewrite_file_links(html):
    """Point Salesforce-hosted inline images at this server, which fetches them with the API token."""
    return _FILE_LINK_RE.sub(lambda m: "/sf-sla/api/file?id=" + m.group(1), html)


def sf_get_bytes(path):
    for attempt in (0, 1):
        token, inst = get_token(force=attempt == 1)
        req = urllib.request.Request(inst + path, headers={"Authorization": "Bearer " + token})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return r.read(), r.headers.get("Content-Type") or "application/octet-stream"
        except urllib.error.HTTPError as e:
            if e.code == 401 and attempt == 0:
                continue
            raise SFError(f"File download failed ({e.code})", e.code)
        except urllib.error.URLError as e:
            raise SFError(f"Could not reach Salesforce: {e.reason}", 502)


_file_cache = {}


def fetch_file(fid):
    """Bytes + content type for a ContentDocument (069), ContentVersion (068) or Attachment (00P)."""
    if fid in _file_cache:
        return _file_cache[fid]
    v = f"/services/data/v{API_VERSION}"
    if fid.startswith("00P"):
        meta = sf_get(f"{v}/sobjects/Attachment/{fid}?fields=Name,ContentType")
        data, ctype = sf_get_bytes(f"{v}/sobjects/Attachment/{fid}/Body")
        out = (data, meta.get("ContentType") or ctype, meta.get("Name") or fid)
    else:
        if fid.startswith("069"):
            doc = sf_get(f"{v}/sobjects/ContentDocument/{fid}?fields=LatestPublishedVersionId")
            fid = doc["LatestPublishedVersionId"]
        meta = sf_get(f"{v}/sobjects/ContentVersion/{fid}?fields=Title,FileExtension,FileType")
        data, ctype = sf_get_bytes(f"{v}/sobjects/ContentVersion/{fid}/VersionData")
        name = (meta.get("Title") or fid) + ("." + meta["FileExtension"] if meta.get("FileExtension") else "")
        out = (data, guess_type(name) or ctype, name)
    if len(out[0]) <= 15 * 1024 * 1024:
        _file_cache[fid] = out
    return out


def guess_type(name):
    import mimetypes
    return mimetypes.guess_type(name)[0]


_QUOTE_MARKERS = [
    r"^\s*On .{0,300}?wrote:\s*$",
    r"-{2,}\s*Original Message\s*-{2,}",
    r"^\s*From:\s.+\n\s*(Sent|Date):\s",
    r"_{8,}\s*From:\s",
    r"From:\s[^\n]{1,200}?\sSent:\s",
    r"^\s*_{8,}\s*$",
    r"ref:_[A-Za-z0-9._:]+:ref",
]


def strip_quoted(body):
    """Drop the quoted earlier thread that email clients append under a reply."""
    if not body:
        return ""
    cut = len(body)
    for pat in _QUOTE_MARKERS:
        m = re.search(pat, body, re.M | re.S)
        if m and m.start() > 0:
            cut = min(cut, m.start())
    text = body[:cut]
    text = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith(">"))
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text or body.strip()


# ---------------------------------------------------------------- AI brief
def ai_fingerprint(data):
    em = data.get("emails") or []
    last = em[-1]["MessageDate"] if em else ""
    return f'{data["case"].get("Id")}|{len(em)}|{last}|{data["case"].get("Status")}'


AI_PROMPT = """You are helping a support engineer at LambdaTest (TestMu AI) understand one customer support case.
Read the case data and email thread below and reply with ONLY a JSON object, no prose, in this shape:
{
 "problem": "1-2 sentences: what the customer reported, in plain words",
 "rootCause": "1-2 sentences on the cause if the thread establishes it; otherwise say it is not established yet",
 "whereItStands": "1-2 sentences: latest state, who owes the next reply, and any commitment made",
 "nextStep": "1 sentence: the single most useful next action for our team",
 "sentiment": {"color": "green|yellow|red", "label": "2-4 words", "reasons": ["short reason", "..."]},
 "closeSignal": true or false,
 "closeSignalText": "if closeSignal, one sentence saying who agreed to close and when; else empty",
 "messages": [{"id": "<email Id>", "color": "green|yellow|red"}]
}
Sentiment means how the CUSTOMER feels about the support experience right now:
green = satisfied or neutral and cooperative; yellow = impatient, repeated follow-ups, mild frustration, or risk signals;
red = angry, escalating, threatening churn, or blocked in production. Weigh recent customer messages most.
"messages" must contain one entry per customer (incoming) email. Use only facts from the data. Write plain English."""


def ai_brief(cid, force=False, targets_raw=None):
    targets = parse_targets(targets_raw)
    data = _state["cases"].get(cid)
    if not data:
        raise SFError("Load the case first.", 400)
    fp = ai_fingerprint(data) + "|" + json.dumps(targets, sort_keys=True)
    if not force and fp in _state["ai_cache"]:
        return _state["ai_cache"][fp]
    key, _src = load_ai_key()
    if not key:
        raise SFError("No Anthropic API key. Add ANTHROPIC_API_KEY in Settings, .env or the Keychain.", 400)
    c = data["case"]
    rel = data.get("related") or {}
    lines = [
        f"Case {c.get('CaseNumber')} | Subject: {c.get('Subject')}",
        f"Status: {c.get('Status')} | Priority: {c.get('Priority')} | Origin: {c.get('Origin')} | Opened: {c.get('CreatedDate')}",
        f"Account: {(rel.get('Account') or {}).get('Name')} | Contact: {(rel.get('Contact') or {}).get('Name')} | Owner: {(rel.get('Owner') or {}).get('Name')}",
        "Milestones: " + "; ".join(
            f"{(m.get('MilestoneType') or {}).get('Name')}: "
            + {"violated": "violated", "met": "met", "open": "still running"}[milestone_state(m, targets, (data.get("businessDayMins") or {}).get(m.get("BusinessHoursId")), c.get("Priority"))[0]]
            for m in data.get("milestones") or []),
        "", "EMAIL THREAD (oldest first):",
    ]
    budget, blocks = 90000, []
    for e in reversed(data.get("emails") or []):  # newest first, so trimming drops the oldest
        block = (f"--- Id {e['Id']} | {'CUSTOMER' if e.get('Incoming') else 'SUPPORT'} | {e.get('MessageDate')} | "
                 f"{e.get('FromName') or e.get('FromAddress')}\n{(e.get('Clean') or e.get('Snippet') or '')[:4000]}")
        if len(block) > budget:
            break
        budget -= len(block)
        blocks.append(block)
    prompt = "\n".join(lines + list(reversed(blocks)))
    body = json.dumps({
        "model": AI_MODEL, "max_tokens": 1500,
        "system": AI_PROMPT,
        "messages": [{"role": "user", "content": prompt}],
    }).encode()
    status, resp = _http("POST", "https://api.anthropic.com/v1/messages", body, {
        "x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    if status != 200:
        msg = (resp.get("error") or {}).get("message") if isinstance(resp, dict) else str(resp)[:200]
        raise SFError(f"Claude API error ({status}): {msg}", 502)
    text = "".join(b.get("text", "") for b in resp.get("content", []) if b.get("type") == "text")
    m = re.search(r"\{.*\}", text, re.S)
    try:
        out = json.loads(m.group(0) if m else text)
    except Exception:
        raise SFError("Claude returned something that isn't JSON. Try Regenerate.", 502)
    out["model"] = AI_MODEL
    out["generatedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    out["customerEmails"] = sum(1 for e in data.get("emails") or [] if e.get("Incoming"))
    _state["ai_cache"][fp] = out
    return out


# ---------------------------------------------------------------- http server
class Handler(BaseHTTPRequestHandler):
    server_version = "CaseSLADashboard/1.0"

    def log_message(self, fmt, *args):  # keep the console quiet; never log bodies
        sys.stderr.write("%s %s\n" % (self.command, self.path.split("?")[0]))

    def _send(self, status, obj=None, ctype="application/json", raw=None):
        body = raw if raw is not None else json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _local_only(self):
        # Refuse cross-site calls: only the dashboard page itself may call the API.
        origin = self.headers.get("Origin")
        host = self.headers.get("Host", "")
        if origin and urllib.parse.urlparse(origin).netloc != host:
            self._send(403, {"error": "Cross-origin request refused."})
            return False
        return True

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == "/__app":
            return self._send(200, {"app": APP_ID, "version": VERSION})
        if u.path in ("/", "/index.html"):
            self.send_response(302)
            self.send_header("Location", BASE)
            self.end_headers()
            return
        if u.path in (BASE, BASE + "/", BASE + "/index.html"):
            return self._send(200, raw=(HERE / "index.html").read_bytes(), ctype="text/html; charset=utf-8")
        if not self._local_only():
            return
        if u.path == BASE + "/api/status":
            creds, source = (None, "demo data") if DEMO else load_creds()
            return self._send(200, {
                "demo": DEMO,
                "version": VERSION,
                "configured": DEMO or bool(creds),
                "source": source,
                "domain": normalise_domain(creds["SF_DOMAIN_URL"]) if creds else None,
                "keychainAvailable": sys.platform == "darwin",
                "aiConfigured": DEMO or bool(load_ai_key()[0]),
                "aiSource": "demo data" if DEMO else load_ai_key()[1],
                "aiModel": AI_MODEL,
                "hiddenOwners": _hidden["names"],
            })
        if u.path == BASE + "/api/cases-by-id":
            ids = [re.sub(r"[^A-Za-z0-9]", "", i) for i in urllib.parse.parse_qs(u.query).get("ids", [""])[0].split(",")]
            ids = [i for i in dict.fromkeys(ids) if i][:600]
            try:
                if DEMO:
                    want = set(ids)
                    return self._send(200, {"cases": [c for c in visible(demo_overview()["cases"]) if c["Id"] in want]})
                return self._send(200, cases_by_id(ids))
            except SFError as e:
                return self._send(e.status if 400 <= e.status < 600 else 500, {"error": str(e)})
        if u.path in (BASE + "/api/overview", BASE + "/api/account-search", BASE + "/api/cases"):
            q = urllib.parse.parse_qs(u.query)
            g = lambda k: q.get(k, [""])[0]
            try:
                if DEMO:
                    demo = demo_overview()
                    demo = {**demo, "cases": visible(demo["cases"])}
                    st_, en_ = g("start"), g("end")
                    dpod_of = make_pod_of(g("pods")); dpod = g("pod") if dpod_of else ""
                    inper = lambda c: (not st_ or c["CreatedDate"][:19] >= st_[:19]) and (not en_ or c["CreatedDate"][:19] < en_[:19])
                    if u.path.endswith("/overview"):
                        rows = [c for c in demo["cases"] if inper(c) and (g("scope") != "open" or not c["IsClosed"])]
                        arrs = {a["id"]: a["arr"] for a in demo["accounts"]}
                        look = lambda ids: {i: arrs.get(i) for i in ids}
                        data = aggregate(rows, "Product__c", g("product"), look, series=True, pod_of=dpod_of, pod=dpod)
                        ps, pe = prev_window(st_ or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 30 * 86400)), en_ or None)
                        prow = [c for c in demo["cases"] if ps[:19] <= c["CreatedDate"][:19] < pe[:19]]
                        prev = aggregate(prow, "Product__c", g("product"), look, pod_of=dpod_of, pod=dpod)
                        data["prev"] = {"start": ps, "end": pe, "openCases": prev["openCases"], "medianCloseMin": prev["medianCloseMin"],
                                        "accounts": [{"arr": a["arr"], "total": a["total"], "byStatus": a["byStatus"]} for a in prev["accounts"]]}
                        def demo_sla(rs, seed):
                            import random as _r
                            rr = _r.Random(seed); by = {}
                            tg = parse_targets(g("slat"))
                            for c in rs:
                                sev = c["Priority"]
                                for kind, nm, vr in (("fr", "First Response", .08), ("wa", "Workaround", .2), ("res", "Resolution", .26)):
                                    if kind != "fr" and rr.random() > .8:
                                        continue
                                    t = target_for(f"{nm} - {sev}", tg, 540, sev) or 480
                                    u_ = rr.random()
                                    st = "open" if (not c["IsClosed"] and u_ < .25) else "violated" if u_ < .25 + vr else "met"
                                    el = t * (rr.uniform(1.05, 3) if st == "violated" else rr.uniform(.1, .95))
                                    x = by.setdefault((nm, sev), {"type": f"{nm} - {sev}", "sev": sev, "kind": kind, "met": 0, "violated": 0, "open": 0, "cases": []})
                                    x[st] += 1; x["cases"].append([c["Id"], st[0], round(el), round(t)])
                            return list(by.values())
                        pk = lambda c: (not g("product") or c["Product__c"] == g("product")) and (not dpod or dpod_of(c["Product__c"]) == dpod)
                        data["sla"] = demo_sla([c for c in rows if pk(c)], 1)
                        data["prevSla"] = [{k: v for k, v in x.items() if k != "cases"} for x in demo_sla([c for c in prow if pk(c)], 2)]
                        data["pod"] = dpod
                        data.update(arrField={"obj": "Account", "name": "ARR__c", "label": "ARR", "key": "Account.ARR__c"},
                                    arrCandidates=[{"obj": "Account", "name": "ARR__c", "label": "ARR", "filled": 24, "key": "Account.ARR__c"},
                                                   {"obj": "Account", "name": "Competition_ARR__c", "label": "Competition ARR", "filled": 3, "key": "Account.Competition_ARR__c"}], productField={"name": "Product__c", "label": "Product"},
                                    period={"start": st_, "end": en_}, scope=g("scope") or "all", product=g("product"),
                                    generatedAt=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), warnings=[])
                        return self._send(200, data)
                    if u.path.endswith("/account-search"):
                        t = g("q").lower()
                        rows = [c for c in demo["cases"] if not c["IsClosed"]]
                        arrs = {a["id"]: a["arr"] for a in demo["accounts"]}
                        agg = aggregate(rows, None, "", lambda ids: {i: arrs.get(i) for i in ids})
                        found = [a for a in demo["accounts"] if t in a["name"].lower()][:25]
                        byid = {a["id"]: a for a in agg["accounts"]}
                        return self._send(200, {"accounts": [{**a, **{k: byid.get(a["id"], {}).get(k, 0 if k != "byStatus" else {}) for k in ("total", "byStatus")}} for a in found], "warnings": []})
                    cs = [c for c in demo["cases"] if c["_acc"] == g("account") and (g("scope") == "all" or not c["IsClosed"])
                          and (not g("status") or c["Status"] == g("status")) and inper(c) and (not g("product") or c["Product__c"] == g("product"))
                          and (not dpod or dpod_of(c["Product__c"]) == dpod)]
                    return self._send(200, {"cases": cs})
                if u.path.endswith("/overview"):
                    return self._send(200, overview(g("start"), g("end"), g("product"), g("scope") or "all", bool(g("refresh")), g("arr") or None, g("pods"), g("pod"), g("slat")))
                if u.path.endswith("/account-search"):
                    return self._send(200, account_search(g("q"), g("arr") or None))
                return self._send(200, case_list(g("account"), g("status") or None, g("scope") or "open", g("start"), g("end"), g("product"), g("pods"), g("pod")))
            except SFError as e:
                return self._send(e.status if 400 <= e.status < 600 else 500, {"error": str(e)})
        if u.path == BASE + "/api/file":
            q = urllib.parse.parse_qs(u.query)
            fid = re.sub(r"[^A-Za-z0-9]", "", q.get("id", [""])[0])
            if DEMO:
                svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="640" height="360"><rect width="100%" height="100%" fill="#e8eef7"/>'
                       f'<text x="50%" y="50%" font-family="sans-serif" font-size="22" fill="#44546a" text-anchor="middle">Demo image {fid}</text></svg>').encode()
                return self._send(200, raw=svg, ctype="image/svg+xml")
            if fid not in _state["files"]:
                return self._send(404, {"error": "Unknown file. Load its case first."})
            try:
                data, ctype, name = fetch_file(fid)
            except SFError as e:
                return self._send(e.status if 400 <= e.status < 600 else 500, {"error": str(e)})
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "private, max-age=3600")
            self.send_header("X-Content-Type-Options", "nosniff")
            disp = "attachment" if q.get("download") else "inline"
            safe_name = re.sub(r'[^A-Za-z0-9._ -]', "_", name)
            self.send_header("Content-Disposition", f'{disp}; filename="{safe_name}"')
            # Never let a served file run script in this origin (e.g. an SVG or HTML attachment)
            self.send_header("Content-Security-Policy", "default-src 'none'; img-src data:; style-src 'unsafe-inline'; media-src 'self'; sandbox")
            self.end_headers()
            self.wfile.write(data)
            return
        if u.path == BASE + "/api/case":
            ref = urllib.parse.parse_qs(u.query).get("ref", [""])[0]
            try:
                if DEMO:
                    data = json.loads((HERE / "demo_case.json").read_text())
                    data["demo"] = True
                    data["ai"] = None
                    data["businessDayMins"] = {"01mdemo": 540}   # demo: 9-hour working day
                    _bh_sched.setdefault("01mdemo", {"tz": "Asia/Kolkata", "win": [(600, 1140)] * 5 + [None, None]})
                    apply_first_response(data["milestones"], data["case"].get("CreatedDate"), data["case"].get("IsClosed"), None, data["emails"])
                    hit = next((c for c in demo_overview()["cases"] if c["CaseNumber"] == re.sub(r"\D", "", ref).zfill(8)), None)
                    if hit:  # make the sample case look like the one clicked in the list
                        data["case"].update(CaseNumber=hit["CaseNumber"], Subject=hit["Subject"], Status=hit["Status"], Priority=hit["Priority"],
                                            AccountId=hit["_acc"], IsClosed=hit["IsClosed"])
                        data["related"]["Account"]["Name"] = hit["Account"]["Name"]
                        data["account"]["Name"] = hit["Account"]["Name"]
                    return self._send(200, data)
                return self._send(200, fetch_case(ref))
            except SFError as e:
                return self._send(e.status if 400 <= e.status < 600 else 500, {"error": str(e)})
            except Exception as e:  # pragma: no cover
                return self._send(500, {"error": f"{type(e).__name__}: {e}"})
        self._send(404, {"error": "Not found"})

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        if not self._local_only():
            return
        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self._send(400, {"error": "Bad JSON"})

        if u.path == BASE + "/api/hidden-owners":
            names = body.get("names")
            if not isinstance(names, list):
                return self._send(400, {"error": "names must be a list"})
            try:
                save_hidden(names)
            except OSError as e:
                return self._send(500, {"error": f"Couldn't save {HIDDEN_FILE.name}: {e}"})
            return self._send(200, {"hiddenOwners": _hidden["names"]})

        if u.path == BASE + "/api/credentials":
            creds = {
                "SF_CLIENT_ID": (body.get("clientId") or "").strip(),
                "SF_CLIENT_SECRET": (body.get("clientSecret") or "").strip(),
                "SF_DOMAIN_URL": normalise_domain(body.get("domainUrl")),
            }
            if not _complete(creds):
                return self._send(400, {"error": "All three values are needed."})
            with _lock:
                prev = (_state["creds"], _state["source"], _state["token"], _state["instance_url"])
                _state.update(creds=creds, source="entered in dashboard (memory only)",
                              token=None, instance_url=None, describe=None)
            try:
                get_token(force=True)
            except SFError as e:
                with _lock:
                    _state["creds"], _state["source"], _state["token"], _state["instance_url"] = prev
                return self._send(401, {"error": str(e)})
            saved = False
            if body.get("saveToKeychain"):
                try:
                    for k in KEYS:
                        _write_keychain(k, creds[k])
                    saved = True
                    _state["source"] = "entered in dashboard, saved to macOS Keychain"
                except RuntimeError as e:
                    return self._send(200, {"ok": True, "keychain": False, "warning": str(e)})
            return self._send(200, {"ok": True, "keychain": saved})

        if u.path == BASE + "/api/ai-key":
            key = (body.get("apiKey") or "").strip()
            if not key:
                return self._send(400, {"error": "Paste the key first."})
            _state["ai_key"] = key
            saved = False
            if body.get("saveToKeychain"):
                try:
                    _write_keychain("ANTHROPIC_API_KEY", key)
                    saved = True
                except RuntimeError as e:
                    return self._send(200, {"ok": True, "keychain": False, "warning": str(e)})
            return self._send(200, {"ok": True, "keychain": saved})

        if u.path == BASE + "/api/ai":
            try:
                if DEMO:
                    demo = json.loads((HERE / "demo_case.json").read_text()).get("aiDemo")
                    return self._send(200, demo)
                cid = re.sub(r"[^A-Za-z0-9]", "", body.get("caseId") or "")
                return self._send(200, ai_brief(cid, bool(body.get("force")), body.get("targets")))
            except SFError as e:
                return self._send(e.status if 400 <= e.status < 600 else 500, {"error": str(e)})

        if u.path == BASE + "/api/forget":
            with _lock:
                _state.update(creds=None, source=None, token=None, instance_url=None, describe=None,
                              acc_describe=None, ai_key=None, cases={}, ai_cache={})
            return self._send(200, {"ok": True})

        self._send(404, {"error": "Not found"})


_demo_cache = {}


def demo_overview():
    """Made-up accounts and cases for --demo (fictional names)."""
    if _demo_cache:
        return _demo_cache
    import random
    rnd = random.Random(7)
    names = ["Northwind Labs", "Contoso Retail", "Fabrikam Health", "Globex Systems", "Initech", "Umbrella Mobile", "Stark Apps",
             "Wayne Fintech", "Acme Logistics", "Hooli Media", "Vandelay Imports", "Soylent Foods", "Tyrell Robotics", "Cyberdyne QA",
             "Pied Piper", "Aperture Science", "Wonka Games", "Oscorp Devices", "Gringotts Pay", "Monarch Travel", "Blue Sun Retail",
             "Massive Dynamic", "Dunder Paper", "Prestige Worldwide", "Sterling Cooper", "Bluth Homes", "Krusty Kitchens", "Ollivander Tools"]
    statuses = ["Open", "In-Progress", "Escalated", "Awaiting For Customer", "On Hold", "Customer Call Scheduled", "Closed", "Merged"]
    weights = [3, 4, 3, 5, 1, 1, 9, 1]
    products = ["Real Device", "Web Automation", "KaneAI", "HyperExecute", "Smart UI", "Test Manager"]
    pweights = [6, 5, 3, 2, 1, 1]
    subjects = ["Queue timeout on iPhone 14 Pro", "Session fails at step 13", "Unable to upload PDF in app", "Wrong snapshot in test run",
                "Variable value not resolved", "Appium session not created", "Video recording missing", "Device stuck on install",
                "Network throttling not applied", "IdleTimeout after 90s", "Biometric auth not working", "Geolocation not set"]
    owners = ["Priya Nair", "Jordan Patel", "Sam Lee", "Taylor Brooks", "Chris Wong", "Ana Silva", "Ravi Menon", "Lea Martin"]
    accounts, cases, n = [], [], 12000
    for i, nm in enumerate(names):
        arr = rnd.choice([None] + [rnd.randint(250, 900) * 1000] * 3 + [rnd.randint(100, 199) * 1000] * 3 +
                         [rnd.randint(50, 99) * 1000] * 3 + [rnd.randint(3, 49) * 1000] * 4)
        aid = f"001DEMO{i:011d}"
        for j in range(rnd.randint(4, 40)):
            st = rnd.choices(statuses, weights)[0]
            n += 1
            age = rnd.random() ** 1.6 * 120  # days ago, more recent ones
            day0 = int((time.time() - age * 86400) // 86400) * 86400
            wd = time.gmtime(day0).tm_wday
            if wd >= 5 and rnd.random() < .75:      # fewer tickets at weekends
                day0 -= (wd - 4) * 86400
            hr = rnd.choices(range(24), weights=[1, 2, 3, 6, 9, 11, 11, 10, 9, 8, 7, 6, 4, 3, 2, 2, 1, 1, 1, 1, 1, 1, 1, 1])[0]  # UTC; IST office hours
            created = min(time.time() - 600, day0 + hr * 3600 + rnd.randint(0, 3599))
            cases.append({"Id": f"500DEMO{n:011d}", "CaseNumber": f"00{200000 + n}", "Subject": f"{nm.split()[0]} || {rnd.choice(subjects)}",
                          "Status": st, "Priority": rnd.choice(["High", "Medium", "Medium", "Low"]), "IsClosed": st in ("Closed", "Merged"),
                          "Product__c": rnd.choices(products, pweights)[0],
                          "CreatedDate": time.strftime("%Y-%m-%dT%H:%M:%S.000+0000", time.gmtime(created)),
                          "LastModifiedDate": time.strftime("%Y-%m-%dT%H:%M:%S.000+0000", time.gmtime(created + rnd.random() * (time.time() - created))),
                          "ClosedDate": time.strftime("%Y-%m-%dT%H:%M:%S.000+0000", time.gmtime(min(time.time(), created + rnd.expovariate(1 / (3 * 86400))))) if st in ("Closed", "Merged") else None,
                          "Owner": {"Name": rnd.choice(owners)}, "Contact": {"Name": "Alex Morgan"}, "Account": {"Name": nm},
                          "AccountId": aid, "_acc": aid})
        accounts.append({"id": aid, "name": nm, "arr": float(arr) if arr else None})
    cases.sort(key=lambda c: (c["IsClosed"], c["CreatedDate"]), reverse=False)
    cases.sort(key=lambda c: c["CreatedDate"], reverse=True)
    cases.sort(key=lambda c: c["IsClosed"])
    _demo_cache.update(cases=cases, accounts=accounts)
    return _demo_cache


def main():
    global DEMO
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=int(os.environ.get("SF_SLA_PORT") or 8767))
    ap.add_argument("--demo", action="store_true", help="serve sample data, no Salesforce calls")
    a = ap.parse_args()
    DEMO = a.demo
    load_hidden()
    url = f"http://127.0.0.1:{a.port}{BASE}"
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    except OSError:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{a.port}/__app", timeout=3) as r:
                info = json.loads(r.read())
                if info.get("app") == APP_ID and info.get("version") != VERSION:
                    print(f"An older copy of this dashboard is still running on port {a.port}.\n"
                          f"Stop it, then start again:  lsof -ti tcp:{a.port} | xargs kill && python3 server.py")
                    sys.exit(1)
                if info.get("app") == APP_ID:
                    print("Already running: " + url)
                    webbrowser.open(url)
                    return
        except Exception:
            pass
        print(f"Port {a.port} is busy (another program or dashboard is using it).\n"
              f"Start this one on another port:  python3 server.py --port 8768\n"
              f"(8765 = L3 local, 8766 = L3 token, 8767 = SF SLA)")
        sys.exit(1)
    print("Case SLA Dashboard" + ("  (demo data)" if DEMO else "") + f"\n  {url}\nKeep this window open. Ctrl+C to stop.")
    if not os.environ.get("SF_SLA_NO_BROWSER"):
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
