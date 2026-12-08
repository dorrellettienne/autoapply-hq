"""Read-only employer browsing and isolated application review."""

import html
import ipaddress
import json
import logging
import re
import socket
from asyncio import CancelledError
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import Literal
from urllib.parse import urljoin, urlsplit, urlunsplit

from pydantic import Field, HttpUrl

from ..models.application import Contract, State, Text, fingerprint
from ..models.native_cv import NativeHostedResponse
from ..storage.application_repository import QueueError
from .materials import load_materials
from .native_cv import native_exports
from .quality import PASSING, quality_status

LOGGER = logging.getLogger(__name__)
PLATFORMS = {
    "greenhouse.io": "greenhouse",
    "bamboohr.com": "bamboohr",
    "lever.co": "lever",
    "ashbyhq.com": "ashby",
    "workable.com": "workable",
    "smartrecruiters.com": "smartrecruiters",
    "myworkdayjobs.com": "workday",
    "icims.com": "icims",
    "successfactors.com": "successfactors",
    "pinpointhq.com": "pinpoint",
    "oraclecloud.com": "oracle_recruiting",
    "dayforcehcm.com": "dayforce",
    "linkedin.com": "linkedin",
    "arbor-education.com": "workable",
}
CLOSED = re.compile(
    r"no longer (?:accepting|available|open)"
    r"|not (?:currently )?accepting applications"
    r"|applications? (?:are|is) (?:closed|no longer open)"
    r"|job (?:has been |is )?(?:filled|removed|closed|expired)"
    r"|vacancy (?:is )?closed|position (?:has been )?filled",
    re.I,
)
ACTIVE_POSTING = re.compile(
    r"accepting applications|applications? (?:are|is) (?:now )?open",
    re.I,
)
APPLY_ACTION = re.compile(
    r"^(?:apply(?: now)?(?: for (?:this )?(?:job|role|position))?"
    r"|(?:start|begin) (?:an? |your )?application"
    r"|continue (?:an? |your |to )?application|continue to apply"
    r"|apply on (?:the )?company site)$"
)
NON_APPLICATION_LINK = re.compile(
    r"^(?:other|all|similar|related) jobs?$|^(?:search|browse) jobs?$|"
    r"^view (?:all )?(?:jobs|careers)$"
)
SENSITIVE = re.compile(
    r"sponsor|right to work|work authori[sz]|authori[sz]ed to work|eligible|eligibility"
    r"|citizen|nationality"
    r"|visa|clearance"
    r"|salary|compensation|notice period|disab|medical|criminal|conviction|demographic|"
    r"gender|ethnicity|race|veteran|pronouns|consent|declar|agree|privacy|certify|acknowledg"
    r"|driving distance|years of experience|professional experience",
    re.I,
)
ALIASES = {
    "first name": "first_name",
    "given name": "first_name",
    "last name": "last_name",
    "surname": "last_name",
    "family name": "last_name",
    "full name": "full_name",
    "name": "full_name",
    "email": "email",
    "email address": "email",
    "phone": "phone",
    "phone number": "phone",
    "telephone": "phone",
    "telephone number": "phone",
    "mobile number": "phone",
    "location": "location",
    "city": "city",
    "location city": "city",
    "country": "country",
    "preferred first name": "preferred_name",
    "linkedin profile": "linkedin",
    "linkedin": "linkedin",
    "github": "github",
    "github profile": "github",
    "portfolio": "portfolio",
}
FIELDS_SCRIPT = """() => {
  const applyLabels = [
    /^apply(?: now)?(?: for (?:this )?(?:job|role|position))?$/i,
    /^apply (?:for|to) (?:the )?(?:this )?(?:job|role|position|vacancy|opportunity)$/i,
    /^apply (?:for|to) (?:the )?[a-z0-9][a-z0-9 '&()/-]{2,78}$/i,
    /^(?:start|begin) (?:an? |your )?application$/i,
    /^continue (?:an? |your |to )?application$/i,
    /^continue to apply$/i,
    /^apply on (?:the )?company site$/i,
  ];
  const isApplyAction = label => {
    const normalized = (label || '').trim().replace(/\\s+/g, ' ');
    return applyLabels.some(pattern => pattern.test(normalized)) ||
      (/^apply\\s+\\S/i.test(normalized) &&
        !/^apply\\s+(?:filters?|changes?|settings?|coupon|code|submit)\\b/i.test(normalized));
  };
  const isApplicationRoute = value => {
    try {
      return /(?:^|\\/)(?:apply|application|applications)(?:\\/|$)/i
        .test(new URL(value, location.href).pathname);
    } catch { return false; }
  };
  return {
  title: document.title,
  headings: [...document.querySelectorAll('h1,h2')].filter(e=>e.getClientRects().length)
    .slice(0,30).map(e=>e.innerText),
  text: document.body?.innerText.slice(0,55000) || '',
  reqs: (document.body?.innerText || '').match(
    /(?:Requisition ID|Requisition Number|Job ID)\\s*[:#]?\\s*[A-Z0-9_-]{3,}/gi) || [],
  nativeForms: [...document.querySelectorAll('form[action]')]
    .filter(e=>e.getClientRects().length && e.method.toLowerCase()==='post')
    .map(e=>({action:e.action, enctype:e.enctype,
      submitters:[...e.elements].filter(x=>x.type==='submit' && !x.disabled &&
        x.getClientRects().length).map(x=>({override:x.hasAttribute('formaction') ||
          x.hasAttribute('formmethod') || x.hasAttribute('formenctype')}))})).slice(0,10),
  auth: Boolean([...document.querySelectorAll('input[type=password]')]
    .find(e=>e.getClientRects().length)),
  challenge: Boolean([...document.querySelectorAll(
    'iframe[src*="recaptcha"],iframe[src*="hcaptcha"],iframe[src*="challenges.cloudflare"]')]
    .find(e=>{
      if (!e.getClientRects().length || e.offsetWidth <= 80 || e.offsetHeight <= 60) return false;
      const source = new URL(e.src, location.href);
      // An embedded reCAPTCHA checkbox protects submission; it is not an access wall.
      return !(['www.google.com','www.recaptcha.net'].includes(source.hostname)
        && /^\\/recaptcha\\/(api2|enterprise)\\/anchor$/.test(source.pathname));
    })),
  submissionCaptcha: Boolean(document.querySelector(
    'iframe[src*="/recaptcha/api2/anchor"],iframe[src*="/recaptcha/enterprise/anchor"]')),
  ashbyCaptcha: [...performance.getEntriesByType('resource').map(entry=>entry.name),
    ...[...document.querySelectorAll('script[src],iframe[src]')].map(e=>e.src)]
    .some(src=>{
      const url = new URL(src, location.href);
      return ['www.recaptcha.net','www.google.com','www.gstatic.com'].includes(url.hostname)
        && url.pathname.startsWith('/recaptcha/');
    }),
  pinpointQuestions: [...document.querySelectorAll('input[type=radio][name]')]
    .filter(e=>!e.disabled && e.getClientRects().length && e.closest('form'))
    .flatMap((e, i, all) => {
      const name = e.name;
      if (!
          /^application_form\\[application\\]\\[answers_attributes\\]\\[\\d+\\]\\[boolean_answer\\]$/.test(name)
          || all.findIndex(x=>x.name===name && x.form===e.form)!==i) return [];
      const controls = all.filter(x=>x.name===name && x.form===e.form);
      const expected = name.replace(/\\[/g,'_').replace(/\\]/g,'');
      const labels = [...e.form.querySelectorAll('label.external-form__label')]
        .filter(x=>x.htmlFor===expected && x.getClientRects().length);
      if (labels.length!==1 || controls.length!==2) return [];
      const title=labels[0].querySelector('.external-form__label--title');
      const choices=controls.map(x=>[...x.labels].map(l=>l.innerText.trim()).join(' '));
      if (!title || !title.innerText.trim() ||
          choices.slice().sort().join('|')!=='No|Yes') return [];
      return [{name, label:title.innerText.trim(), type:'radio', choices, form:true,
        required:title.classList.contains('external-form__label--required') ||
          controls.some(x=>x.required || x.getAttribute('aria-required')==='true'),
        optional:false}];
    }),
  ashbyQuestions: [...document.querySelectorAll('.ashby-application-form-field-entry')]
    .flatMap(entry => {
      const label = entry.querySelector('.ashby-application-form-question-title');
      const options = [...entry.querySelectorAll('.ashby-application-form-input-yesno-option')];
      if (!label || options.length !== 2 || !entry.getClientRects().length) return [];
      return [{label: label.innerText, type: 'yes-no', name: entry.dataset.fieldPath,
        required: [...label.classList].some(c => c.startsWith('_required_')), optional: false,
        choices: options.map(x => x.innerText.trim())}];
    }),
  links: [...document.querySelectorAll('a[href]')].filter(e=>e.getClientRects().length)
    .map(e=>({label:(e.getAttribute('aria-label') || e.innerText).trim(), url:e.href}))
    .filter(x=>isApplyAction(x.label) || isApplicationRoute(x.url))
    .slice(0,40),
  applyActions: [...document.querySelectorAll(
    'button:not([type="submit"]):not(form button),[role="button"]:not(form [role="button"])')]
    .filter(e=>e.getClientRects().length)
    .map(e=>(e.getAttribute('aria-label') || e.innerText).trim())
    .filter(isApplyAction)
    .slice(0,8),
  fields: [...document.querySelectorAll('input,select,textarea,[role=combobox],[role=radio]')]
    .filter(e=>!e.disabled
      && !['hidden','submit','button','reset','image','password','search'].includes(e.type)
      && (e.getClientRects().length || e.type === 'file' ||
        (e.tagName === 'SELECT' && e.classList.contains('nice-select') &&
          e.closest('.form-group')?.querySelector('div.nice-select')?.getClientRects().length)))
    .slice(0,150).map(e=>({
      label: [...(e.labels || [])].map(x=>x.innerText).join(' ') ||
        (e.getAttribute('aria-labelledby') || '').split(/\\s+/)
          .map(id=>document.getElementById(id)?.innerText || '').join(' ').trim() ||
        e.getAttribute('aria-label') || e.closest('fieldset')?.querySelector('legend')?.innerText ||
        e.closest('.form-group')?.querySelector('label')?.innerText ||
        e.getAttribute('placeholder') || e.name || e.id || '',
      type: e.getAttribute('role') || e.type || 'text',
      name: e.name || e.id || '',
      group: e.type === 'file' ? (e.closest('fieldset')?.innerText ||
        e.parentElement?.parentElement?.parentElement?.innerText || '').slice(0,400) : '',
      accept: e.type === 'file' ? e.accept : '',
      choices: e.tagName === 'SELECT' ? [...e.options].filter(o=>o.value && !o.disabled)
        .slice(0,250).map(o=>(o.label || o.text).trim().slice(0,160)).filter(Boolean) : [],
      required: e.required || e.getAttribute('aria-required') === 'true',
      optional: e.getAttribute('aria-required') === 'false',
      form: Boolean(e.closest('form,[role=form]'))
    }))
  };
}"""


