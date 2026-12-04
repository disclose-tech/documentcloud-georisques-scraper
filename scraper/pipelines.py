# Item Pipelines

import datetime
import os
import re
import unicodedata
from urllib.parse import urlencode
import logging
import json

import ftfy
from scrapy import Request
from scrapy.exceptions import DropItem
from itemadapter import ItemAdapter

from .date_corrections import DATE_CORRECTIONS
from .event_data import load_archive
from .file_types import is_supported
from .log import SilentDropItem
from .spiders.georisques_api import build_zip_key


# File extensions to drop from the end of a title. Whitelisted deliberately:
# stripping any trailing ".something" would also eat date fragments ("AP du
# 12.03.2024"), abbreviations the source really uses (".geo", ".ic", ".vf") and
# company forms ("Rapport S.A.R.L").
TITLE_EXTENSIONS = ["pdf", "pdfa", "doc", "docx", "odt", "rtf", "txt"]

# One or more of those extensions (case-insensitive)at the very end of the title
TITLE_EXTENSIONS_RE = re.compile(
    r"(?:\s*\.(?:" + "|".join(TITLE_EXTENSIONS) + r"))+$", re.IGNORECASE
)


def beautify_title(title):
    """Beautify a document title, removing underscores and trailing spaces

    "2023_1764_RAP_NOVAWOOD__VI-27-06-2023.pdf"
        -> "2023 1764 RAP NOVAWOOD VI-27-06-2023"
    """

    beautified = title.replace("_", " ")

    # Replace consecutive whitespace characters with a single space
    # then drop any leading or trailing whitespace
    beautified = re.sub(r"\s+", " ", beautified).strip()

    # Underscores have been handled above, so filenames with a trailing underscore
    # i.e. "rapport.pdf_" are correctly removed.
    beautified = TITLE_EXTENSIONS_RE.sub("", beautified).strip()

    # DocumentCloud rejects an empty title, so if beautifying consumed the whole
    # value (a name made only of underscores, say) keep the raw one.
    return beautified or title


TITLE_FORMAT = "v2"


def build_title(doc_type, original):
    """`<doc_type> - <beautified filename>`; the filename alone for `Autre`, whose content is the filename."""
    if not doc_type or doc_type == "Autre":
        return beautify_title(original)
    return f"{doc_type} - {beautify_title(original)}"


class SpiderPipeline:
    """Base class for pipelines that need access to the spider instance.

    Provides from_crawler() to store the spider as self.spider, so methods
    don't need the (deprecated) spider argument.
    """

    @classmethod
    def from_crawler(cls, crawler):
        pipeline = cls()
        pipeline.spider = crawler.spider
        return pipeline


class ParseDatePipeline:
    """Parse dates from scraped data."""

    def process_item(self, item):
        """Parses date from the extracted string"""

        # Publication/inspection date
        publication_dt = datetime.datetime.strptime(item["date"], "%Y-%m-%d")

        publication_time = publication_dt.strftime("%H:%M:%S UTC")
        item["datetime"] = item["date"] + " " + publication_time

        item["datetime_dcformat"] = (
            publication_dt.isoformat(timespec="microseconds") + "Z"
        )

        return item


class DateCorrectionPipeline:
    """Override dates for specific documents using DATE_CORRECTIONS lookup."""

    def process_item(self, item):
        corrected = DATE_CORRECTIONS.get(item["identifiant_fichier"])
        if corrected is not None:
            item["date"] = corrected
            dt = datetime.datetime.strptime(corrected, "%Y-%m-%d")
            item["datetime"] = corrected + " " + dt.strftime("%H:%M:%S UTC")
            item["datetime_dcformat"] = dt.isoformat(timespec="microseconds") + "Z"
        return item


