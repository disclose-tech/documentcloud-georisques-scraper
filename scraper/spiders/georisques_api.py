"""Crawls the Géorisques installations API and yields one item per document not uploaded yet."""

from datetime import datetime
import math
import re

import scrapy
from scrapy import signals
from scrapy.exceptions import CloseSpider, DontCloseSpider

from ..items import GeorisquesItem

# The JSON API, not the CSV export: the export is Latin-1 and writes "?" for every
# character Latin-1 lacks (’ œ –), which no decoding can bring back
API_ENDPOINT = "https://georisques.gouv.fr/api/v1/installations_classees?page_size={page_size}&page={page}"

# Géorisques resets or cuts large responses: 200-row pages, a failing one fetched again as 2 × 100
PAGE_SIZE = 200
SPLIT_SIZE = 100
# Seconds before each round that retries the SPLIT_SIZE pages still failing once the others are read
RETRY_ROUND_DELAYS = (60, 300, 900)

# Installation column (the CSV export's names, which the code below reads) -> JSON key
INSTALLATION_COLUMNS = {
    "raisonSociale": "raisonSociale",
    "adresse1": "adresse1",
    "adresse2": "adresse2",
    "adresse3": "adresse3",
    "codePostal": "codePostal",
    "codeInsee": "codeInsee",
    "commune": "commune",
    "codeNaf": "codeNaf",
    "numeroSiret": "siret",
    "statutSeveso": "statutSeveso",
    "ied": "ied",
    "prioriteNationale": "prioriteNationale",
    "etatActivite": "etatActivite",
    "regimeVigueur": "regime",
    "bovins": "bovins",
    "porcs": "porcs",
    "volailles": "volailles",
    "carriere": "carriere",
    "eolienne": "eolienne",
    "industrie": "industrie",
}

INSTALLATION_PAGE_URL = "https://www.georisques.gouv.fr/risques/installations/donnees/details/{code_aiot}"

# Start of synchronized block

# Kept identical across scraper & metadata updater:
# any difference makes the updater rewrite every new upload the day after.

# Whole address parts that only stand in for a missing value, as Géorisques's data has them
ADDRESS_PLACEHOLDER = re.compile(r"(?i)x+|0+|n[ée]ant|inconnue?|adresse inconnue|sans adresse|nd|na")
# Separators left at either end once parts are joined or dropped ("3 rue X -", "- DE OLIVIERA")
ADDRESS_EDGES = re.compile(r"^[\s\-–—‑/,;:]+|[\s\-–—‑/,;:]+$")