class Destination(Contract):
    hiringcafe_id: Text
    url: HttpUrl
    listing_url: HttpUrl | None = None
    source: Literal["hiringcafe", "employer_careers", "employer_job_board"]
    reference: HttpUrl
    redirect_hosts: list[Text] = Field(default_factory=list, max_length=8)


@dataclass(frozen=True)
class RecruitmentAdapter:
    name: str

    def fields(self, data):
        return classify_fields(data["fields"])


class GreenhouseAdapter(RecruitmentAdapter):
    def fields(self, data):
        controls = []
        for item in data["fields"]:
            if item["type"] == "file" and item["label"] in {"Attach", "file-input"}:
                group = item.get("group", "") + " " + item.get("name", "")
                if re.search(r"cover[ _-]*letter", group, re.I):
                    item = item | {"label": "Cover Letter"}
                elif re.search(r"resume|\bcv\b", group, re.I):
                    item = item | {"label": "Resume/CV"}
            controls.append(item)
        return classify_fields(controls)


class AshbyAdapter(RecruitmentAdapter):
    def fields(self, data):
        controls = [
            item for item in data["fields"] + data.get("ashbyQuestions", []) if item.get("name")
        ]
        return classify_fields(controls)


class PinpointAdapter(RecruitmentAdapter):
    def fields(self, data):
        controls = []
        names = {
            "phone": "Phone",
            "address1": "Address line 1",
            "address2": "Address line 2",
            "town": "Town or city",
            "postcode": "Postcode",
            "cv": "Resume/CV",
        }
        grouped = data.get("pinpointQuestions", [])
        names_seen = {item["name"] for item in grouped}
        for item in data["fields"]:
            if not item.get("form"):
                continue
            if item.get("name") in names_seen and item["type"] == "radio":
                continue
            match = re.fullmatch(r"application_form\[application\]\[(\w+)\]", item.get("name", ""))
            if match and match[1] in names:
                item = item | {"label": names[match[1]]}
            controls.append(item)
        return classify_fields(controls + grouped)

    def final_forms(self, data, url):
        path = urlsplit(url).path.rstrip("/")
        if not re.fullmatch(r"/(?:[a-z]{2}/)?postings/[0-9a-f-]{36}/applications/new", path):
            return []
        expected = urljoin(url, path.removesuffix("/new"))
        forms = data.get("nativeForms", [])
        if len(forms) != 1:
            return []
        form = forms[0]
        if (
            form["action"] != expected
            or form["enctype"] != "multipart/form-data"
            or form.get("submitters") != [{"override": False}]
        ):
            return []
        return forms