class CleanTextPipeline:
    """Repair encoding artifacts in human-readable text fields.

    Géorisques's own data holds some UTF-8 read as Latin-1 ("PÃ©zenas") and may hold
    HTML entities ("&amp;"). ftfy.fix_text repairs both in one pass and leaves correct
    text unchanged (it also straightens curly quotes: ’ becomes ').
    """

    TEXT_FIELDS = ("nom", "raison_sociale", "adresse", "commune")

    def process_item(self, item):
        adapter = ItemAdapter(item)
        for field in self.TEXT_FIELDS:
            value = adapter.get(field)
            if isinstance(value, str) and value:
                # unescape_html=True (not "auto") so entities are always
                # unescaped, even in values that also contain a literal "<".
                adapter[field] = ftfy.fix_text(value, unescape_html=True).strip()
        return item


class DocTypePipeline:
    """Classify the raw original_doc_type into a normalised doc_type."""

    MAPPING = {
        "AP d'autorisation":                         "Arrêté préfectoral d'autorisation",
        "AP de mesures d'évaluations et/ou remèdes": "Autre arrêté préfectoral",
        "AP de rejet":                               "Arrêté préfectoral de refus ou rejet",
        "AP enregistrement":                         "Arrêté préfectoral d'enregistrement",
        "AP levée de mise en demeure":               "Arrêté préfectoral de levée de mise en demeure",
        "AP mesures conservatoires":                 "Arrêté préfectoral de mesures conservatoires",
        "AP mesures d'urgence":                      "Arrêté préfectoral de mesures d'urgence",
        "AP mise en demeure":                        "Arrêté préfectoral de mise en demeure",
        "AP prescriptions complémentaires":          "Arrêté préfectoral de prescriptions complémentaires",
        "AP prescriptions spéciales":                "Arrêté préfectoral de prescriptions spéciales",
        "AP refus":                                  "Arrêté préfectoral de refus ou rejet",
        "AP servitude d'utilité publique":           "Arrêté préfectoral de servitude d'utilité publique",
        "Arrêté de mise en demeure":                 "Arrêté préfectoral de mise en demeure",
        "Arrêté préfectoral":                        "Autre arrêté préfectoral",
        "Autre":                                     "Autre",
        "Autres":                                    "Autre",
        "Document de procédure":                     "Document de procédure",
        "Fiche Seveso":                              "Fiche Seveso",
        "Inspection":                                "Rapport d'inspection",
        "Opposition explicite":                      "Arrêté préfectoral de refus ou rejet",
        "Projet de prescriptions d'un contributeur": "Projet de prescriptions d'un contributeur",
        "Rapport":                                   "Rapport d'inspection",
        "Rapport d'AP d'autorisation":               "Arrêté préfectoral d'autorisation",
        "Rapport d'inspection":                      "Rapport d'inspection",
    }

    @staticmethod
    def _strip_accents(s):
        return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()

    def process_item(self, item):
        raw = item["original_doc_type"] or ""
        if raw in self.MAPPING:
            item["doc_type"] = self.MAPPING[raw]
        elif re.search(r"\bAP\b", raw) or "arrete prefectoral" in self._strip_accents(raw).lower():
            item["doc_type"] = "Autre arrêté préfectoral"
        else:
            item["doc_type"] = "Autre"
        return item


class TitlePipeline:
    """Derive a beautified title, keeping the raw value in the `original_filename` metadata"""

    def process_item(self, item):
        if item["nom"]:
            item["original_filename"] = item["nom"]
            item["title"] = build_title(item["doc_type"], item["nom"])
        else:
            # DocumentCloud requires a title; type + date, without repeating the type.
            item["original_filename"] = f"{item['original_doc_type']} ({item['date']})"
            item["title"] = f"{item['doc_type']} ({item['date']})"
        zip_path = ItemAdapter(item).get("zip_path")
        if zip_path:
            # Titled from its own path in the archive, cleaned as CleanTextPipeline cleans `nom`;
            # original_filename keeps the archive's name
            stem, extension = os.path.splitext(zip_path)
            name = stem if is_supported(extension.lstrip(".").lower()) else zip_path
            name = ftfy.fix_text(name, unescape_html=True).strip()
            item["title"] = build_title(item["doc_type"], name.replace("/", " - "))
        return item


