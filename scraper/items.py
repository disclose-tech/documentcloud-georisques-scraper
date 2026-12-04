"""Models for the scraped items."""

from scrapy.item import Item, Field


class GeorisquesItem(Item):

    code_aiot = Field()

    # Document metadata
    date = Field()
    datetime = Field()
    datetime_dcformat = Field()
    identifiant_fichier = Field()
    nom = Field()
    title = Field()
    original_filename = Field()
    url = Field()
    original_doc_type = Field()
    doc_type = Field()

    original_extension = Field()
    zip_path = Field()
    local_file_path = Field()
    zip_supported_paths = Field()

    # Installation metadata
    raison_sociale = Field()
    adresse = Field()
    code_postal = Field()
    code_commune_insee = Field()
    departments = Field()
    commune = Field()
    code_naf = Field()
    siret = Field()
    statut_seveso = Field()
    ied = Field()
    priorite_nationale = Field()
    etat_activite = Field()
    regime = Field()
    installation_url = Field()

    themes = Field()
    nomenclature_sections = Field()