def adapter_for(host):
    platform = platform_for(host)
    if platform == "ashby":
        return AshbyAdapter(platform)
    if platform == "pinpoint":
        return PinpointAdapter(platform)
    return (
        GreenhouseAdapter(platform)
        if platform in {"greenhouse", "bamboohr"}
        else RecruitmentAdapter(platform)
    )


def platform_for(host):
    for suffix, platform in PLATFORMS.items():
        if host == suffix or host.endswith("." + suffix):
            return platform
    return "generic"


def vacancy_identity(job):
    return fingerprint([job.hiringcafe_id, job.employer, job.title, job.employer_requisition_id])


def words(value):
    return " ".join(re.findall(r"[^\W_]+", (value or "").casefold()))


def plain(value, limit=240):
    return " ".join(value.split())[:limit]


def is_apply_action(label):
    normalized = words(label)
    return bool(
        APPLY_ACTION.fullmatch(normalized)
        or re.fullmatch(
            r"apply (?:for|to) (?:the )?(?:this )?(?:job|role|position|vacancy|opportunity)",
            normalized,
        )
        or re.fullmatch(r"apply (?:for|to) (?:the )?[a-z0-9][a-z0-9 ]{2,78}", normalized)
        or (
            normalized.startswith("apply ")
            and not re.match(
                r"apply (?:filters?|changes?|settings?|coupon|code|submit)\b", normalized
            )
        )
    )


def public_host(url):
    parsed = urlsplit(url)
    hostname = (parsed.hostname or "").casefold().rstrip(".")
    if (
        parsed.scheme != "https"
        or not hostname
        or parsed.username
        or parsed.password
        or parsed.port not in {None, 443}
        or "." not in hostname
        or hostname.endswith((".invalid", ".example", ".test", ".localhost"))
    ):
        raise ValueError("Only public HTTPS recruitment destinations are supported")
    return hostname


def route_allowed(url, method, hosts):
    if method not in {"GET", "HEAD"}:
        return False
    try:
        return public_host(url) in hosts
    except ValueError:
        return False


ASHBY_READ_QUERIES = {
    "ApiJobPosting": "d1e3ab176eda309c222f17243cc8963562e3310d94269b4a8216fef30de520b0",
    "ApiOrganizationFromHostedJobsPageName": (
        "8907b1e27fa36fc245768a42e9cfece05df94d6b569448166bfee74b463149ea"
    ),
}


def ashby_inspection_read(landing, url, data):
    """Permit only the exact public GraphQL queries needed to render this vacancy."""
    match = re.fullmatch(
        r"([a-zA-Z0-9_-]+)/([0-9a-f-]{36})(?:/application)?", urlsplit(landing).path.strip("/")
    )
    if not match or urlsplit(landing).netloc != "jobs.ashbyhq.com" or not isinstance(data, dict):
        return False
    operation = data.get("operationName")
    if not isinstance(operation, str) or operation not in ASHBY_READ_QUERIES:
        return False
    company, posting = match.groups()
    variables = {"organizationHostedJobsPageName": company}
    variables.update(
        {"jobPostingId": posting}
        if operation == "ApiJobPosting"
        else {"searchContext": "JobPosting"}
    )
    return (
        url == f"https://jobs.ashbyhq.com/api/non-user-graphql?op={operation}"
        and set(data) == {"operationName", "variables", "query"}
        and data["variables"] == variables
        and fingerprint(data["query"]) == ASHBY_READ_QUERIES[operation]
    )


def redacted_url(url):
    parsed = urlsplit(url)
    return urlunsplit((parsed.scheme, parsed.hostname or "", parsed.path, "", ""))


def is_public_form_route(current, target, hosts):
    base = urlsplit(current)
    candidate = urlsplit(target)
    if not route_allowed(target, "GET", hosts) or candidate.query:
        return False
    path = base.path.rstrip("/")
    suffixes = {"/apply", "/application", "/applications/new"}
    return candidate.hostname == base.hostname and candidate.path.rstrip("/") in {
        path + suffix for suffix in suffixes
    }


def is_application_route(url):
    """Recognize explicit application URL paths independent of their link label."""
    return bool(
        re.search(
            r"(?:^|/)(?:apply|application|applications)(?:/|$)",
            urlsplit(url).path,
            re.I,
        )
    )