class FullURLPipeline:

    def process_item(self, item):

        if item["original_doc_type"] == "Rapport d'inspection":
            item["url"] = (
                f"https://georisques.gouv.fr/webappReport/ws/installations/inspection/{item['identifiant_fichier']}"
            )
        else:
            item["url"] = (
                f"https://georisques.gouv.fr/webappReport/ws/installations/document/{item['identifiant_fichier']}"
            )

        return item


class InseeCodePipeline(SpiderPipeline):
    """Resolve a missing code_commune_insee via the geopf.fr geocoder.

    Drops (non-silently) any item whose INSEE code cannot be resolved, so
    documents without it are not uploaded.
    """

    GEOCODER_URL = "https://data.geopf.fr/geocodage/search/"

    def open_spider(self):

        self.cache = {}

    async def process_item(self, item):
        adapter = ItemAdapter(item)

        # A blanked installation's place is withheld, and the metadata updater doesn't geocode it either
        if adapter.get("code_commune_insee") or not adapter.get("raison_sociale"):
            return item

        code_postal = adapter.get("code_postal")
        commune = adapter.get("commune")
        if not code_postal or not commune:
            raise DropItem(
                f"No INSEE code and missing postal code/commune "
                f"(postal={code_postal!r}, commune={commune!r})"
            )

        cache_key = (code_postal, commune)
        if cache_key in self.cache:
            result = self.cache[cache_key]
            self.spider.logger.debug(
                f"INSEE cache hit for {commune} ({code_postal})"
            )
        else:
            # A transient lookup failure raises DropItem and is not cached.
            result = await self.geocode_commune(commune, code_postal)
            self.cache[cache_key] = result

        if "error" in result:
            raise DropItem(result["error"])

        item["code_commune_insee"] = result["code_insee"]
        if result["commune"]:
            item["commune"] = result["commune"]
        return item

    async def geocode_commune(self, commune, code_postal):
        """Geocode (commune, code_postal) -> resolution dict.

        Returns {"code_insee": ..., "commune": <corrected name or None>} on success
        or {"error": <reason>} for a deterministic miss (both cacheable). Raises
        DropItem for transient failures so the caller does not cache them.
        """

        # A "?" standing for a lost letter (a few are in Géorisques's own data) defeats the
        # geocoder: query without it, and take the geocoder's name for the commune
        commune_corrupted = "?" in commune
        commune_query = commune.replace("?", "").strip() if commune_corrupted else commune

        query = urlencode({"q": f"{code_postal} {commune_query}", "limit": 1})
        url = f"{self.GEOCODER_URL}?{query}"

        try:
            # Cap retries/timeout so a failure can't stall for minutes per item.
            request = Request(url, meta={"max_retry_times": 1, "download_timeout": 10})
            response = await self.spider.crawler.engine.download_async(request)
            features = json.loads(response.text).get("features", [])
        except Exception as e:
            raise DropItem(f"INSEE lookup failed for {commune} ({code_postal}): {e}")

        if not features:
            return {"error": f"No INSEE match for {commune} ({code_postal})"}

        props = features[0]["properties"]
        code_insee = props.get("citycode")
        if not code_insee:
            return {
                "error": f"No citycode in geocoder result for {commune} ({code_postal})"
            }

        self.spider.logger.debug(
            f"Resolved INSEE code {code_insee} for {commune} ({code_postal})"
        )

        # If the source commune name was corrupted (contained "?"), back-fill the
        # clean name from the geocoder result. Guard on a matching postcode.
        corrected = None
        if commune_corrupted and props.get("postcode") == code_postal:
            corrected = props.get("city") or props.get("name")
            if corrected:
                self.spider.logger.info(
                    f"Corrected commune name {commune!r} -> {corrected!r}"
                )

        return {"code_insee": code_insee, "commune": corrected}


class UploadLimitPipeline(SpiderPipeline):
    """Sends the signal to close the spider once the upload limit is attained."""

    def open_spider(self):
        self.number_of_docs = 0

    def process_item(self, item):
        spider = self.spider
        self.number_of_docs += 1

        if spider.upload_limit == 0 or self.number_of_docs < spider.upload_limit + 1:
            return item
        else:
            spider.upload_limit_attained = True
            raise SilentDropItem("Upload limit exceeded.")


