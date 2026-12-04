"""Public source adapters for candidate research."""

from datetime import UTC, datetime
import json
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen


TRIALS = "https://clinicaltrials.gov/api/v2/studies"
DAILYMED = "https://dailymed.nlm.nih.gov/dailymed/services/v2/spls"
ENTREZ = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
UUID = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
NCT = r"NCT[0-9]{8}"
NDC = r"[0-9]{4,5}-[0-9]{3,4}-[0-9]{1,2}"
MAX_RESPONSE_BYTES = 3_000_000


class SourceUnavailable(Exception):
    """A public provider could not return readable data."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        return None


def request_json(request, *, timeout=8, allow_not_found=False):
    open_request = build_opener(NoRedirect()).open if request.has_header("Authorization") else urlopen
    try:
        with open_request(request, timeout=timeout) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except HTTPError as error:
        if allow_not_found and error.code == 404:
            return {}
        raise SourceUnavailable(f"HTTP {error.code}") from error
    except (URLError, OSError) as error:
        raise SourceUnavailable("Превышен таймаут или источник недоступен.") from error
    if len(raw) > MAX_RESPONSE_BYTES:
        raise SourceUnavailable("Источник вернул слишком большой ответ.")
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as error:
        raise SourceUnavailable("Источник вернул некорректный JSON.") from error
    if not isinstance(data, dict):
        raise SourceUnavailable("Формат ответа источника изменился.")
    return data


def get_json(url, parameters=None):
    if parameters:
        url = f"{url}?{urlencode(parameters)}"
    request = Request(url, headers={"Accept": "application/json", "User-Agent": "BioSborka-Radar/0.1"})
    return request_json(request, allow_not_found=True)


def clean_term(value):
    return " ".join(re.findall(r"[^\W_]+", value.casefold()))


def publication_date(value):
    if not isinstance(value, str):
        return None
    for date_format in ("%Y-%m-%d", "%b %d, %Y", "%Y %b %d"):
        try:
            return datetime.strptime(value, date_format).date().isoformat()
        except ValueError:
            continue
    return None


def finding(kind, source_id, title, url, published, data):
    return {
        "kind": kind,
        "source_id": source_id,
        "source": {
            "title": title,
            "locator": url,
            "event_date": None,
            "publication_date": published,
            "retrieved_date": datetime.now(UTC).date().isoformat(),
        },
        "data": data,
    }


def candidate_terms(dossier):
    return {clean_term(value) for value in (dossier["ingredient"], *dossier["aliases"])}


def trials(dossier, fetch):
    if dossier["trial_ids"]:
        selected_ids = set(dossier["trial_ids"])
        payload = fetch(TRIALS, {"filter.ids": ",".join(dossier["trial_ids"]), "pageSize": len(selected_ids)})
    else:
        selected_ids = set()
        payload = fetch(TRIALS, {"query.intr": dossier["ingredient"], "query.cond": dossier["condition_query"],
                                 "pageSize": 10})
    terms = candidate_terms(dossier)
    results = []
    for study in payload.get("studies", []):
        protocol = study.get("protocolSection", {})
        identity = protocol.get("identificationModule", {})
        trial_id = identity.get("nctId", "")
        if not re.fullmatch(NCT, trial_id) or (selected_ids and trial_id not in selected_ids):
            continue
        interventions = protocol.get("armsInterventionsModule", {}).get("interventions", [])
        names = [item.get("name", "") for item in interventions]
        matches = [name for name in names if clean_term(name) in terms]
        if not matches:
            continue
        status = protocol.get("statusModule", {})
        title = identity.get("briefTitle") or trial_id
        results.append(finding(
            "clinical_trial", f"nct:{trial_id}", title, f"https://clinicaltrials.gov/study/{trial_id}",
            publication_date(status.get("studyFirstPostDateStruct", {}).get("date")),
            {
                "nct_id": trial_id,
                "matched_interventions": matches,
                "conditions": protocol.get("conditionsModule", {}).get("conditions", []),
                "phases": protocol.get("designModule", {}).get("phases", []),
                "last_update_posted": publication_date(status.get("lastUpdatePostDateStruct", {}).get("date")),
                "cohort_match": "requires_review",
            },
        ))
    return results[:5]


def simple_pack_count(descriptions):
    if len(descriptions) != 1:
        return None
    match = re.fullmatch(r"([1-9][0-9]{0,5})\s+in\s+1\s+(?:BOTTLE|BLISTER PACK|CARTON|BOX)",
                         descriptions[0].strip(), flags=re.IGNORECASE)
    return int(match[1]) if match else None


def dailymed(dossier, fetch):
    if dossier.get("spl_set_id"):
        set_ids = [dossier["spl_set_id"]]
    else:
        labels = fetch(f"{DAILYMED}.json", {"drug_name": dossier["ingredient"], "name_type": "generic",
                                            "pagesize": 3})
        set_ids = [row.get("setid", "") for row in labels.get("data", [])]
    results = []
    terms = candidate_terms(dossier)
    for set_id in dict.fromkeys(set_ids[:3]):
        if not re.fullmatch(UUID, set_id):
            continue
        label = fetch(f"{DAILYMED}/{set_id}/packaging.json").get("data", {})
        title = label.get("title") or "DailyMed SPL " + set_id
        form = re.search(r"\)\s+(TABLET|CAPSULE)\b", title, flags=re.IGNORECASE)
        unit = form[1].lower() if form else None
        products = [item for item in label.get("products", [])
                    if clean_term(item.get("product_name_generic") or "") in terms]
        if not products:
            continue
        packages = []
        for product in products:
            active = product.get("active_ingredients", [])
            strength = active[0].get("strength") if len(active) == 1 else None
            for pack in product.get("packaging", []):
                ndc = pack.get("ndc", "")
                if not re.fullmatch(NDC, ndc):
                    continue
                descriptions = pack.get("package_descriptions", [])
                packages.append({
                    "ndc": ndc,
                    "strength": strength,
                    "dose_unit": unit,
                    "units_per_pack": simple_pack_count(descriptions) if unit else None,
                    "descriptions": descriptions,
                })
        if packages:
            results.append(finding(
                "market_packages", f"dailymed:{set_id}", title,
                f"https://dailymed.nlm.nih.gov/dailymed/drugInfo.cfm?setid={set_id}",
                publication_date(label.get("published_date")),
                {"country": "US", "spl_set_id": set_id, "packages": packages},
            ))
    return results


def pubmed(dossier, fetch):
    terms = [clean_term(dossier["ingredient"]), clean_term(dossier["condition_query"])]
    query = " AND ".join(f'"{term}"[Title/Abstract]' for term in terms)
    search = fetch(f"{ENTREZ}/esearch.fcgi", {"db": "pubmed", "term": query, "retmode": "json",
                                               "retmax": 5, "sort": "relevance"})
    ids = [value for value in search.get("esearchresult", {}).get("idlist", [])
           if re.fullmatch(r"[0-9]{1,12}", value)]
    if not ids:
        return []
    items = fetch(f"{ENTREZ}/esummary.fcgi", {"db": "pubmed", "id": ",".join(ids),
                                               "retmode": "json"}).get("result", {})
    results = []
    for pmid in ids:
        item = items.get(pmid, {})
        if not item.get("title"):
            continue
        results.append(finding(
            "publication_lead", f"pmid:{pmid}", item["title"], f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
            publication_date(item.get("epubdate")) or publication_date(item.get("pubdate")),
            {"pmid": pmid, "journal": item.get("fulljournalname"), "cohort_match": "requires_review"},
        ))
    return results


PUBLIC_SOURCES = (("clinicaltrials", trials), ("dailymed", dailymed), ("pubmed", pubmed))