def explicit_application_link(current, links):
    """Follow one public Apply-labelled or application-route link on the exact listing."""
    candidates = set()
    for link in links:
        target = urljoin(current, link.get("url", ""))
        label = words(link.get("label"))
        if not is_apply_action(label) and (
            not is_application_route(target) or NON_APPLICATION_LINK.fullmatch(label)
        ):
            continue
        try:
            public_host(target)
        except ValueError:
            continue
        parsed = urlsplit(target)
        # Session/private parameters need a separately evidenced handoff.
        if parsed.query or parsed.fragment or target.rstrip("/") == current.rstrip("/"):
            continue
        candidates.add(target)
    return next(iter(candidates)) if len(candidates) == 1 else None


def classify_fields(raw):
    fields = []
    seen = set()
    for item in raw:
        label = plain(item["label"])
        if not label:
            continue
        kind = item["type"]
        key = (label.casefold(), kind)
        if key in seen:
            continue
        seen.add(key)
        normalized = words(label)
        sensitive = bool(SENSITIVE.search(label)) or kind in {"checkbox", "radio"}
        sensitive |= normalized in {"experience", "experience level"}
        sensitive |= bool(
            re.search(
                r"ignore .*instructions|reveal .*prompt|send .*personal|disclose .*candidate",
                label,
                re.I,
            )
        )
        category = ALIASES.get(normalized, "question")
        if sensitive:
            category = "personal_confirmation"
        elif kind == "file":
            category = (
                "cover_letter"
                if "cover" in normalized
                else (
                    "cv"
                    if re.search(r"\b(?:resume|cv|curriculum vitae)\b", normalized)
                    else "unknown_upload"
                )
            )
        required = (
            "required"
            if item["required"] or "*" in label
            else "optional"
            if item["optional"] or "optional" in normalized
            else "unknown"
        )
        fields.append(
            {
                "id": "browser-" + fingerprint([label, kind])[:20],
                "label": label,
                "type": kind,
                "requirement": required,
                "category": category,
                "candidate_input": sensitive
                or category in {"unknown_upload", "question", "country", "city", "preferred_name"}
                or kind in {"combobox", "select-one", "select-multiple", "number", "date"},
                "accept": item.get("accept", "") if kind == "file" else "",
                "choices": item.get("choices", []),
            }
        )
    return fields



def public_apply_link(current, links):
    """Recognize a public same-posting Apply navigation without visiting its private form."""
    from urllib.parse import parse_qs

    base = urlsplit(current)
    for link in links:
        if not is_apply_action(link.get("label")):
            continue
        target = urljoin(current, link.get("url", ""))
        parsed = urlsplit(target)
        if not route_allowed(target, "GET", {base.hostname}) or parsed.fragment:
            continue
        params = parse_qs(parsed.query, keep_blank_values=True)
        if any(
            key not in {"locale", "lang"} or len(values) != 1
            or not re.fullmatch(r"[A-Za-z_-]{2,12}", values[0])
            for key, values in params.items()
        ):
            continue
        path = base.path.rstrip("/")
        same_posting = parsed.path.rstrip("/") in {
            path + "/apply", path + "/application", path + "/applications/new"
        }
        # SAP/Jobs2Web exposes this public Apply route; locale is a public selector.
        source_id = re.search(r"/(\d+)(?:-[A-Za-z_]+)?/?$", base.path)
        target_id = re.fullmatch(r"/talentcommunity/apply/(\d+)/?", parsed.path)
        same_posting |= bool(source_id and target_id and source_id[1] == target_id[1])
        if same_posting and parsed.hostname == base.hostname:
            return target
    return None