class TagDepartmentsPipeline:

    def process_item(self, item):

        adapter = ItemAdapter(item)

        if adapter.get("code_commune_insee"):
            codes_outre_mer = ["97", "98"]
            if item["code_commune_insee"][:2] in codes_outre_mer:
                item["departments"] = item["code_commune_insee"][:3]
            else:
                item["departments"] = item["code_commune_insee"][:2]

        return item


# Name of an installation Géorisques blanked (no raison sociale). Kept identical in the
# metadata updater (utils.WITHHELD_NAME)
WITHHELD_NAME = "Exploitant non diffusé"

# DocumentCloud refuses a `data` value longer than this; a path in a ZIP could exceed it
DC_MAX_DATA_LENGTH = 300


class UploadPipeline(SpiderPipeline):
    """Upload document to DocumentCloud & store event data."""

    # Number of uploads between two saves of the event data on DocumentCloud
    EVENT_DATA_SAVE_INTERVAL = 25

    def count_documents(self, event_data):
        """Counts the number of documents in event_data"""
        return sum([len(event_data[x]) for x in event_data.keys()])

    def open_spider(self):
        spider = self.spider
        documentcloud_logger = logging.getLogger("documentcloud")
        documentcloud_logger.setLevel(logging.WARNING)
        squarelet_logger = logging.getLogger("squarelet")
        squarelet_logger.setLevel(logging.WARNING)

        # True when spider.event_data differs from what is stored on DocumentCloud
        self.has_unsaved_changes = False
        self.unsaved_uploads = 0

        # Archived event data (loaded from disk, never stored on DocumentCloud),
        # as sets for fast lookups
        spider.archived_event_data = {
            code_aiot: set(file_ids) for code_aiot, file_ids in load_archive().items()
        }
        spider.logger.info(
            f"Loaded archived event data ({len(spider.archived_event_data)} installations, "
            f"{self.count_documents(spider.archived_event_data)} documents)"
        )

        if not spider.dry_run:
            try:
                spider.logger.info("Loading event data from DocumentCloud...")
                spider.event_data = spider.load_event_data()
            except Exception as e:
                raise Exception("Error loading event data").with_traceback(
                    e.__traceback__
                )
        else:
            # Load from json if present
            try:

                with open(spider.event_data_file, "r") as file:
                    spider.logger.info(
                        f"Loading event data from local JSON file {spider.event_data_file}..."
                    )
                    data = json.load(file)
                    spider.event_data = data
            except:
                spider.event_data = None

        if spider.event_data:
            spider.logger.info(
                f"Loaded event data ({len(spider.event_data)} installations, {self.count_documents(spider.event_data)} documents)"
            )
        else:
            spider.logger.info("No event data was loaded.")
            spider.event_data = {}

        # Remove the documents that have been archived
        removed = 0
        for code_aiot in list(spider.event_data):
            archived_ids = spider.archived_event_data.get(code_aiot)
            if not archived_ids:
                continue
            file_ids = [x for x in spider.event_data[code_aiot] if x not in archived_ids]
            removed += len(spider.event_data[code_aiot]) - len(file_ids)
            if file_ids:
                spider.event_data[code_aiot] = file_ids
            else:
                del spider.event_data[code_aiot]
        if removed:
            spider.logger.info(
                f"Removed {removed} archived documents from event data "
                f"({len(spider.event_data)} installations, "
                f"{self.count_documents(spider.event_data)} documents remaining)"
            )
            self.has_unsaved_changes = True

    def store_event_data(self):
        """Stores the event data on DocumentCloud (only from the web interface)."""

        spider = self.spider

        if spider.dry_run or not spider.run_id:
            return

        try:
            spider.store_event_data(spider.event_data)
        except Exception as e:
            # Kept in memory: stored with the next batch or when the spider closes
            spider.logger.warning(f"Error storing event data: {e!r}")
        else:
            self.has_unsaved_changes = False
            self.unsaved_uploads = 0
            spider.logger.info(
                f"Stored event data ({len(spider.event_data)} installations, "
                f"{self.count_documents(spider.event_data)} documents, "
                f"{len(json.dumps(spider.event_data)) / 1000:.1f} KB)"
            )

    def add_to_event_data(self, code_aiot, key):
        """Add a file id, or a ZIP document's key (build_zip_key), to the event data."""
        self.spider.event_data.setdefault(code_aiot, []).append(key)
        self.has_unsaved_changes = True

    def process_item(self, item):

        spider = self.spider

        # Per-doc time limit: enforces during the upload phase, when the page-level
        # check no longer fires. Dropping the rest lets the spider close on its own.
        if spider.time_limit_reached():
            raise SilentDropItem("Time limit reached.")

        adapter = ItemAdapter(item)
        zip_path = adapter.get("zip_path")
        key = build_zip_key(item["identifiant_fichier"], zip_path) if zip_path else item["identifiant_fichier"]

        data = {
            "event_data_key": (item["code_aiot"] + "/" + key)[:DC_MAX_DATA_LENGTH],
            "source_scraper": "Géorisques Scraper",
            # Metadonnées fichier
            "date": item["date"],
            "datetime": item["datetime"],
            "file_id": item["identifiant_fichier"],
            "source_file_url": item["url"],
            "source_page_url": item["installation_url"],
            "original_filename": item["original_filename"],
            "original_doc_type": item["original_doc_type"],
            "doc_type": item["doc_type"],
            "title_format": TITLE_FORMAT,
            # Metadonnées installation
            "installation_aiot_code": item["code_aiot"],
        }
        if zip_path:
            data["source_file_zip_path"] = zip_path[:DC_MAX_DATA_LENGTH]

        if adapter.get("departments"):
            data["departments"] = item["departments"]

        # These are not always there
        for k, v in {
            "code_naf": "installation_naf_code",
            "siret": "installation_siret",
            "statut_seveso": "installation_seveso_status",
            "ied": "installation_ied",
            "priorite_nationale": "installation_national_priority",
            "etat_activite": "installation_activity_status",
            "regime": "installation_regime",
            "adresse": "installation_address",
            "code_postal": "installation_postal_code",
            "code_commune_insee": "installation_municipality_insee_code",
            "commune": "installation_municipality",
            "raison_sociale": "installation_name",
            "themes": "installation_topics",
            "nomenclature_sections": "installation_nomenclature_sections",
        }.items():
            if adapter.get(k):
                data[v] = item[k]

        upload_options = {}
        if adapter.get("original_extension"):
            upload_options["original_extension"] = item["original_extension"]

        try:
            if not spider.dry_run:
                spider.client.documents.upload(
                    adapter.get("local_file_path") or item["url"],
                    **upload_options,
                    project=spider.target_project,
                    title=item["title"],
                    description=f"{adapter.get('raison_sociale') or WITHHELD_NAME} ({item['code_aiot']})",
                    source="georisques.gouv.fr",
                    # publish_at=item["datetime_dcformat"],
                    language="fra",
                    access=spider.access_level,
                    data=data,
                )
        except Exception as e:
            raise Exception("Upload error").with_traceback(e.__traceback__)

        else:  # No upload error, add to event_data
            spider.logger.debug(f"Uploaded {item['url']} to DocumentCloud")

            self.add_to_event_data(item["code_aiot"], key)
            self.unsaved_uploads += 1

            # A ZIP counts as uploaded once all its documents are, in this run or an earlier one
            if zip_path and all(
                spider.is_doc_from_zip_known(item["code_aiot"], item["identifiant_fichier"], path)
                for path in item["zip_supported_paths"]
            ):
                self.add_to_event_data(item["code_aiot"], item["identifiant_fichier"])
                self.store_event_data()
            # Save event data by batches of uploads
            elif self.unsaved_uploads >= self.EVENT_DATA_SAVE_INTERVAL:
                self.store_event_data()

        finally:
            if adapter.get("local_file_path") and os.path.exists(item["local_file_path"]):
                os.remove(item["local_file_path"])

        return item

    def close_spider(self):
        """Store event data when the spider closes."""

        spider = self.spider

        if not spider.dry_run and spider.run_id:
            if self.has_unsaved_changes or spider.event_data_changed:
                self.store_event_data()
            else:
                spider.logger.info("No changes to event data, not storing it.")

            if spider.upload_event_data:
                # Upload the event_data to the DocumentCloud interface
                now = datetime.datetime.now()
                timestamp = now.strftime("%Y%m%d_%H%M")
                filename = f"event_data_Georisques_{timestamp}.json"

                with open(filename, "w+") as event_data_file:
                    json.dump(spider.event_data, event_data_file)
                    spider.upload_file(event_data_file)
                spider.logger.info(
                    "Uploaded event data to the Documentcloud interface."
                )

        if not spider.run_id:
            with open(spider.event_data_file, "w") as file:
                json.dump(spider.event_data, file)
                spider.logger.info(
                    f"Saved file {spider.event_data_file} ({len(spider.event_data)} installations, {self.count_documents(spider.event_data)} documents)"
                )