def column_value(value):
    """A JSON value as the CSV export wrote it: "" for null, "true"/"false" for booleans."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def installation_row(record):
    """One JSON installation as the row the CSV export gave, under its column names."""
    row = {column: column_value(record.get(key)) for column, key in INSTALLATION_COLUMNS.items()}
    row["codeAiot"] = record["codeAIOT"]
    row["url"] = INSTALLATION_PAGE_URL.format(code_aiot=record["codeAIOT"])
    return row


def tidy_whitespace(text):
    """Strip, and turn any run of 2+ whitespace characters into one space (a lone NBSP stays)."""
    return re.sub(r"\s{2,}", " ", text.strip())


def build_address(row):
    """Join adresse1/2/3 into one address.

    Drops a part with no letter or digit (" -- ", "/"), a placeholder, or a repeat of an earlier part.
    """
    parts = []
    for i in (1, 2, 3):
        part = tidy_whitespace(str(row.get(f"adresse{i}", "")))
        if not re.search(r"[^\W_]", part) or ADDRESS_PLACEHOLDER.fullmatch(part):
            continue
        # "Lieu--dit" -> "Lieu-dit"; an arrow ("BORDEAUX --> TOULOUSE") stays
        part = re.sub(r"-{2,}(?!>)", "-", part)
        if part.lower() not in (kept.lower() for kept in parts):
            parts.append(part)
    return ADDRESS_EDGES.sub("", " ".join(parts))

# End of synchronized block

def add_installation_metadata(item, row, rubriques):
    """Copy an installation's metadata onto one of its documents' items."""
    item["installation_url"] = row["url"]

    # These are not always present
    for k, v in {
        "codeNaf": "code_naf",
        "numeroSiret": "siret",
        "statutSeveso": "statut_seveso",
        "ied": "ied",
        "prioriteNationale": "priorite_nationale",
        "etatActivite": "etat_activite",
        "regimeVigueur": "regime",
        "codePostal": "code_postal",
        "codeInsee": "code_commune_insee",
        "commune": "commune",
        "raisonSociale": "raison_sociale",
    }.items():
        # Tidy whitespaces like the metadata updater does.
        info_value = tidy_whitespace(row[k])

        if info_value:
            item[v] = info_value

    installation_themes = []
    for category in [
        "bovins",
        "porcs",
        "volailles",
        "carriere",
        "eolienne",
        "industrie",
    ]:
        if row[category] == "true":
            installation_themes.append(category)

    if installation_themes:
        item["themes"] = installation_themes

    # Rubriques ICPE de l'installation (nomenclature), dédupliquées et triées
    if rubriques:
        item["nomenclature_sections"] = rubriques

    address = build_address(row)
    if address:
        item["adresse"] = address

    return item


class GeorisquesAPISpider(scrapy.Spider):

    name = "georisques_api_spider"

    upload_limit_attained = False

    time_limit_attained = False

    # Stamped at import (process start): setup time counts toward the limit.
    start_time = datetime.now()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Set from the first page that answers: Géorisques's installation count and our page count
        self.results = None
        self.last_page = None
        self.split_pages = 0
        self.failed_pages = []
        self.seen_installations = set()
        self.duplicate_installations = 0
        # Pages whose next page was asked for, so a retried page doesn't ask twice
        self.chained = set()
        self.put_aside = []
        self.retry_round = 0
        self.retry_waiting = False

    @classmethod
    def from_crawler(cls, crawler, *args, **kwargs):
        spider = super().from_crawler(crawler, *args, **kwargs)
        crawler.signals.connect(spider.retry_put_aside, signal=signals.spider_idle)
        return spider

    def time_limit_reached(self):
        """Return True once the run exceeds its time limit."""

        if self.time_limit and not self.time_limit_attained:
            elapsed = (datetime.now() - self.start_time).total_seconds()
            if elapsed > self.time_limit * 60:
                self.time_limit_attained = True

        return self.time_limit_attained

    def check_time_limit(self):
        """Closes the spider automatically if it reaches a specified duration"""

        self.logger.debug(f"Checking time limit ({self.time_limit} min)")

        if self.time_limit_reached():
            raise CloseSpider(f"Closed due to time limit ({self.time_limit} minutes)")

    def is_known(self, code_aiot, file_id):
        """Whether the file was already uploaded (archived or live event data)."""
        return file_id in self.archived_event_data.get(
            code_aiot, ()
        ) or file_id in self.event_data.get(code_aiot, ())

    def check_upload_limit(self):
        """Closes the spider if the upload limit is attained."""
        if self.upload_limit_attained:
            raise CloseSpider("Closed due to max documents limit.")


    def page_request(self, page):
        return scrapy.Request(
            API_ENDPOINT.format(page_size=PAGE_SIZE, page=page),
            callback=self.parse,
            errback=self.page_failed,
            cb_kwargs=dict(page=page),
            meta={"max_retry_times": 1},
        )

    async def start(self):
        self.logger.info("Requesting first page...")
        yield self.page_request(1)

    def next_page(self, page):
        """The request for the next page, unless we are already on the last one."""
        if page in self.chained:
            return
        if self.last_page is None:
            self.logger.warning(
                f"No page answered up to page {page}, so Géorisques's installation count is unknown: "
                "the crawl goes on once a retry round reads this page."
            )
            return
        self.chained.add(page)
        if page < self.last_page:
            yield self.page_request(page + 1)

    def read_body(self, response):
        """The page's JSON body, or None when it is cut short or lacks its records (a 200 all the same).

        The first body read also sets ``results`` and ``last_page``.
        """
        try:
            body = response.json()
            if not isinstance(body["data"], list) or not isinstance(body["results"], int):
                return None
        except (ValueError, KeyError, TypeError):
            return None
        if self.last_page is None:
            self.results = body["results"]
            # A split page reports its own page count, so count from the total
            self.last_page = math.ceil(self.results / PAGE_SIZE)
        return body

    def parse(self, response, page):
        self.check_upload_limit()
        self.check_time_limit()

        body = self.read_body(response)
        if body is None:
            yield from self.split(page, "its body was cut short")
            return

        self.logger.info(f"Processing page {page}/{self.last_page}...")

        yield from self.next_page(page)
        yield from self.document_items(body["data"])

    def page_failed(self, failure):
        yield from self.split(failure.request.cb_kwargs["page"], repr(failure.value))

    def split(self, page, reason):
        """Ask for ``page``'s rows again as SPLIT_SIZE pages."""
        self.logger.warning(f"Page {page} failed ({reason}): fetching it as pages of {SPLIT_SIZE}")
        self.split_pages += 1
        per_page = PAGE_SIZE // SPLIT_SIZE
        first = (page - 1) * per_page + 1
        for split_page in range(first, first + per_page):
            yield scrapy.Request(
                API_ENDPOINT.format(page_size=SPLIT_SIZE, page=split_page),
                callback=self.parse_split,
                errback=self.split_failed,
                # The last of them asks for the next page, whichever way it ends
                cb_kwargs=dict(page=page, split_page=split_page, chains=split_page == first + per_page - 1),
            )

    def parse_split(self, response, page, split_page, chains):
        self.check_upload_limit()
        self.check_time_limit()

        body = self.read_body(response)
        if chains:
            yield from self.next_page(page)
        if body is None:
            self.put_aside_or_give_up(response.request, "its body was cut short")
        else:
            self.logger.info(f"Processing page {page}/{self.last_page} as {SPLIT_SIZE}-row page {split_page}...")
            yield from self.document_items(body["data"])

    def split_failed(self, failure):
        self.put_aside_or_give_up(failure.request, repr(failure.value))
        if failure.request.cb_kwargs["chains"]:
            yield from self.next_page(failure.request.cb_kwargs["page"])

    def put_aside_or_give_up(self, request, reason):
        """Keep a failing SPLIT_SIZE page for the next retry round, or log it lost after the last one."""
        page, split_page = request.cb_kwargs["page"], request.cb_kwargs["split_page"]
        if self.retry_round < len(RETRY_ROUND_DELAYS):
            self.logger.warning(
                f"Page {page} ({SPLIT_SIZE}-row page {split_page}) failed ({reason}): "
                "tried again once the other pages are read."
            )
            # Fresh retries (RetryMiddleware counts them in meta), past the filter of URLs already seen
            self.put_aside.append(request.replace(meta={}, dont_filter=True))
            return
        self.failed_pages.append(split_page)
        self.logger.error(
            f"Page {page} ({SPLIT_SIZE}-row page {split_page}) failed after every retry round ({reason}): "
            "its documents are left for the next run."
        )

    def retry_put_aside(self):
        """On spider_idle: send the pages put aside once the round's delay is over, keeping the spider open."""
        if self.retry_waiting:
            raise DontCloseSpider
        if not self.put_aside:
            return
        delay = RETRY_ROUND_DELAYS[self.retry_round]
        self.retry_round += 1
        requests, self.put_aside = self.put_aside, []
        self.logger.warning(
            f"Retry round {self.retry_round}/{len(RETRY_ROUND_DELAYS)}: "
            f"{len(requests)} {SPLIT_SIZE}-row page(s) in {delay} s."
        )
        self.retry_waiting = True
        # Imported here: importing it at module level would install a reactor before Scrapy's
        from twisted.internet import reactor

        reactor.callLater(delay, self.send_put_aside, requests)
        raise DontCloseSpider

    def send_put_aside(self, requests):
        self.retry_waiting = False
        for request in requests:
            self.crawler.engine.crawl(request)

    # --- Items ------------------------------------------------------------------

    def document_items(self, records):
        """One item per document with a file that isn't uploaded yet, for these installation records."""
        for record in records:
            code_aiot = record["codeAIOT"]
            # Offset paging while Géorisques writes can return an installation twice
            if code_aiot in self.seen_installations:
                self.duplicate_installations += 1
                continue
            self.seen_installations.add(code_aiot)

            row = installation_row(record)
            numbers = {column_value(r.get("numeroRubrique")).strip() for r in record.get("rubriques") or []}
            rubriques = sorted(numbers - {""})

            for inspection in record.get("inspections") or []:
                file = inspection.get("fichierInspection") or {}
                if not file.get("urlFichier"):
                    continue
                item = GeorisquesItem(
                    code_aiot=code_aiot,
                    date=column_value(inspection.get("dateInspection")),
                    identifiant_fichier=file["identifiantFichier"],
                    nom=column_value(file.get("nomFichier")),
                    url=file["urlFichier"],
                    # The JSON says "Rapport d'inspection publiable"; FullURLPipeline and the doc types key on this
                    original_doc_type="Rapport d'inspection",
                )
                if not self.is_known(code_aiot, item["identifiant_fichier"]):
                    yield add_installation_metadata(item, row, rubriques)

            # Documents hors inspection
            for file in record.get("documentsHorsInspection") or []:
                if not file.get("urlFichier"):
                    continue
                item = GeorisquesItem(
                    code_aiot=code_aiot,
                    date=column_value(file.get("dateFichier")),
                    identifiant_fichier=file["identifiantFichier"],
                    nom=column_value(file.get("nomFichier")),
                    url=file["urlFichier"],
                    original_doc_type=column_value(file.get("typeFichier")),
                )
                if not self.is_known(code_aiot, item["identifiant_fichier"]):
                    yield add_installation_metadata(item, row, rubriques)

    def closed(self, reason):
        self.logger.info(
            f"Read {len(self.seen_installations)} installations of the {self.results} Géorisques counts "
            f"({self.last_page} pages of {PAGE_SIZE}, {self.split_pages} fetched as pages of {SPLIT_SIZE}, "
            f"{self.retry_round} retry round(s))."
        )
        if self.duplicate_installations:
            self.logger.warning(
                f"{self.duplicate_installations} installation(s) returned twice by the paging, skipped."
            )
        if self.failed_pages:
            self.logger.error(f"{SPLIT_SIZE}-row pages that failed: {self.failed_pages}.")