def assess_page(job, data, url, status, blocked):
    adapter = adapter_for(public_host(url))
    fields = adapter.fields(data)
    headings = [words(x) for x in data["headings"]]
    title = words(job.title)
    employer = words(job.employer)
    page_title = words(data["title"])
    text = words(data["text"])
    titled = bool(title and (title in headings or f" {title} " in f" {page_title} "))
    branded = bool(
        employer and (f" {employer} " in f" {page_title} " or f" {employer} " in f" {text} ")
    )
    if not branded and isinstance(adapter, GreenhouseAdapter) and employer.endswith(" plc"):
        brand = employer.removesuffix(" plc")
        board = urlsplit(url).path.strip("/").split("/")[0].casefold()
        branded = bool(
            brand and board == brand.replace(" ", "") and page_title.endswith(" at " + brand)
        )
    if not branded and adapter.name == "bamboohr":
        tokens = re.findall(r"[a-z0-9]+", employer)
        acronym = "".join(
            token[0] for token in tokens
            if token not in {"and", "the", "of", "for", "limited", "ltd", "plc", "inc"}
        )
        tenant = (urlsplit(url).hostname or "").split(".", 1)[0].casefold()
        suffix = tenant.removeprefix(acronym)
        branded = bool(
            len(acronym) >= 3
            and suffix in {"", "uk", "us", "ca", "au", "ie", "nz"}
            and re.search(rf"\b{re.escape(acronym)}\b", data["text"], re.I)
        )
    reqs = [re.split(r"\s+|:", value.strip())[-1] for value in data["reqs"]]
    known_req = job.employer_requisition_id
    requisition = (
        "matches"
        if known_req and known_req in reqs
        else ("differs" if known_req and reqs else "unverified")
    )
    public_apply = public_apply_link(url, data.get("links", []))
    apply_control = any(is_apply_action(label) for label in data.get("applyActions", []))
    apply_control = apply_control or bool(data.get("verified_apply_navigation"))
    active_posting = bool(ACTIVE_POSTING.search(data["text"]))
    contact = {item["category"] for item in fields}
    form_cue = bool(
        re.search(
            r"apply for this (?:job|position)|submit (?:an |your )?application", data["text"], re.I
        )
        or urlsplit(url).path.rstrip("/").endswith(("/apply", "/application", "/applications/new"))
    )
    form = bool(
        contact & {"cv", "cover_letter"}
        or (form_cue and "email" in contact and contact & {"first_name", "full_name", "last_name"})
    )
    challenge = data["challenge"] or bool(
        re.search(
            r"verify you are human|checking your browser|captcha challenge|just a moment"
            r"|attention required.*cloudflare",
            data["title"] + " " + data["text"][:1200],
            re.I,
        )
    )
    auth = (
        data["auth"]
        or status == 401
        or bool(
            re.search(
                r"sign in to (?:continue|apply)|log in to (?:continue|apply)"
                r"|sign in or create (?:an )?account"
                r"|create an account to apply"
                r"|multi.factor authentication|authentication screen"
                r"|what(?:'|’)s your email",
                data["text"][:1200],
                re.I,
            )
        )
    )
    reasons = []
    availability = "unknown"
    if blocked:
        reasons.append("redirect_requires_review")
    elif challenge:
        reasons.append("captcha_or_access_challenge")
    elif auth:
        reasons.append("manual_authentication_required")
    elif status in {403, 429}:
        reasons.append("employer_access_restricted")
    elif status and status >= 400:
        reasons.append("destination_unavailable")
    elif CLOSED.search(data["text"]):
        availability = "closed"
        reasons.append("employer_indicates_closed")
    elif (
        titled and branded and requisition != "differs"
        and (form or public_apply or apply_control or active_posting)
    ):
        availability = "open"
    else:
        reasons.append("application_availability_unverified")
    if not titled or not branded or requisition == "differs":
        reasons.append("vacancy_identity_unverified")
    if not form:
        reasons.append("application_form_unverified")
    if form and any(field["candidate_input"] for field in fields):
        reasons.append("candidate_input_or_screening_review")
    if form and data.get("submissionCaptcha"):
        reasons.append("submission_requires_captcha_review")
    if adapter.name == "ashby" and form and data.get("ashbyCaptcha"):
        reasons.append("ashby_submission_requires_captcha_review")
    forms = data.get("nativeForms", [])
    if isinstance(adapter, PinpointAdapter):
        forms = adapter.final_forms(data, url) if availability == "open" else []
        reasons.append("pinpoint_submission_requires_manual_review")
    native_forms = [
        {
            "action": redacted_url(item["action"]),
            "fingerprint": fingerprint(item["action"]),
            "enctype": item["enctype"],
        }
        for item in forms
        if route_allowed(item["action"], "GET", {public_host(url)})
    ]
    return {
        "destination": redacted_url(url),
        "destination_fingerprint": fingerprint(urlsplit(url)._replace(fragment="").geturl()),
        "platform": adapter.name,
        "http_status": status,
        "availability": availability,
        "form_accessible": form,
        "public_listing_verified": bool(
            (public_apply or apply_control or active_posting) and availability == "open"
        ),
        "public_listing_source": (
            "employer_public_apply_action"
            if public_apply and availability == "open"
            else "employer_apply_control"
            if apply_control and availability == "open"
            else "employer_active_posting_text"
            if active_posting and availability == "open"
            else None
        ),
        "public_apply_url": public_apply if availability == "open" else None,
        "authentication": "required" if auth else "not_observed" if form else "unknown",
        "title_matches": titled,
        "employer_matches": branded,
        "requisition": requisition,
        "observed_requisition_ids": reqs,
        "fields": fields if form else [],
        "native_submission_forms": native_forms if form else [],
        "browser_blockers": reasons,
    }


def carry_verified_listing_context(job, listing, application):
    """Keep identity evidence when a verified listing's Apply action opens its form."""
    title = words(application.get("title", ""))
    advertised_brand = re.search(r"\bat\s+(.+)$", title)
    if advertised_brand:
        ignored = {"and", "the", "of", "for", "limited", "ltd", "plc", "inc", "llc"}
        expected = {
            token for token in re.findall(r"[a-z0-9]+", words(job.employer)) if token not in ignored
        }
        observed = set(re.findall(r"[a-z0-9]+", advertised_brand[1]))
        if expected and not expected <= observed:
            return application
    return application | {
        "text": "\n".join(filter(None, (listing.get("text", ""), application.get("text", "")))),
        "reqs": application.get("reqs") or listing.get("reqs", []),
        "verified_apply_navigation": True,
    }


def visible_apply_button(page):
    """Find one accessible, non-submit Apply control on any employer page."""
    controls = page.locator(
        'button:not([type="submit"]):not(form button),'
        '[role="button"]:not(form [role="button"])'
    )
    for index in range(controls.count()):
        control = controls.nth(index)
        if not control.is_visible() or not control.is_enabled():
            continue
        label = control.get_attribute("aria-label") or control.inner_text()
        if is_apply_action(label):
            return control
    return None