class MailPipeline(SpiderPipeline):
    """Send scraping run report."""

    def open_spider(self):
        self.items_ok = []
        self.items_with_error = []

    def process_item(self, item):

        self.items_ok.append(item)

        return item

    def close_spider(self):

        spider = self.spider

        def print_item(item, error=False):
            item_string = f"""
            title: {item["title"]}
            original_filename: {item["original_filename"]}
            original_doc_type: {item["original_doc_type"]}
            publication_date: {item["date"]}
            source_file_url: {item["url"]}
            source_page_url: {item["installation_url"]}
            """

            return item_string

        def print_file(item):
            """A file the spider left out, before the pipelines named and titled it."""
            return f"""
            nom: {item["nom"]}
            original_doc_type: {item["original_doc_type"]}
            publication_date: {item["date"]}
            source_file_url: {item["url"]}
            source_page_url: {item["installation_url"]}
            """

        subject = f"Géorisques Scraper {str(spider.target_years[0])}-{str(spider.target_years[-1])} (New: {len(self.items_ok)}) [{spider.run_name}]"

        errors_content = f"ERRORS ({len(self.items_with_error)})\n\n" + "\n\n".join(
            [print_item(item, error=True) for item in self.items_with_error]
        )

        ok_content = f"SCRAPED ITEMS ({len(self.items_ok)})\n\n" + "\n\n".join(
            [print_item(item) for item in self.items_ok]
        )

        not_uploaded_content = f"NOT UPLOADED ({len(spider.not_uploaded)})\n\n" + "\n\n".join(
            [
                f"{reason} ({'given up' if given_up else 'tried again next run'})\n{print_file(item)}"
                for item, reason, given_up in spider.not_uploaded
            ]
        )

        partial = []
        for file_id, archive in spider.archives.items():
            item = archive["item"]
            if not archive["supported"] or spider.is_known(item["code_aiot"], file_id):
                continue
            done = sum(spider.is_doc_from_zip_known(item["code_aiot"], file_id, path) for path in archive["supported"])
            partial.append(f"{done} of {len(archive['supported'])} documents\n{print_file(item)}")
        partial_content = f"PARTIALLY UPLOADED ZIPS ({len(partial)}), the rest tried again next run\n\n" + "\n\n".join(partial)

        left_out = [
            f"{archive['item']['url']}: {zip_path} ({reason})"
            for archive in spider.archives.values()
            for zip_path, reason in archive["skipped"]
        ]
        left_out_content = f"FROM ZIPS, NEVER UPLOADED ({len(left_out)})\n\n" + "\n".join(left_out)

        start_content = f"Géorisques Scraper Addon Run {spider.run_id}"

        content = "\n\n".join(
            [start_content, errors_content, not_uploaded_content, partial_content, left_out_content, ok_content]
        )

        if not spider.dry_run and spider.email_report:
            spider.send_mail(subject, content)
