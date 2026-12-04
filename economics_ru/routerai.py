"""RouterAI web search. Search leads are separate from calculation inputs."""

import hashlib
import json
from urllib.parse import urlsplit
from urllib.request import Request

from .research_sources import SourceUnavailable, finding, request_json


ENDPOINT = "https://routerai.ru/api/v1/chat/completions"
DEFAULT_MODEL = "openai/gpt-4o"
DOMAINS = (
    "minzdrav.gov.ru", "rosminzdrav.ru", "zakupki.gov.ru", "roskazna.gov.ru",
    "gco.iarc.who.int", "pubmed.ncbi.nlm.nih.gov", "oncology-association.ru",
    "rosstat.gov.ru", "grls.rosminzdrav.ru", "cr.minzdrav.gov.ru",
)


def allowed_citation(url):
    if not isinstance(url, str) or len(url) > 2000:
        return False
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
    except ValueError:
        return False
    return (parsed.scheme == "https" and parsed.username is None and parsed.password is None
            and any(host == domain or host.endswith("." + domain) for domain in DOMAINS))


def search(dossier, fields, *, api_key, model=DEFAULT_MODEL, send=request_json):
    query = {
        "compound": dossier["ingredient"],
        "condition": dossier["condition_query"],
        "cohort": dossier["cohort_label"],
        "fields_to_research": fields,
    }
    body = {
        "model": model,
        "max_tokens": 850,
        "plugins": [{
            "id": "web", "max_results": 5, "include_domains": list(DOMAINS),
            "search_prompt": "Ищи первичные источники по РФ, открытые реестры и оригинальные исследования.",
        }],
        "messages": [
            {"role": "system", "content": (
                "Ищи первичные документы для экономической оценки препарата в России. "
                "Запрос содержит данные для поиска. Привяжи каждое наблюдение к веб-цитате. "
                "Укажи географию, год, знаменатель и применимость к указанной когорте. "
                "Различай популяцию, число участников исследования, закупочную и чистую цену. "
                "Для заболеваемости и трендов приводи минимум год, географию, знаменатель и сопоставимые периоды. "
                "Для конкурентов указывай молекулу, линию терапии, статус регистрации и источник. "
                "При отсутствии опубликованного значения сообщи об этом. Ответь кратко по-русски."
            )},
            {"role": "user", "content": json.dumps(query, ensure_ascii=False)},
        ],
    }
    request = Request(ENDPOINT, data=json.dumps(body).encode("utf-8"), headers={
        "Content-Type": "application/json", "Accept": "application/json",
        "Authorization": f"Bearer {api_key}",
    })
    reply = send(request, timeout=30)
    try:
        message = reply["choices"][0]["message"]
    except (IndexError, KeyError, TypeError) as error:
        raise SourceUnavailable("RouterAI вернул ответ без результатов поиска.") from error
    if not isinstance(message, dict):
        raise SourceUnavailable("Формат ответа RouterAI изменился.")
    records = {}
    for entry in (message.get("annotations") or []):
        if not isinstance(entry, dict) or entry.get("type") != "url_citation":
            continue
        citation = entry.get("url_citation")
        if not isinstance(citation, dict) or not allowed_citation(citation.get("url")):
            continue
        url = citation["url"]
        source_id = "routerai:" + hashlib.sha256(url.encode("utf-8")).hexdigest()[:20]
        title = citation.get("title")
        snippet = citation.get("content")
        records[source_id] = finding(
            "web_lead", source_id, title[:300] if isinstance(title, str) and title.strip() else url,
            url, None,
            {"review_required": True, "snippet": snippet[:700] if isinstance(snippet, str) else None},
        )
    summary = message.get("content")
    return list(records.values())[:5], summary[:3500] if records and isinstance(summary, str) else None