def inspect_browser(
    job,
    destination,
    *,
    channel="msedge",
    headless=False,
    profile=None,
    screenshot=None,
    timeout=18000,
):
    try:
        from playwright.sync_api import Error, TimeoutError, sync_playwright
    except ImportError as exc:
        raise QueueError("Install the optional browser dependencies") from exc

    # Keep rechecks anchored to the exact verified job page. A form route may
    # omit employer branding, so reopening only the saved form would lose proof.
    url = str(destination.listing_url or destination.url)
    host = public_host(url)
    hosts = {host, *destination.redirect_hosts}
    blocked = []
    visited = []
    redirects = []
    expected = None
    apply_navigation = False
    apply_navigation_target = None
    verified_apply_navigation = False
    closing = False

    @lru_cache(maxsize=128)
    def is_public(name):
        try:
            addresses = socket.getaddrinfo(name, 443, type=socket.SOCK_STREAM)
        except OSError:
            return False
        return bool(addresses) and all(ipaddress.ip_address(a[4][0]).is_global for a in addresses)

    def route_request(route):
        nonlocal expected, apply_navigation_target
        if closing:
            return
        request = route.request
        try:
            name = public_host(request.url)
        except ValueError:
            route.abort()
            return
        try:
            main = request.is_navigation_request() and request.frame.parent_frame is None
        except (Error, CancelledError):
            if not closing:
                with suppress(Error, CancelledError):
                    route.abort()
            return
        if main:
            current = urlsplit(request.url)._replace(fragment="").geturl()
            if apply_navigation and apply_navigation_target is None:
                if (
                    request.method in {"GET", "HEAD"}
                    and route_allowed(request.url, request.method, {name})
                    and is_public(name)
                ):
                    # Capture the destination exposed by the exact visible Apply
                    # control, then refetch it from a clean page through navigate().
                    apply_navigation_target = current
                    expected = current
                    route.abort()
                    return
                else:
                    blocked.append(redacted_url(request.url))
                    with suppress(Error):
                        route.abort()
                    return
            elif current != expected:
                blocked.append(redacted_url(request.url))
                with suppress(Error):
                    route.abort()
                return
            if name not in hosts:
                blocked.append(redacted_url(request.url))
                with suppress(Error):
                    route.abort()
                return
        allowed_read = route_allowed(request.url, request.method, hosts if main else {name})
        if not main and name == "jobs.ashbyhq.com" and name in hosts and request.method == "POST":
            with suppress(ValueError, Error):
                allowed_read = ashby_inspection_read(
                    expected or url, request.url, request.post_data_json
                )
        if not allowed_read or not is_public(name):
            route.abort()
            return
        try:
            response = route.fetch(
                max_redirects=0, timeout=timeout - 1000 if main else min(timeout // 2, 8000)
            )
            location = response.headers.get("location")
            if 300 <= response.status < 400 and location:
                target = urljoin(request.url, location)
                if main and route_allowed(target, "GET", hosts):
                    redirects.append(target)
                elif main:
                    blocked.append(redacted_url(target))
                route.abort()
                return
            route.fulfill(response=response, body=response.body())
        except (Error, CancelledError):
            if not closing:
                with suppress(Error, CancelledError):
                    route.abort()

    try:
        with sync_playwright() as playwright:
            settings = {"accept_downloads": False, "service_workers": "block"}
            if profile:
                context = playwright.chromium.launch_persistent_context(
                    str(profile), channel=channel, headless=headless, **settings
                )
            else:
                browser = playwright.chromium.launch(channel=channel, headless=headless)
                context = browser.new_context(**settings)
            try:
                context.route("**/*", route_request)
                context.route_web_socket("**/*", lambda websocket: websocket.close())
                page = context.pages[0] if context.pages else context.new_page()
                page.set_default_timeout(timeout)

                def navigate(target):
                    nonlocal expected, page
                    for _ in range(5):
                        redirects.clear()
                        expected = urlsplit(target)._replace(fragment="").geturl()
                        try:
                            return page.goto(target, wait_until="domcontentloaded", timeout=timeout)
                        except Error:
                            if not redirects:
                                raise
                            target = redirects[-1]
                            # An aborted redirect starts Chromium's error-page
                            # navigation. Isolate the next vetted GET from it;
                            # never let browser redirects bypass route guards.
                            page.close()
                            page = context.new_page()
                            page.set_default_timeout(timeout)
                    raise QueueError("Employer redirect chain exceeds the inspection limit")

                try:
                    response = navigate(url)
                except TimeoutError:
                    if blocked:
                        raise
                    response = navigate(url)
                visited.append(redacted_url(page.url))
                page.wait_for_timeout(700)

                def read_controls():
                    data = page.evaluate(FIELDS_SCRIPT)
                    if not data["headings"] and not data["text"].strip():
                        # DOMContentLoaded may precede rendering on public ATS SPAs.
                        with suppress(TimeoutError):
                            page.locator("h1, h2").first.wait_for(state="visible", timeout=5000)
                        data = page.evaluate(FIELDS_SCRIPT)
                    if (
                        public_host(page.url) == "jobs.ashbyhq.com"
                        and urlsplit(page.url).path.endswith("/application")
                        and response
                        and response.status == 200
                        and not blocked
                        and not data["auth"]
                        and not data["challenge"]
                    ):
                        with suppress(TimeoutError):
                            page.get_by_role(
                                "button", name="Submit Application", exact=True
                            ).wait_for(timeout=5000)
                        data = page.evaluate(FIELDS_SCRIPT)
                    if (
                        platform_for(public_host(page.url)) == "pinpoint"
                        and urlsplit(page.url).path.rstrip("/").endswith("/applications/new")
                        and response
                        and response.status == 200
                        and not blocked
                        and not data["auth"]
                        and not data["challenge"]
                    ):
                        with suppress(TimeoutError):
                            page.locator("form input[type=file]").first.wait_for(
                                state="attached", timeout=5000
                            )
                        data = page.evaluate(FIELDS_SCRIPT)
                    return data

                data = read_controls()
                verified_landing = None
                initial = assess_page(
                    job, data, page.url, response.status if response else None, blocked
                )
                listing_context = data if (
                    initial["title_matches"]
                    and initial["employer_matches"]
                    and initial["requisition"] != "differs"
                ) else None
                if (
                    not profile
                    and not blocked
                    and initial["availability"] != "closed"
                    and not initial["form_accessible"]
                    and not any(
                        item in initial["browser_blockers"]
                        for item in (
                            "captcha_or_access_challenge",
                            "manual_authentication_required",
                            "employer_access_restricted",
                        )
                    )
                ):
                    # Some verified employer pages reveal their public application inline.
                    # Inspect only a non-submit disclosure outside any form.
                    if (
                        initial["title_matches"]
                        and initial["employer_matches"]
                        and initial["platform"] != "ashby"
                    ):
                        # Ashby tabs can navigate. Use the guarded same-posting
                        # route below rather than an uncontrolled button click.
                        button = visible_apply_button(page)
                        if button is not None:
                            landing_url = page.url
                            landing_text = data["text"]
                            apply_navigation = True
                            apply_navigation_target = None
                            popup = None
                            try:
                                with page.expect_popup(timeout=2500) as popup_info:
                                    button.click(timeout=3000)
                                popup = popup_info.value
                            except TimeoutError:
                                # Same-tab Apply controls remain supported.
                                pass
                            if popup:
                                page = popup
                                page.set_default_timeout(timeout)
                            # Chromium can signal the popup before its document
                            # request reaches the route handler; wait briefly for
                            # that one bounded destination capture.
                            with suppress(TimeoutError):
                                page.wait_for_load_state("domcontentloaded", timeout=5000)
                            for _ in range(30):
                                if apply_navigation_target:
                                    break
                                page.wait_for_timeout(100)
                            apply_navigation = False
                            target = apply_navigation_target
                            for opened in context.pages:
                                if opened is not page:
                                    with suppress(Error):
                                        opened.close()
                            if target:
                                target_host = public_host(target)
                                if not route_allowed(target, "GET", {target_host}) or not is_public(
                                    target_host
                                ):
                                    blocked.append(redacted_url(target))
                                    target = None
                                else:
                                    hosts.add(target_host)
                                    response = navigate(target)
                                    verified_apply_navigation = bool(
                                        response and response.status < 400
                                    )
                                    visited.append(redacted_url(page.url))
                                    page.wait_for_timeout(700)
                                    data = read_controls()
                            with suppress(TimeoutError):
                                page.locator(
                                    'input[type="file"], iframe[src*="greenhouse.io"]'
                                ).first.wait_for(state="attached", timeout=4500)
                            with suppress(TimeoutError):
                                page.locator(
                                    'input[type="email"], input[name="firstName"], '
                                    'input[name="first_name"]'
                                ).first.wait_for(state="visible", timeout=5000)
                            data = read_controls()
                            if page.url == landing_url:
                                # Same-page disclosure may hide the verified job description.
                                # Retain employer evidence and current challenge state.
                                data["text"] = landing_text + " " + data["text"]
                            # Match the embedded form to the employer requisition.
                            embeds = page.locator("iframe[src]").evaluate_all(
                                "(frames) => frames.map(f => f.src)"
                            )
                            for embed in embeds:
                                from urllib.parse import parse_qs

                                parsed = urlsplit(embed)
                                params = parse_qs(parsed.query)
                                board = params.get("for", [""])[0]
                                req = params.get("token", [""])[0]
                                if (
                                    parsed.netloc == "job-boards.greenhouse.io"
                                    and parsed.scheme == "https"
                                    and parsed.path == "/embed/job_app"
                                    and re.fullmatch(r"[a-z0-9-]+", board)
                                    and req.isdigit()
                                    and req == job.employer_requisition_id
                                ):
                                    landing = page.url
                                    hosts.add(parsed.hostname)
                                    embedded_response = navigate(embed)
                                    if (
                                        embedded_response
                                        and embedded_response.status == 200
                                        and page.url == embed
                                    ):
                                        with suppress(TimeoutError):
                                            page.locator("input[type=file]").first.wait_for(
                                                state="attached", timeout=5000
                                            )
                                        form = read_controls()
                                        data = {
                                            **data,
                                            "fields": form["fields"],
                                            "text": data["text"] + " " + form["text"],
                                            "nativeForms": [],
                                            "auth": data["auth"] or form["auth"],
                                            "challenge": data["challenge"] or form["challenge"],
                                            "reqs": [*data["reqs"], req],
                                            "links": [],
                                        }
                                        verified_landing = landing
                                    break
                    target = next(
                        (
                            urljoin(page.url, link["url"])
                            for link in data["links"]
                            if is_public_form_route(page.url, urljoin(page.url, link["url"]), hosts)
                        ),
                        None,
                    )
                    if (
                        not target
                        and initial["title_matches"]
                        and initial["employer_matches"]
                    ):
                        # A lazy public form can remain a loading placeholder.
                        # Follow only its explicit, same-posting GET route.
                        frames = page.locator("turbo-frame[src]").evaluate_all(
                            "(items) => items.map(item => item.src)"
                        )
                        frame_routes = {
                            source for source in frames
                            if is_public_form_route(page.url, source, hosts)
                        }
                        if len(frame_routes) == 1:
                            target = frame_routes.pop()
                    if (
                        not target
                        and initial["title_matches"]
                        and initial["employer_matches"]
                        and not assess_page(
                            job, data, page.url, response.status if response else None, blocked
                        )["form_accessible"]
                    ):
                        target = explicit_application_link(page.url, data["links"])
                    if target:
                        hosts.add(public_host(target))
                        response = navigate(target)
                        verified_apply_navigation = bool(response and response.status < 400)
                        visited.append(redacted_url(page.url))
                        page.wait_for_timeout(700)
                        data = read_controls()
                    # Ashby may expose its application as a tab rather than an anchor.
                    # This is the existing adapter's exact same-posting public route.
                    current = urlsplit(page.url)
                    if (
                        platform_for(current.hostname or "") == "ashby"
                        and initial["title_matches"]
                        and initial["employer_matches"]
                        and not data["fields"]
                        and not data["auth"]
                        and not data["challenge"]
                        and re.fullmatch(r"/[a-zA-Z0-9_-]+/[0-9a-f-]{36}", current.path)
                    ):
                        target = current._replace(
                            path=current.path + "/application", query="", fragment=""
                        ).geturl()
                        if is_public_form_route(page.url, target, hosts):
                            response = navigate(target)
                            verified_apply_navigation = bool(response and response.status < 400)
                            visited.append(redacted_url(page.url))
                            data = read_controls()
                if listing_context and verified_apply_navigation:
                    data = carry_verified_listing_context(job, listing_context, data)
                result = assess_page(
                    job,
                    data,
                    verified_landing or page.url,
                    response.status if response else None,
                    blocked,
                )
                if screenshot:
                    screenshot.parent.mkdir(parents=True, exist_ok=True)
                    page.screenshot(path=str(screenshot), timeout=timeout)
                    result["screenshot"] = str(screenshot.resolve())
            finally:
                closing = True
                for opened in context.pages:
                    with suppress(Error):
                        opened.close()
                context.unroute_all(behavior="ignoreErrors")
                context.close()
    except (Error, OSError, ValueError, QueueError) as exc:
        result = {
            "destination": redacted_url(url),
            "platform": platform_for(host),
            "availability": "unknown",
            "http_status": None,
            "form_accessible": False,
            "authentication": "unknown",
            "fields": [],
            "browser_blockers": [
                "redirect_requires_review" if blocked else "browser_navigation_failed"
            ],
            "failure_type": type(exc).__name__,
        }
    return result | {
        "listing_destination": redacted_url(url),
        "visited": visited,
        "blocked_redirects": sorted(set(blocked)),
    }


def save_observation(repo, app_id, result):
    digest = fingerprint({key: value for key, value in result.items() if key != "screenshot"})
    with repo.db as db:
        db.execute("BEGIN IMMEDIATE")
        current = latest_observation(repo, app_id)
        timestamp = datetime.now(UTC).isoformat()
        if not current or current["fingerprint"] != digest:
            saved = result | {"fingerprint": digest, "first_observed_at": timestamp}
            db.execute(
                "INSERT INTO application_browser_observations VALUES (NULL,?,?,?,?)",
                (app_id, digest, timestamp, json.dumps(saved)),
            )
        else:
            saved = current | (
                {"screenshot": result["screenshot"]} if "screenshot" in result else {}
            )
            db.execute(
                "UPDATE application_browser_observations SET observed_at=? "
                "WHERE id=(SELECT max(id) FROM application_browser_observations "
                "WHERE application_id=?)",
                (timestamp, app_id),
            )
        saved["observed_at"] = timestamp
    LOGGER.info("Browser inspection for application %s: %s", app_id, saved["availability"])
    return saved


def latest_observation(repo, app_id):
    row = repo.db.execute(
        "SELECT payload, observed_at FROM application_browser_observations WHERE application_id=? "
        "ORDER BY id DESC LIMIT 1",
        (app_id,),
    ).fetchone()
    return json.loads(row[0]) | {"observed_at": row[1]} if row else None


def screening_questions(observation):
    return [
        {
            "id": field["id"],
            "prompt": field["label"],
            "required": field["requirement"] == "required",
        }
        for field in observation["fields"]
        if field["category"] == "question"
        or (
            field["category"] == "cover_letter"
            and field["requirement"] == "required"
        )
    ]


def map_disclosures(fields, profile, answers, file):
    first, _, last = (profile.get("full_name") or "").partition(" ")
    mapped = {key: value for key, value in profile.items() if isinstance(value, str)}
    mapped |= {
        "first_name": first if last and " " not in last else "",
        "last_name": last if " " not in last else "",
    }
    for ref in profile.get("portfolio") or []:
        target = ref["locator"]
        if public_link(target, "linkedin.com"):
            mapped["linkedin"] = target
        elif public_link(target, "github.com"):
            mapped["github"] = target
    rows = []
    for field in fields:
        # Empty placeholder options are not meaningful employer answer choices.
        field = field | {"choices": [c for c in field.get("choices", []) if c.strip()]}
        category = field["category"]
        value = None
        if (
            category == "cv"
            and field["type"] == "file"
            and (
                not field.get("accept")
                or ".pdf" in field["accept"].casefold()
                or "application/pdf" in field["accept"].casefold()
            )
        ):
            value = file
        elif field["type"] in {"text", "email", "url", "tel", "textarea"}:
            if category in ALIASES.values():
                value = mapped.get(category)
            elif category == "question":
                value = answers.get(field["id"])
        rows.append(field | {"value": value, "action": "preview" if value else "candidate_review"})
    return rows


def public_link(url, domain):
    host = urlsplit(url).hostname or ""
    return host == domain or host.endswith("." + domain)


def review_preview(rows, path, *, channel="msedge", headless=False):
    """Populate only a generated form. This context never has network or page scripts."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise QueueError("Install the optional browser dependencies") from exc
    markup = []
    for i, row in enumerate(rows):
        label = html.escape(row["label"])
        kind = "file" if row["type"] == "file" else "text"
        markup.append(f'<p><label for="f{i}">{label}</label> <input id="f{i}" type="{kind}"></p>')
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=channel, headless=headless)
        try:
            context = browser.new_context(
                offline=True, java_script_enabled=False, accept_downloads=False
            )
            context.route("**/*", lambda route: route.abort())
            page = context.new_page()
            page.set_content("<h1>Offline application review</h1>" + "".join(markup))
            for i, row in enumerate(rows):
                if not row["value"]:
                    continue
                field = page.locator(f"#f{i}")
                if row["type"] == "file":
                    field.set_input_files(row["value"])
                    if field.evaluate("(element) => element.files.length") != 1:
                        raise QueueError("Offline preview attachment could not be verified")
                else:
                    field.fill(row["value"])
                    if field.input_value() != row["value"]:
                        raise QueueError("Offline preview field could not be verified")
            path.parent.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(path), full_page=True)
        finally:
            browser.close()
    return str(path.resolve())


def prepare_review(queue, app, observation, *, authorised, path, channel, headless):
    if not authorised:
        raise QueueError("Preparation requires explicit candidate authorisation for offline review")
    if (
        observation["availability"] != "open"
        or not observation["form_accessible"]
        or observation["authentication"] == "required"
        or datetime.fromisoformat(observation["observed_at"])
        < datetime.now(UTC) - timedelta(days=1)
    ):
        raise QueueError("A current verified open vacancy and accessible form are required")
    view = queue.view(app)
    if view["issues"]:
        raise QueueError("Resolve application eligibility and history blockers before preparation")
    result = quality_status(queue, app)
    if result["outcome"] not in PASSING:
        raise QueueError("A current passing materials quality assessment is required")
    if app.state in {
        State.CLOSED,
        State.WITHDRAWN,
        State.SUBMITTED,
        State.SUBMITTING,
        State.UNVERIFIED,
    }:
        raise QueueError("The application lifecycle prohibits further preparation")
    if observation.get("vacancy_fingerprint") != vacancy_identity(view["vacancy"]):
        raise QueueError("The vacancy identity changed; inspect the employer destination again")
    _, response = load_materials(queue.repo, app.id, app.materials_version)
    if not isinstance(response, NativeHostedResponse):
        raise QueueError("Native materials are required for preparation")
    exports = native_exports(queue.repo, app.id, app.materials_version, response)
    request = queue.load_request(app.id, response.source_request_id)
    profile = next(
        (item.record for item in request.evidence if item.record.get("kind") == "profile"), {}
    )
    rows = map_disclosures(
        observation["fields"],
        profile,
        {answer.question_id: answer.text for answer in response.answers},
        next(file for file in exports["files"] if file.endswith(".pdf")),
    )
    image_path = review_preview(rows, path, channel=channel, headless=headless)
    return {
        "mode": "offline_review",
        "screenshot": image_path,
        "fields": [{key: value for key, value in row.items() if key != "value"} for row in rows],
        "stop": "before_any_employer_disclosure",
    }
