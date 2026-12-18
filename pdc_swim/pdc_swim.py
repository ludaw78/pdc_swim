import reflex as rx
import urllib.request
import re
import html
import base64
import json
import zlib
import os
import time
from datetime import datetime
from dataclasses import dataclass, field
from typing import Optional, Union
from concurrent.futures import ThreadPoolExecutor
from pydantic import BaseModel

# Reflex force une verification de schema (check_if_schema_up_to_date=True, cablee en
# dur dans `reflex run`) a CHAQUE demarrage du backend des que db_url est configure.
# Mesure : ~2.4-4s par appel contre notre base Neon, variable, potentiellement suffisant
# pour depasser le budget de connexion de Fly (~8s) et causer des echecs de cold start
# intermittents. On la desactive uniquement en production (variable d'env dediee) tout
# en la gardant active en local pour etre alerte d'une derive de schema non migree.
# On applique nous-memes les migrations avant chaque deploiement (`reflex db migrate`),
# donc ce filet de securite automatique n'apporte rien en prod, juste du risque de timeout.
if os.environ.get("SKIP_SCHEMA_CHECK"):
    from reflex.utils import prerequisites as _reflex_prerequisites

    _reflex_prerequisites.check_schema_up_to_date = lambda: None

from .models import (
    RaceStrokeCount,  # noqa: F401  (necessaire pour reflex db / migrations)
    RaceComment,  # noqa: F401  (necessaire pour reflex db / migrations)
    User,  # noqa: F401  (necessaire pour reflex db / migrations)
    load_stroke_counts,
    save_stroke_counts as save_stroke_counts_db,
    export_all_stroke_counts,  # noqa: F401  (utilise par backup.py)
    load_comment,
    list_annotated_races,
    save_comment as save_comment_db,
    export_all_comments,  # noqa: F401  (utilise par backup.py)
    get_user_by_username,
    get_user_by_email,
    update_password_hash,
)
from .auth import (
    hash_password,
    check_password,
    make_token,
    verify_token,
    make_reset_token,
    verify_reset_token,
)
from .backup import backup_endpoint, send_email, run_backup

# ── 1. CONFIGURATION NAGEURS ─────────────────────────────────────────────────
# Pour ajouter un nageur : ajouter une entrée dans ce dict.
# La clé (ex: "tristan") est utilisée dans l'URL : app.com/?nageur=tristan
# photo : nom du fichier dans assets/ (laisser "" si pas de photo)

SWIMMERS = {
    "tristan":  {"name": "Tristan",  "birth_year": 2011, "gender": "M", "ffn_id": "3518107",  "photo": "photo_tristan.jpg"},
    "louis":    {"name": "Louis",    "birth_year": 2012, "gender": "M", "ffn_id": "3751537",  "photo": "photo_louis.jpg"},
    "anthony":  {"name": "Anthony",  "birth_year": 2010, "gender": "M", "ffn_id": "3700947",  "photo": "photo_anthony.jpg"},
    "matthieu": {"name": "Matthieu", "birth_year": 2011, "gender": "M", "ffn_id": "2982827",  "photo": "photo_matthieu.jpg"},
    "aline":    {"name": "Aline",    "birth_year": 2011, "gender": "F", "ffn_id": "3061675",  "photo": "photo_aline.jpg"},
    "nola":     {"name": "Nola",     "birth_year": 2011, "gender": "F", "ffn_id": "3231817",  "photo": "photo_nola.jpg"},
    "arthur":   {"name": "Arthur",   "birth_year": 2014, "gender": "M", "ffn_id": "3736819",  "photo": "photo_arthur.jpg"},
    "corentin": {"name": "Corentin", "birth_year": 2006, "gender": "M", "ffn_id": "2550147",  "photo": "photo_corentin.jpg"},
    "nathan":   {"name": "Nathan",   "birth_year": 2007, "gender": "M", "ffn_id": "2620213",  "photo": "photo_nathan.jpg"},
    "lise":     {"name": "Lise",     "birth_year": 2007, "gender": "F", "ffn_id": "2484563",  "photo": "photo_lise.jpg"},
    "anna":     {"name": "Anna",     "birth_year": 2011, "gender": "F", "ffn_id": "3232603",  "photo": "photo_anna.jpg"},
    # Hors groupe Philippe : affiches dans leur propre section sur l'accueil
    "olivia":   {"name": "Olivia",   "birth_year": 2010, "gender": "F", "ffn_id": "3221505",  "photo": "photo_olivia.jpg", "hors_groupe": True},
    "oscar":    {"name": "Oscar",    "birth_year": 2015, "gender": "M", "ffn_id": "3964983",  "photo": "photo_oscar.jpg", "hors_groupe": True},
}

# Intensite (en %) du bleu sur les boutons de nage : du plus faible au plus fort resultat du nageur
NAGE_COLOR_MIN_PCT = 4
NAGE_COLOR_MAX_PCT = 92
# Exposant > 1 : accentue les ecarts entre les bons resultats (souvent tres proches en points)
NAGE_COLOR_GAMMA = 2.0
# Au-dela de ce niveau (en %), le texte passe en blanc pour rester lisible sur le bleu fonce
NAGE_COLOR_WHITE_TEXT_PCT = 50

DEFAULT_SWIMMER = "tristan"  # affiché si pas de paramètre ?nageur= dans l'URL

# Hauteur d'une ligne (intermediaire/mouvement) dans la pop-up course, et hauteur
# des onglets Intermediaires/Mouvements/Commentaires qui en decoule : calculee selon
# le nombre de longueurs, plafonnee a la hauteur d'un 800m tous les 50m (16 lignes)
# + marge de 3 lignes pour eviter un scroll qui apparaissait trop tot.
DIALOG_ROW_HEIGHT_PX = 22
DIALOG_MAX_VISIBLE_ROWS = 19
DIALOG_MIN_VISIBLE_ROWS = 4

# Style standard pour masquer visuellement un texte tout en le gardant accessible
# aux lecteurs d'ecran (ex: rx.dialog.description requis par Radix mais qu'on ne
# veut pas afficher visuellement).
VISUALLY_HIDDEN_STYLE = {
    "position": "absolute", "width": "1px", "height": "1px",
    "padding": "0", "margin": "-1px", "overflow": "hidden",
    "clip": "rect(0, 0, 0, 0)", "whiteSpace": "nowrap", "border": "0",
}

# ── 2. PARSEUR ────────────────────────────────────────────────────────────────

@dataclass
class Split:
    distance_m: int
    cumulative_time: str
    lap_time: str
    half_time: Optional[str] = None

@dataclass
class Performance:
    epreuve: str
    temps_final: str
    age_categorie: str
    points: str
    club: str
    pays: str
    date: str
    type_compet: str
    competition: str
    lien_resultats: str
    splits: list[Split] = field(default_factory=list)

def strip_tags(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", text)).strip()

def find_all(pattern: str, text: str) -> list[str]:
    return re.findall(pattern, text, re.DOTALL)

def find_one(pattern: str, text: str, default: str = "") -> str:
    m = re.search(pattern, text, re.DOTALL)
    return m.group(1).strip() if m else default

def extract_split_from_cells(cells: list[str], offset: int) -> Optional[Split]:
    if offset + 3 > len(cells): return None
    dist_text = strip_tags(cells[offset])
    dist_match = re.match(r"(\d+)", dist_text)
    if not dist_match: return None
    return Split(
        distance_m=int(dist_match.group(1)),
        cumulative_time=strip_tags(cells[offset+1]),
        lap_time=strip_tags(cells[offset+2]).replace("(", "").replace(")", ""),
        half_time=strip_tags(cells[offset+3]).replace("[", "").replace("]", "") if offset + 3 < len(cells) else None
    )

def parse_splits(tippy_raw: str) -> list[Split]:
    decoded = html.unescape(tippy_raw)
    splits = []
    for row in find_all(r"<tr[^>]*>(.*?)</tr>", decoded):
        cells = find_all(r"<td[^>]*>(.*?)</td>", row)
        raw_td_attrs = find_all(r"<td([^>]*)>", row)
        separator_idx = next((i for i, attrs in enumerate(raw_td_attrs) if "border-right" in attrs), None)
        if separator_idx is not None:
            left  = extract_split_from_cells(cells, 0)
            right = extract_split_from_cells(cells, separator_idx + 1)
            if left:  splits.append(left)
            if right: splits.append(right)
        else:
            s = extract_split_from_cells(cells, 0)
            if s: splits.append(s)
    return sorted(splits, key=lambda s: s.distance_m)

def parse_row(row: str, base_url: str = "https://ffn.extranat.fr") -> Optional[Performance]:
    th = find_one(r"<th[^>]*>(.*?)</th>", row)
    if not th: return None
    tds = find_all(r"<td[^>]*>(.*?)</td>", row)
    if len(tds) < 8: return None
    tippy_matches = re.findall(r'data-tippy-content="((?:[^"\\]|\\.)*)"', tds[0], re.DOTALL)
    if not tippy_matches:
        tippy_matches = re.findall(r"data-tippy-content='((?:[^'\\]|\\.)*)'", tds[0], re.DOTALL)
    raw_tippy = tippy_matches[0] if tippy_matches else None
    splits = parse_splits(raw_tippy.replace("\\\\'", "'").replace("\\'", "'")) if raw_tippy else []
    ps = find_all(r"<p[^>]*>(.*?)</p>", tds[3])
    lien_href = find_one(r'href=["\']([^"\']+)["\']', tds[6])
    return Performance(
        epreuve=strip_tags(th),
        temps_final=strip_tags(tds[0]),
        age_categorie=strip_tags(tds[1]).strip("()"),
        points=strip_tags(tds[2]),
        club=strip_tags(tds[3].split("<p")[0]),
        pays=strip_tags(tds[3].split("<p")[2]) if len(tds[3].split("<p")) > 2 else "",
        date=strip_tags(tds[4]),
        type_compet=strip_tags(tds[5]),
        competition=strip_tags(ps[0]) if ps else strip_tags(tds[3]),
        lien_resultats=base_url + lien_href if lien_href else "",
        splits=splits
    )

# ── 3. TYPES REFLEX ───────────────────────────────────────────────────────────

class SplitRow(BaseModel):
    dist:    str
    cumul:   str
    partiel: str
    half:    str

class Top10Entry(BaseModel):
    rang:  str
    nom:   str
    temps: str
    moi:   bool

class QualifRow(BaseModel):
    picto:  str
    label:  str
    temps:  str
    ecart:  str
    qualif: bool

class Result(BaseModel):
    E: str
    T: str
    P: str
    D: str
    B: str
    S: str
    N: str
    V: str

# ── 4. CONSTANTES ─────────────────────────────────────────────────────────────

# Grilles de qualification Ligue AuRA -> National 2027 (PDF "Grilles-Ligue-AuRA-vers-National-2027").
# Colonnes : Jaune, Vert, Ligue, Challenge national, France U18 (= Open d'Ete), Elite.
# Categorie = age atteint en GRILLES_SAISON (U14 = ne en 2013 ... U18 = ne en 2009 ; U18+ = 19 ans et +).
GRILLES_SAISON = 2027
GRILLES = {
    "F": {
        "U18+": {
            "50 NL": ["30.30","29.43","29.00","27.78","26.45","26.45"],
            "100 NL": ["1:06.79","1:03.73","1:02.21","1:00.14","57.38","57.38"],
            "200 NL": ["2:25.52","2:19.08","2:15.86","2:10.93","2:04.87","2:04.87"],
            "400 NL": ["5:05.31","4:52.00","4:45.35","4:35.88","4:23.18","4:23.18"],
            "800 NL": ["10:28.04","10:07.39","9:59.00","9:28.20","9:01.01","9:01.01"],
            "1500 NL": ["19:46.59","19:22.18","19:05.00","18:13.35","17:15.27","17:15.27"],
            "50 Dos": ["35.51","33.54","33.05","31.68","29.87","29.87"],
            "100 Dos": ["1:16.09","1:12.77","1:11.11","1:08.42","1:04.64","1:04.64"],
            "200 Dos": ["2:43.76","2:36.79","2:33.30","2:28.96","2:21.53","2:21.53"],
            "50 Bra": ["38.50","37.07","36.53","35.12","33.49","33.49"],
            "100 Bra": ["1:25.89","1:22.29","1:20.49","1:17.17","1:13.47","1:13.47"],
            "200 Bra": ["3:00.78","2:56.78","2:53.00","2:47.30","2:39.62","2:39.62"],
            "50 Pap": ["32.44","31.20","30.74","29.36","27.91","27.91"],
            "100 Pap": ["1:14.65","1:11.38","1:09.75","1:05.70","1:02.25","1:02.25"],
            "200 Pap": ["2:46.89","2:39.84","2:36.32","2:28.29","2:21.55","2:21.55"],
            "200 4 N": ["2:45.65","2:38.62","2:35.12","2:29.02","2:22.11","2:22.11"],
            "400 4 N": ["5:46.03","5:36.65","5:28.75","5:16.00","4:58.73","4:58.73"],
        },
        "U18": {
            "50 NL": ["30.45","29.59","29.15","27.78","27.04","26.45"],
            "100 NL": ["1:07.13","1:04.08","1:02.53","1:00.14","58.59","57.38"],
            "200 NL": ["2:26.26","2:19.82","2:16.55","2:10.93","2:07.32","2:04.87"],
            "400 NL": ["5:06.86","4:53.55","4:46.80","4:35.88","4:26.18","4:23.18"],
            "800 NL": ["10:32.37","10:11.58","9:59.00","9:28.20","8:52.15","9:01.01"],
            "1500 NL": ["19:54.76","19:30.19","19:05.00","18:13.35","17:06.26","17:15.27"],
            "50 Dos": ["35.69","33.72","33.21","31.68","30.46","29.87"],
            "100 Dos": ["1:16.48","1:13.16","1:11.47","1:08.42","1:06.75","1:04.64"],
            "200 Dos": ["2:44.62","2:37.56","2:33.99","2:28.96","2:25.58","2:21.53"],
            "50 Bra": ["38.70","37.27","36.72","35.12","34.07","33.49"],
            "100 Bra": ["1:26.33","1:22.73","1:20.91","1:17.17","1:14.98","1:13.47"],
            "200 Bra": ["3:01.69","2:57.72","2:53.88","2:47.30","2:42.20","2:39.62"],
            "50 Pap": ["32.61","31.37","30.90","29.36","28.46","27.91"],
            "100 Pap": ["1:15.03","1:11.77","1:10.11","1:05.70","1:04.12","1:02.25"],
            "200 Pap": ["2:47.71","2:40.67","2:37.26","2:28.29","2:25.79","2:21.55"],
            "200 4 N": ["2:46.50","2:39.47","2:35.91","2:29.02","2:26.85","2:22.11"],
            "400 4 N": ["5:47.79","5:38.45","5:30.44","5:16.00","5:06.02","4:58.73"],
        },
        "U17": {
            "50 NL": ["30.73","29.87","29.42","28.28","27.18","26.45"],
            "100 NL": ["1:07.77","1:04.70","1:03.13","1:01.26","59.02","57.38"],
            "200 NL": ["2:27.63","2:21.16","2:17.83","2:13.10","2:07.96","2:04.87"],
            "400 NL": ["5:08.94","4:55.61","4:48.74","4:37.78","4:26.18","4:23.18"],
            "800 NL": ["10:36.71","10:15.77","9:59.00","9:29.18","9:09.82","9:01.01"],
            "1500 NL": ["20:02.95","19:38.21","19:05.00","18:20.28","17:27.45","17:15.27"],
            "50 Dos": ["36.01","34.03","33.51","32.18","30.46","29.87"],
            "100 Dos": ["1:17.10","1:13.77","1:12.05","1:09.28","1:07.09","1:04.64"],
            "200 Dos": ["2:45.90","2:38.92","2:35.31","2:30.73","2:25.58","2:21.53"],
            "50 Bra": ["39.01","37.58","37.01","35.53","34.20","33.49"],
            "100 Bra": ["1:27.19","1:23.57","1:21.70","1:18.70","1:15.81","1:13.47"],
            "200 Bra": ["3:03.18","2:59.21","2:55.29","2:49.39","2:42.62","2:39.62"],
            "50 Pap": ["32.88","31.64","31.16","29.79","28.81","27.91"],
            "100 Pap": ["1:15.73","1:12.45","1:10.76","1:06.85","1:04.87","1:02.25"],
            "200 Pap": ["2:48.86","2:41.81","2:38.17","2:29.24","2:26.36","2:21.55"],
            "200 4 N": ["2:48.17","2:41.11","2:37.47","2:32.09","2:26.85","2:22.11"],
            "400 4 N": ["5:50.50","5:41.17","5:33.01","5:19.52","5:07.49","4:58.73"],
        },
        "U16": {
            "50 NL": ["31.27","30.39","29.93","28.81","27.34","26.45"],
            "100 NL": ["1:08.91","1:05.79","1:04.19","1:02.30","59.45","57.38"],
            "200 NL": ["2:30.26","2:23.68","2:20.28","2:16.07","2:09.24","2:04.87"],
            "400 NL": ["5:14.40","5:00.84","4:53.85","4:43.52","4:30.58","4:23.18"],
            "800 NL": ["10:47.02","10:26.35","10:04.00","9:44.04","9:16.53","9:01.01"],
            "1500 NL": ["20:22.87","19:58.89","19:15.00","18:38.79","17:55.85","17:15.27"],
            "50 Dos": ["36.61","34.59","34.07","32.70","30.99","29.87"],
            "100 Dos": ["1:18.47","1:15.08","1:13.34","1:10.77","1:07.18","1:04.64"],
            "200 Dos": ["2:48.53","2:41.44","2:37.77","2:32.68","2:26.63","2:21.53"],
            "50 Bra": ["39.65","38.19","37.62","36.10","34.20","33.49"],
            "100 Bra": ["1:28.50","1:24.83","1:22.94","1:19.48","1:16.01","1:13.47"],
            "200 Bra": ["3:06.24","3:02.22","2:58.23","2:52.23","2:44.06","2:39.62"],
            "50 Pap": ["33.44","32.18","31.69","30.33","28.88","27.91"],
            "100 Pap": ["1:17.00","1:13.67","1:11.95","1:07.97","1:05.40","1:02.25"],
            "200 Pap": ["2:52.39","2:45.19","2:41.47","2:34.34","2:26.36","2:21.55"],
            "200 4 N": ["2:50.83","2:43.66","2:39.97","2:34.07","2:27.31","2:22.11"],
            "400 4 N": ["5:56.48","5:46.99","5:38.69","5:25.26","5:10.64","4:58.73"],
        },
        "U15": {
            "50 NL": ["31.32","30.42","29.98","29.27","27.51","26.45"],
            "100 NL": ["1:09.35","1:06.17","1:04.59","1:03.25","1:00.29","57.38"],
            "200 NL": ["2:31.11","2:24.42","2:21.08","2:17.79","2:09.55","2:04.87"],
            "400 NL": ["5:16.78","5:02.96","4:56.06","4:49.32","4:31.64","4:23.18"],
            "800 NL": ["10:49.03","10:28.30","10:10.00","9:51.04","9:18.13","9:01.01"],
            "1500 NL": ["20:26.82","20:01.59","19:30.00","18:56.48","18:03.25","17:15.27"],
            "50 Dos": ["36.89","34.85","34.33","33.41","31.12","29.87"],
            "100 Dos": ["1:19.11","1:15.66","1:13.93","1:12.35","1:07.84","1:04.64"],
            "200 Dos": ["2:49.81","2:42.58","2:38.96","2:35.79","2:27.44","2:21.53"],
            "50 Bra": ["39.99","38.50","37.93","36.94","34.47","33.49"],
            "100 Bra": ["1:29.01","1:25.28","1:23.41","1:20.54","1:16.26","1:13.47"],
            "200 Bra": ["3:07.24","3:03.11","2:59.20","2:54.23","2:46.15","2:39.62"],
            "50 Pap": ["33.69","32.40","31.92","30.91","29.14","27.91"],
            "100 Pap": ["1:17.61","1:14.21","1:12.52","1:09.53","1:05.70","1:02.25"],
            "200 Pap": ["2:53.80","2:46.46","2:42.80","2:37.96","2:28.52","2:21.55"],
            "200 4 N": ["2:52.25","2:44.93","2:41.29","2:37.68","2:29.14","2:22.11"],
            "400 4 N": ["5:58.44","5:48.72","5:40.54","5:29.19","5:11.92","4:58.73"],
        },
        "U14": {
            "50 NL": ["32.15","31.23","30.75","30.00","27.74","26.45"],
            "100 NL": ["1:11.00","1:07.75","1:06.11","1:05.44","1:00.94","57.38"],
            "200 NL": ["2:34.86","2:28.00","2:24.51","2:23.06","2:13.51","2:04.87"],
            "400 NL": ["5:24.29","5:10.15","5:02.94","4:59.08","4:37.30","4:23.18"],
            "800 NL": ["11:02.41","10:40.63","10:25.00","10:13.83","9:35.19","9:01.01"],
            "1500 NL": ["20:52.44","20:25.48","20:05.00","19:49.92","18:27.37","17:15.27"],
            "50 Dos": ["37.73","35.73","35.17","34.44","31.80","29.87"],
            "100 Dos": ["1:20.55","1:17.70","1:16.49","1:14.41","1:09.31","1:04.64"],
            "200 Dos": ["2:54.90","2:49.65","2:47.03","2:40.03","2:30.28","2:21.53"],
            "50 Bra": ["40.94","39.42","38.82","38.22","35.19","33.49"],
            "100 Bra": ["1:31.22","1:27.40","1:25.45","1:23.64","1:17.56","1:13.47"],
            "200 Bra": ["3:13.49","3:07.68","3:04.78","3:00.55","2:49.19","2:39.62"],
            "50 Pap": ["34.50","33.18","32.67","31.99","29.42","27.91"],
            "100 Pap": ["1:19.48","1:16.00","1:14.61","1:12.36","1:07.34","1:02.25"],
            "200 Pap": ["2:58.29","2:52.94","2:50.27","2:46.72","2:33.25","2:21.55"],
            "200 4 N": ["2:56.02","2:48.55","2:44.74","2:41.83","2:31.79","2:22.11"],
            "400 4 N": ["6:07.82","5:57.85","5:49.29","5:43.70","5:17.72","4:58.73"],
        },
    },
    "M": {
        "U18+": {
            "50 NL": ["26.01","25.64","24.77","24.44","23.09","23.09"],
            "100 NL": ["57.66","55.65","54.56","53.25","50.47","50.47"],
            "200 NL": ["2:10.49","2:04.44","2:00.47","1:57.39","1:51.41","1:51.41"],
            "400 NL": ["4:39.11","4:22.32","4:18.36","4:08.94","3:57.91","3:57.91"],
            "800 NL": ["9:34.50","9:02.49","8:55.00","8:37.19","8:10.51","8:10.51"],
            "1500 NL": ["18:10.09","17:50.82","17:35.00","16:32.77","15:46.17","15:46.17"],
            "50 Dos": ["30.64","30.14","29.17","27.96","26.44","26.44"],
            "100 Dos": ["1:07.99","1:04.91","1:02.86","1:00.34","57.43","57.43"],
            "200 Dos": ["2:29.27","2:20.75","2:18.42","2:12.77","2:06.92","2:06.92"],
            "50 Bra": ["33.43","32.92","31.57","30.69","29.05","29.05"],
            "100 Bra": ["1:14.60","1:12.72","1:11.26","1:07.56","1:04.29","1:04.29"],
            "200 Bra": ["2:46.82","2:41.17","2:35.07","2:29.28","2:20.99","2:20.99"],
            "50 Pap": ["28.10","27.95","26.58","25.96","24.52","24.52"],
            "100 Pap": ["1:04.60","1:02.71","59.66","57.75","54.80","54.80"],
            "200 Pap": ["2:29.17","2:23.14","2:18.34","2:11.88","2:04.15","2:04.15"],
            "200 4 N": ["2:28.57","2:21.05","2:17.69","2:13.15","2:06.46","2:06.46"],
            "400 4 N": ["5:16.29","5:00.46","4:53.68","4:44.33","4:30.41","4:30.41"],
        },
        "U18": {
            "50 NL": ["26.75","26.37","25.48","24.84","23.93","23.09"],
            "100 NL": ["59.31","57.25","56.12","54.42","52.42","50.47"],
            "200 NL": ["2:13.27","2:07.09","2:03.05","1:58.94","1:54.13","1:51.41"],
            "400 NL": ["4:44.44","4:27.33","4:23.30","4:09.85","4:02.14","3:57.91"],
            "800 NL": ["9:48.27","9:15.50","9:10.00","8:40.26","8:28.08","8:10.51"],
            "1500 NL": ["18:36.71","18:15.89","17:45.00","16:30.90","16:10.09","15:46.17"],
            "50 Dos": ["31.60","31.09","30.10","28.52","27.07","26.44"],
            "100 Dos": ["1:09.54","1:06.40","1:04.30","1:01.49","59.03","57.43"],
            "200 Dos": ["2:32.47","2:23.76","2:21.39","2:14.55","2:09.69","2:06.92"],
            "50 Bra": ["34.31","33.78","32.40","31.00","30.14","29.05"],
            "100 Bra": ["1:16.17","1:14.26","1:12.76","1:08.33","1:06.50","1:04.29"],
            "200 Bra": ["2:50.32","2:44.56","2:38.33","2:31.01","2:25.53","2:20.99"],
            "50 Pap": ["29.03","28.88","27.46","26.31","25.57","24.52"],
            "100 Pap": ["1:06.50","1:04.55","1:01.41","58.85","56.71","54.80"],
            "200 Pap": ["2:32.30","2:26.14","2:21.23","2:13.32","2:08.08","2:04.15"],
            "200 4 N": ["2:31.61","2:23.94","2:20.51","2:14.41","2:10.20","2:06.46"],
            "400 4 N": ["5:22.88","5:06.72","4:59.80","4:47.44","4:38.55","4:30.41"],
        },
        "U17": {
            "50 NL": ["27.21","26.83","25.91","25.48","24.12","23.09"],
            "100 NL": ["1:00.19","58.10","56.95","55.45","52.91","50.47"],
            "200 NL": ["2:15.29","2:09.02","2:04.91","2:01.26","1:56.12","1:51.41"],
            "400 NL": ["4:48.73","4:31.36","4:27.26","4:14.73","4:07.09","3:57.91"],
            "800 NL": ["9:56.56","9:23.32","9:15.00","8:48.92","8:32.76","8:10.51"],
            "1500 NL": ["18:51.56","18:31.55","17:55.00","16:47.06","16:17.19","15:46.17"],
            "50 Dos": ["32.07","31.55","30.55","29.06","27.53","26.44"],
            "100 Dos": ["1:10.63","1:07.43","1:05.30","1:02.82","59.67","57.43"],
            "200 Dos": ["2:34.53","2:25.70","2:23.29","2:16.29","2:09.80","2:06.92"],
            "50 Bra": ["34.89","34.36","32.96","31.86","30.42","29.05"],
            "100 Bra": ["1:17.30","1:15.36","1:13.85","1:09.62","1:07.48","1:04.29"],
            "200 Bra": ["2:52.50","2:46.66","2:40.35","2:32.48","2:27.27","2:20.99"],
            "50 Pap": ["29.50","29.35","27.91","26.96","25.60","24.52"],
            "100 Pap": ["1:07.56","1:05.58","1:02.39","1:00.22","57.38","54.80"],
            "200 Pap": ["2:34.68","2:28.42","2:23.44","2:16.24","2:10.51","2:04.15"],
            "200 4 N": ["2:33.96","2:26.17","2:22.68","2:17.25","2:11.14","2:06.46"],
            "400 4 N": ["5:27.62","5:11.22","5:04.20","4:52.58","4:39.01","4:30.41"],
        },
        "U16": {
            "50 NL": ["27.71","27.32","26.39","26.12","24.37","23.09"],
            "100 NL": ["1:01.34","59.20","58.03","56.93","53.84","50.47"],
            "200 NL": ["2:17.70","2:11.31","2:07.12","2:03.93","1:57.68","1:51.41"],
            "400 NL": ["4:54.61","4:36.89","4:32.71","4:23.22","4:10.14","3:57.91"],
            "800 NL": ["10:06.11","9:32.34","9:25.00","9:04.18","8:35.81","8:10.51"],
            "1500 NL": ["19:10.70","18:49.24","18:10.00","17:17.49","16:33.14","15:46.17"],
            "50 Dos": ["32.72","32.19","31.15","29.97","27.86","26.44"],
            "100 Dos": ["1:12.00","1:08.74","1:06.56","1:04.64","1:00.33","57.43"],
            "200 Dos": ["2:37.59","2:28.60","2:26.14","2:20.52","2:12.75","2:06.92"],
            "50 Bra": ["35.56","35.01","33.58","32.72","30.78","29.05"],
            "100 Bra": ["1:18.84","1:16.86","1:15.31","1:11.75","1:08.15","1:04.29"],
            "200 Bra": ["2:55.50","2:49.55","2:43.14","2:35.66","2:29.38","2:20.99"],
            "50 Pap": ["30.09","29.93","28.47","27.78","26.08","24.52"],
            "100 Pap": ["1:08.73","1:06.72","1:03.46","1:01.83","58.24","54.80"],
            "200 Pap": ["2:37.65","2:31.29","2:26.21","2:20.16","2:12.38","2:04.15"],
            "200 4 N": ["2:36.99","2:29.04","2:25.49","2:21.36","2:13.78","2:06.46"],
            "400 4 N": ["5:30.90","5:14.34","5:07.25","4:49.63","4:43.24","4:30.41"],
        },
        "U15": {
            "50 NL": ["28.53","28.13","27.17","27.00","25.11","23.09"],
            "100 NL": ["1:03.18","1:00.97","59.77","58.93","54.65","50.47"],
            "200 NL": ["2:21.99","2:15.41","2:11.09","2:08.86","2:00.55","1:51.41"],
            "400 NL": ["5:04.12","4:45.83","4:41.51","4:30.83","4:14.64","3:57.91"],
            "800 NL": ["10:23.70","9:48.40","9:38.00","9:20.25","8:53.15","8:10.51"],
            "1500 NL": ["19:43.43","19:21.36","18:25.00","17:53.12","16:55.13","15:46.17"],
            "50 Dos": ["33.71","33.17","32.10","31.08","28.72","26.44"],
            "100 Dos": ["1:14.10","1:10.74","1:08.50","1:06.67","1:02.27","57.43"],
            "200 Dos": ["2:42.29","2:33.03","2:30.50","2:25.31","2:16.50","2:06.92"],
            "50 Bra": ["36.64","36.07","34.60","33.90","31.75","29.05"],
            "100 Bra": ["1:21.41","1:19.36","1:17.76","1:15.06","1:10.29","1:04.29"],
            "200 Bra": ["3:01.41","2:55.26","2:48.63","2:43.48","2:33.24","2:20.99"],
            "50 Pap": ["31.01","30.85","29.34","28.81","26.75","24.52"],
            "100 Pap": ["1:11.03","1:08.94","1:05.59","1:04.45","59.77","54.80"],
            "200 Pap": ["2:42.15","2:35.60","2:30.37","2:24.15","2:17.10","2:04.15"],
            "200 4 N": ["2:41.58","2:33.40","2:29.74","2:25.89","2:17.14","2:06.46"],
            "400 4 N": ["5:43.71","5:26.51","5:19.15","5:10.49","4:51.96","4:30.41"],
        },
        "U14": {
            "50 NL": ["30.30","29.39","28.93","28.02","25.92","23.09"],
            "100 NL": ["1:06.62","1:04.62","1:03.62","1:01.26","56.63","50.47"],
            "200 NL": ["2:26.66","2:22.26","2:20.06","2:14.21","2:04.28","1:51.41"],
            "400 NL": ["5:10.79","5:01.46","4:56.81","4:44.19","4:24.60","3:57.91"],
            "800 NL": ["10:39.14","10:19.92","10:16.22","9:48.60","9:01.88","8:10.51"],
            "1500 NL": ["20:37.93","20:00.71","19:50.00","18:51.63","17:23.81","15:46.17"],
            "50 Dos": ["36.36","35.17","34.64","32.56","29.72","26.44"],
            "100 Dos": ["1:19.48","1:16.44","1:14.66","1:10.88","1:04.97","57.43"],
            "200 Dos": ["2:52.13","2:44.80","2:41.06","2:34.72","2:21.03","2:06.92"],
            "50 Bra": ["39.67","38.48","37.89","36.08","32.64","29.05"],
            "100 Bra": ["1:27.70","1:25.07","1:23.75","1:19.26","1:12.21","1:04.29"],
            "200 Bra": ["3:10.00","3:05.80","3:01.74","2:53.67","2:37.52","2:20.99"],
            "50 Pap": ["33.33","32.33","31.83","30.12","27.49","24.52"],
            "100 Pap": ["1:17.01","1:14.70","1:13.17","1:07.77","1:02.56","54.80"],
            "200 Pap": ["2:55.69","2:48.26","2:44.48","2:34.90","2:21.30","2:04.15"],
            "200 4 N": ["2:46.14","2:41.15","2:38.67","2:33.78","2:22.61","2:06.46"],
            "400 4 N": ["5:57.57","5:46.84","5:41.48","5:25.29","5:00.82","4:30.41"],
        },
    },
}

# Grilles "Web Confrontation" (Championnats de Ligue AuRA U12/U13, saison GRILLES_SAISON).
# Epreuve absente = pas de qualification (x dans le PDF).
GRILLE_WEBCONF = {
    "50m": {
        "F": {
            "U12": {
                "50 NL": "36.07", "100 NL": "1:21.05", "200 NL": "2:57.31", "400 NL": "6:04.76",
                "800 NL": "Voir règlement", "50 Dos": "43.89", "100 Dos": "1:32.19", "200 Dos": "3:24.68",
                "50 Bra": "47.55", "100 Bra": "1:44.21", "200 Bra": "3:38.40", "50 Pap": "41.74",
                "100 Pap": "1:38.88", "200 Pap": "3:37.05", "200 4 N": "3:22.95", "400 4 N": "Voir règlement",
            },
            "U13": {
                "50 NL": "33.16", "100 NL": "1:12.76", "200 NL": "2:39.80", "400 NL": "5:42.23",
                "800 NL": "Voir règlement", "50 Dos": "40.05", "100 Dos": "1:25.92", "200 Dos": "3:07.02",
                "50 Bra": "43.48", "100 Bra": "1:34.67", "200 Bra": "3:21.13", "50 Pap": "37.14",
                "100 Pap": "1:27.56", "200 Pap": "3:10.54", "200 4 N": "3:00.15", "400 4 N": "Voir règlement",
            },
        },
        "M": {
            "U12": {
                "50 NL": "34.72", "100 NL": "1:16.65", "200 NL": "2:46.62", "400 NL": "6:02.01",
                "50 Dos": "41.95", "100 Dos": "1:30.24", "200 Dos": "3:17.54", "50 Bra": "45.96",
                "100 Bra": "1:38.74", "200 Bra": "3:25.35", "50 Pap": "37.31", "100 Pap": "1:30.62",
                "200 4 N": "3:10.24",
            },
            "U13": {
                "50 NL": "32.66", "100 NL": "1:11.97", "200 NL": "2:37.38", "400 NL": "5:37.97",
                "800 NL": "Voir règlement", "50 Dos": "39.34", "100 Dos": "1:24.87", "200 Dos": "3:06.47",
                "50 Bra": "42.79", "100 Bra": "1:33.53", "200 Bra": "3:18.69", "50 Pap": "35.49",
                "100 Pap": "1:24.21", "200 Pap": "3:01.48", "200 4 N": "2:59.03", "400 4 N": "Voir règlement",
            },
        },
    },
    "25m": {
        "F": {
            "U12": {
                "50 NL": "35.37", "100 NL": "1:19.85", "200 NL": "2:54.41", "400 NL": "5:58.56",
                "800 NL": "Ranking", "50 Dos": "42.59", "100 Dos": "1:29.89", "200 Dos": "3:19.28",
                "50 Bra": "46.85", "100 Bra": "1:42.31", "200 Bra": "3:33.90", "50 Pap": "41.14",
                "100 Pap": "1:37.48", "200 Pap": "3:33.75", "200 4 N": "3:19.55", "400 4 N": "Ranking",
            },
            "U13": {
                "50 NL": "32.46", "100 NL": "1:11.56", "200 NL": "2:36.90", "400 NL": "5:36.03",
                "800 NL": "Ranking", "50 Dos": "38.75", "100 Dos": "1:23.62", "200 Dos": "3:01.62",
                "50 Bra": "42.78", "100 Bra": "1:32.77", "200 Bra": "3:16.63", "50 Pap": "36.54",
                "100 Pap": "1:26.16", "200 Pap": "3:07.24", "200 4 N": "2:56.75", "400 4 N": "Ranking",
            },
        },
        "M": {
            "U12": {
                "50 NL": "34.02", "100 NL": "1:15.15", "200 NL": "2:43.02", "400 NL": "5:54.31",
                "50 Dos": "40.45", "100 Dos": "1:27.24", "200 Dos": "3:10.64", "50 Bra": "44.86",
                "100 Bra": "1:36.24", "200 Bra": "3:19.45", "50 Pap": "36.61", "100 Pap": "1:29.22",
                "200 4 N": "3:06.14",
            },
            "U13": {
                "50 NL": "31.96", "100 NL": "1:10.47", "200 NL": "2:33.78", "400 NL": "5:30.27",
                "800 NL": "Ranking", "50 Dos": "37.84", "100 Dos": "1:21.87", "200 Dos": "2:59.57",
                "50 Bra": "41.69", "100 Bra": "1:31.03", "200 Bra": "3:12.79", "50 Pap": "34.79",
                "100 Pap": "1:22.81", "200 Pap": "2:58.18", "200 4 N": "2:54.93", "400 4 N": "Ranking",
            },
        },
    },
}

NIVEAUX_QUALIF = [
    ("jaune",      "🟡", 'Ligue "Jaune"'),
    ("vert",       "🟢", 'Ligue "Vert"'),
    ("ligue",      "🔵", 'Ligue "Bleu"'),
    ("challenge",  "🏆", "Challenge national"),
    ("france_u18", "🥇", "France U18"),
    ("elite",      "⭐", "Élite"),
]

NIVEAU_IDX = {"jaune": 0, "vert": 1, "ligue": 2, "challenge": 3, "france_u18": 4, "elite": 5}

SEP_CHAMP = "§"
SEP_SPLIT = ";"

EPREUVE_CODES = {
    "M": {
        "50 NL": 51, "100 NL": 52, "200 NL": 53, "400 NL": 54, "800 NL": 55, "1500 NL": 56,
        "50 Dos": 61, "100 Dos": 62, "200 Dos": 63,
        "50 Bra": 71, "100 Bra": 72, "200 Bra": 73,
        "50 Pap": 81, "100 Pap": 82, "200 Pap": 83,
        "100 4 N": 90, "200 4 N": 91, "400 4 N": 92,
    },
    "F": {
        "50 NL": 1, "100 NL": 2, "200 NL": 3, "400 NL": 4, "800 NL": 5, "1500 NL": 6,
        "50 Dos": 11, "100 Dos": 12, "200 Dos": 13,
        "50 Bra": 21, "100 Bra": 22, "200 Bra": 23,
        "50 Pap": 31, "100 Pap": 32, "200 Pap": 33,
        "100 4 N": 40, "200 4 N": 41, "400 4 N": 42,
    },
}

def current_season_year() -> int:
    return datetime.now().year

GRILLE_QUALIF_FULL = {
    gender: {
        cat: {epr: GRILLES[gender][cat][epr][4] for epr in GRILLES[gender][cat]}
        for cat in GRILLES[gender] if cat in ["U14","U15","U16","U17","U18"]
    }
    for gender in ["M", "F"]
}

def grille_qualif_full(gender: str) -> dict:
    return GRILLE_QUALIF_FULL.get(gender, {})

def parse_ranking_row(html_content: str, swimmer_id: str) -> dict:
    result = {"dept": "-", "region": "-", "national": "-",
              "dept_tc": "-", "region_tc": "-", "national_tc": "-",
              "_found": False}
    rows = find_all(r"<tr[^>]*>(.*?)</tr>", html_content)
    target_row = next((r for r in rows if swimmer_id in r), None)
    if not target_row:
        return result
    result["_found"] = True
    all_tippies = re.findall(r'data-tippy-content="((?:[^"\\]|\\.)*)"', target_row, re.DOTALL)
    if not all_tippies:
        all_tippies = re.findall(r"data-tippy-content='((?:[^'\\]|\\.)*)'", target_row, re.DOTALL)
    raw_tippy = next((t for t in all_tippies if "Rang" in html.unescape(t.replace("\\\\'", "'").replace("\\'", "'"))), None)
    if not raw_tippy:
        return result
    tippy = html.unescape(raw_tippy.replace("\\\\'", "'").replace("\\'", "'"))

    def extract_rank(pattern):
        m = re.search(pattern, tippy, re.DOTALL)
        if not m: return "-"
        clean = re.sub(r"<[^>]+>", "", m.group(1)).strip()
        return clean.split(" : ")[0].strip()

    result["national"]    = extract_rank(r"Rang national par cat[^→]*→\s*<b>(.*?)</b>")
    result["region"]      = extract_rank(r"Rang r[ée]gional[^→]*par cat[^→]*→\s*<b>(.*?)</b>")
    result["dept"]        = extract_rank(r"Rang d[ée]part[^→]*par cat[^→]*→\s*<b>(.*?)</b>")
    result["national_tc"] = extract_rank(r"Rang national toutes cat[^→]*→\s*<b>(.*?)</b>")
    result["region_tc"]   = extract_rank(r"Rang r[ée]gional[^→]*toutes cat[^→]*→\s*<b>(.*?)</b>")
    result["dept_tc"]     = extract_rank(r"Rang d[ée]part[^→]*toutes cat[^→]*→\s*<b>(.*?)</b>")
    return result

def parse_top10(html_content: str, swimmer_id: str) -> list:
    result = []
    rows = find_all(r"<tr[^>]*>(.*?)</tr>", html_content)
    count = 0
    for row in rows:
        tds = find_all(r"<td[^>]*>(.*?)</td>", row)
        ths = find_all(r"<th[^>]*>(.*?)</th>", row)
        if not tds or not ths: continue
        rang = strip_tags(tds[0]).rstrip(".")
        if not rang.isdigit(): continue
        nom = strip_tags(ths[0])
        try:
            nom = re.sub(r'\s*\(\d{4}\s*/\s*\d+\s*ans\)\s*[A-Z]{2,3}\s*$', '', nom)
            nom = re.sub(r'\s+', ' ', nom).strip()
        except:
            pass
        temps = strip_tags(tds[2]) if len(tds) > 2 else "-"
        is_me = swimmer_id in row
        result.append({"rang": rang, "nom": nom, "temps": temps, "moi": is_me})
        count += 1
        if count >= 10: break
    return result

def to_sec(t) -> float:
    try:
        t = str(t).replace(" ", "").strip()
        if ":" in t:
            m, s = t.split(":")
            return int(m) * 60 + float(s)
        return float(t)
    except:
        return 9999.0

def format_min_sec_short(s: float) -> str:
    m = int(s // 60); sec = int(s % 60)
    return f"{m}:{sec:02d}" if m > 0 else f"{sec}s"

def encode_splits(splits: list[Split]) -> str:
    return json.dumps([
        {"d": s.distance_m, "c": s.cumulative_time, "l": s.lap_time, "h": s.half_time or ""}
        for s in splits
    ])

def decode_splits(raw: str) -> list[SplitRow]:
    if not raw:
        return []
    try:
        items = json.loads(raw)
        return [SplitRow(dist=str(i["d"]) + "m", cumul=i["c"], partiel=i["l"], half=i["h"]) for i in items]
    except Exception:
        rows = []
        for seg in raw.split(SEP_SPLIT):
            parts = seg.split(SEP_CHAMP)
            if len(parts) == 4:
                rows.append(SplitRow(dist=parts[0] + "m", cumul=parts[1], partiel=parts[2], half=parts[3]))
        return rows

def _fetch_url(url: str, retries: int = 2) -> str:
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "fr-FR,fr;q=0.9",
        "Referer": "https://ffn.extranat.fr/webffn/nat_rankings.php",
        "Connection": "keep-alive",
    }
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    last_exc = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers)
            with opener.open(req, timeout=8) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except Exception as e:
            last_exc = e
            if attempt < retries:
                time.sleep(1)
    raise last_exc

def _fetch_perf(args: tuple) -> list:
    """Fetch des performances pour un bassin donné (fonction module-level pour ThreadPoolExecutor)."""
    bc, bl, ffn_id = args
    url = f"https://ffn.extranat.fr/webffn/nat_recherche.php?idact=nat&idrch_id={ffn_id}&idopt=prf&idbas={bc}"
    html_content = _fetch_url(url)
    perfs = []
    for row in find_all(r"<tr\b[^>]*class=[^>]*border-b[^>]*>(.*?)</tr>", html_content):
        perf = parse_row(row)
        if perf:
            perfs.append({
                "E": perf.epreuve, "T": perf.temps_final, "P": perf.points,
                "D": perf.date, "B": bl, "S": encode_splits(perf.splits),
                "N": perf.competition, "V": perf.type_compet,
            })
    return perfs

def _fetch_one(args: tuple) -> tuple:
    bc, bl, epr_name, idepr, sai, cat, scope, ffn_id = args
    if cat > 18:
        base = f"https://ffn.extranat.fr/webffn/nat_rankings.php?idact=nat&idopt=sai&go=epr&idbas={bc}&idepr={idepr}&idsai={sai}"
    else:
        base = f"https://ffn.extranat.fr/webffn/nat_rankings.php?idact=nat&idopt=sai&go=epr&idbas={bc}&idepr={idepr}&idsai={sai}&idcat={cat}"
    suffix = {"dept": "&iddep=1611", "region": "&idreg=3004", "national": ""}[scope]
    fallback_rank = {"dept": "-", "region": "-", "national": "-",
                      "dept_tc": "-", "region_tc": "-", "national_tc": "-"}
    try:
        h = _fetch_url(base + suffix)
        if scope == "dept":
            rank = parse_ranking_row(h, ffn_id)
            if not rank["_found"]:
                # Pas dans le classement Isere (nageur d'un autre departement) :
                # region/national viennent de la meme tooltip que le departement,
                # donc on retente via la region (AURA) pour au moins les recuperer,
                # departement reste "-" (on ne connait pas son vrai departement).
                h_region = _fetch_url(base + "&idreg=3004")
                rank_region = parse_ranking_row(h_region, ffn_id)
                rank = dict(fallback_rank)
                if rank_region["_found"]:
                    rank["region"] = rank_region["region"]
                    rank["region_tc"] = rank_region["region_tc"]
                    rank["national"] = rank_region["national"]
                    rank["national_tc"] = rank_region["national_tc"]
                else:
                    # Meme pas dans la region -> dernier repli, national seul (pas de filtre)
                    h_nat = _fetch_url(base)
                    rank_nat = parse_ranking_row(h_nat, ffn_id)
                    if rank_nat["_found"]:
                        rank["national"] = rank_nat["national"]
                        rank["national_tc"] = rank_nat["national_tc"]
            rank.pop("_found", None)
        else:
            rank = None
        top = parse_top10(h, ffn_id)
        return (bl, epr_name, scope, rank, top)
    except Exception:
        return (bl, epr_name, scope, fallback_rank if scope == "dept" else None, [])

# ── 5. STATE ──────────────────────────────────────────────────────────────────

# Les donnees mises en cache dans le navigateur (rx.LocalStorage) sont renvoyees au serveur a chaque
# evenement, et la connexion websocket est coupee au-dela de 1 Mo : 12 nageurs consultes depassaient
# la limite (ecran de chargement infini). On les compresse (zlib + base64, ~6x plus petit).
def _pack(obj) -> str:
    return "z:" + base64.urlsafe_b64encode(zlib.compress(json.dumps(obj, separators=(",", ":")).encode(), 9)).decode()

def _unpack(s: str):
    if not s or s == "{}":
        return {}
    try:
        if s.startswith("z:"):
            return json.loads(zlib.decompress(base64.urlsafe_b64decode(s[2:])))
        return json.loads(s)
    except Exception:
        return {}

class State(rx.State):
    # Navigation : "" = accueil, "tristan" = page nageur, "tristan|100 Bra" = page nage
    active_swimmer_key: str = ""
    loading_init: bool = True
    current_bassin: str = "50m"
    selected_nage_state: str = ""
    # Données par nageur — clé = swimmer_key
    all_results_json:   str = rx.LocalStorage("{}", name="multi_results_v2")
    all_rankings_json:  str = rx.LocalStorage("{}", name="multi_ranks_v2")
    all_top10_json:     str = rx.LocalStorage("{}", name="multi_top10_v2")
    all_last_update:    str = rx.LocalStorage("{}", name="multi_upd_v2")
    loading: bool = False
    # Dialogs
    top10_dialog_open:  bool = False
    top10_dialog_title: str = ""
    top10_dialog_key:   str = ""
    top10_loading:      bool = False
    nage_ranking_loading: bool = False
    dialog_open:        bool = False
    dialog_lieu:        str = ""
    dialog_type:        str = ""
    dialog_date:        str = ""
    dialog_epreuve:     str = ""
    dialog_bassin:      str = ""
    dialog_temps:       str = ""
    dialog_splits_data: list[SplitRow] = []
    dialog_stroke_counts: list[str] = []
    dialog_comment: str = ""
    # Courses ayant des infos entraineur, cles "swimmer|date|epreuve|bassin|temps" (marqueur de l'historique)
    annotated_keys: list[str] = []

    @rx.var(cache=True)
    def dialog_swim_index(self) -> list[str]:
        """Indice de nage : vitesse * distance par coup = longueur^2 / (temps intermediaire * nb de mouvements)."""
        try:
            length_m = float(self.dialog_bassin.replace("m", "").strip())
        except ValueError:
            length_m = 0.0
        result = []
        for i, val in enumerate(self.dialog_stroke_counts):
            partiel_sec = to_sec(self.dialog_splits_data[i].partiel) if i < len(self.dialog_splits_data) else 9999.0
            if not val.isdigit() or int(val) <= 0 or length_m <= 0 or partiel_sec >= 9999.0 or partiel_sec <= 0:
                result.append("")
                continue
            result.append(f"{(length_m ** 2) / (partiel_sec * int(val)):.2f}")
        return result

    @rx.var(cache=True)
    def dialog_has_movements(self) -> bool:
        return any(v != "" for v in self.dialog_stroke_counts)

    @rx.var(cache=True)
    def dialog_has_comment(self) -> bool:
        return self.dialog_comment != ""

    @rx.var(cache=True)
    def dialog_tab_height(self) -> str:
        """Hauteur commune aux 3 onglets : celle du contenu, entre un minimum
        (DIALOG_MIN_VISIBLE_ROWS, pour les courses courtes) et un plafond
        (DIALOG_MAX_VISIBLE_ROWS, pour les tres longues)."""
        n = max(len(self.dialog_splits_data), 1)
        rows = max(min(n, DIALOG_MAX_VISIBLE_ROWS), DIALOG_MIN_VISIBLE_ROWS)
        return f"{rows * DIALOG_ROW_HEIGHT_PX}px"

    @rx.var(cache=True)
    def dialog_movements_tab_disabled(self) -> bool:
        return (not self.is_coach) and not self.dialog_has_movements

    @rx.var(cache=True)
    def dialog_comment_tab_disabled(self) -> bool:
        return (not self.is_coach) and not self.dialog_has_comment

    # Auth entraineur/admin
    session_token: str = rx.Cookie("", name="pdc_session", max_age=60 * 60 * 24 * 180, same_site="lax", secure=True)
    login_username: str = ""
    login_password: str = ""
    login_error:    str = ""
    # Pop-up settings (changement de mot de passe)
    settings_dialog_open: bool = False
    settings_current_password: str = ""
    settings_new_password:     str = ""
    settings_new_password2:    str = ""
    settings_error:   str = ""
    settings_message: str = ""
    # Mot de passe oublie
    forgot_email:   str = ""
    forgot_message: str = ""
    reset_token:         str = ""
    reset_username:      str = ""
    reset_new_password:  str = ""
    reset_new_password2: str = ""
    reset_error:   str = ""
    reset_message: str = ""

    # Setters explicites (remplacent les setters auto-generes, depreciees depuis Reflex 0.8.9)
    def set_dialog_comment(self, value: str):
        self.dialog_comment = value

    def set_login_username(self, value: str):
        self.login_username = value

    def set_login_password(self, value: str):
        self.login_password = value

    def set_settings_current_password(self, value: str):
        self.settings_current_password = value

    def set_settings_new_password(self, value: str):
        self.settings_new_password = value

    def set_settings_new_password2(self, value: str):
        self.settings_new_password2 = value

    def set_forgot_email(self, value: str):
        self.forgot_email = value

    def set_reset_new_password(self, value: str):
        self.reset_new_password = value

    def set_reset_new_password2(self, value: str):
        self.reset_new_password2 = value

    @rx.var(cache=True)
    def auth_payload(self) -> dict:
        return verify_token(self.session_token) or {}

    @rx.var(cache=True)
    def is_authenticated(self) -> bool:
        return bool(self.auth_payload)

    @rx.var(cache=True)
    def is_admin(self) -> bool:
        return self.auth_payload.get("role") == "admin"

    @rx.var(cache=True)
    def is_coach(self) -> bool:
        return self.auth_payload.get("role") in ("coach", "admin")

    def login(self):
        user = get_user_by_username(self.login_username)
        if user is None or not check_password(self.login_password, user.password_hash):
            self.login_error = "Identifiants incorrects"
            return
        self.session_token = make_token(user.username, user.role)
        self.login_username = ""
        self.login_password = ""
        self.login_error = ""
        return rx.redirect("/")

    def logout(self):
        self.session_token = ""
        # rx.redirect fait une navigation cote client (pas de rechargement complet),
        # donc l'etat (dont settings_dialog_open) survit sinon a la deconnexion.
        self.settings_dialog_open = False
        return rx.redirect("/")

    def open_settings(self):
        if not self.is_authenticated:
            return
        self.settings_current_password = ""
        self.settings_new_password = ""
        self.settings_new_password2 = ""
        self.settings_error = ""
        self.settings_message = ""
        self.settings_dialog_open = True

    def close_settings(self):
        self.settings_dialog_open = False

    def trigger_backup_now(self):
        if not self.is_admin:  # re-verification serveur - le rx.cond dans l'UI n'est qu'un filtre d'affichage
            return
        try:
            result = run_backup()
            yield rx.toast.success(f"Sauvegarde envoyée ({result['rows']} entrées)")
        except Exception as e:
            yield rx.toast.error(f"Échec de la sauvegarde : {e}")

    def change_password(self):
        if not self.is_authenticated:
            return
        username = self.auth_payload.get("username", "")
        user = get_user_by_username(username)
        self.settings_message = ""
        if user is None or not check_password(self.settings_current_password, user.password_hash):
            self.settings_error = "Mot de passe actuel incorrect"
            return
        if len(self.settings_new_password) < 8:
            self.settings_error = "Le nouveau mot de passe doit faire au moins 8 caractères"
            return
        if self.settings_new_password != self.settings_new_password2:
            self.settings_error = "Les deux mots de passe ne correspondent pas"
            return
        update_password_hash(username, hash_password(self.settings_new_password))
        self.settings_current_password = ""
        self.settings_new_password = ""
        self.settings_new_password2 = ""
        self.settings_error = ""
        self.settings_message = "Mot de passe mis à jour."

    def _current_origin(self) -> str:
        """Reconstruit scheme://host a partir de l'URL courante (pas de path/query)."""
        url = self.router.url
        scheme_rest = url.split("//", 1)
        scheme = scheme_rest[0] + "//" if len(scheme_rest) > 1 else "https://"
        rest = scheme_rest[1] if len(scheme_rest) > 1 else scheme_rest[0]
        host = rest.split("/", 1)[0]
        return scheme + host

    @rx.event(background=True)
    async def request_password_reset(self):
        # background=True : send_email() est un appel reseau synchrone vers l'API
        # Resend, qui bloquait sinon le lock d'etat de toute la session le temps de
        # l'envoi (meme anti-patron que nav_to_nage/open_top10).
        async with self:
            email = self.forgot_email.strip()
            origin = self._current_origin()
        user = get_user_by_email(email) if email else None
        if user is not None:
            token = make_reset_token(user.username)
            reset_url = f"{origin}/reset-password?token={token}"
            try:
                send_email(
                    user.email,
                    "Réinitialisation de votre mot de passe PdC Swim",
                    f"Bonjour {user.username},\n\n"
                    f"Cliquez sur ce lien pour choisir un nouveau mot de passe (valable 1h) :\n{reset_url}\n\n"
                    "Si vous n'êtes pas à l'origine de cette demande, ignorez cet email.",
                )
            except Exception as e:
                print(f"[request_password_reset] envoi email echoue: {e}")
        # message generique, ne revele jamais si l'email existe ou non
        async with self:
            self.forgot_email = ""
            self.forgot_message = "Si cette adresse est associée à un compte, un email vient d'être envoyé."

    def on_load_reset_password(self):
        url = self.router.url
        token = ""
        if "token=" in url:
            try:
                token = url.split("token=")[1].split("&")[0].strip()
            except Exception:
                token = ""
        self.reset_token = token
        self.reset_username = verify_reset_token(token) or ""

    def do_reset_password(self):
        self.reset_message = ""
        if not self.reset_username:
            self.reset_error = "Lien invalide ou expiré, refaites une demande."
            return
        if len(self.reset_new_password) < 8:
            self.reset_error = "Le mot de passe doit faire au moins 8 caractères"
            return
        if self.reset_new_password != self.reset_new_password2:
            self.reset_error = "Les deux mots de passe ne correspondent pas"
            return
        update_password_hash(self.reset_username, hash_password(self.reset_new_password))
        self.reset_new_password = ""
        self.reset_new_password2 = ""
        self.reset_error = ""
        self.reset_message = "Mot de passe mis à jour, vous pouvez vous connecter."

    def on_load(self):
        """Lit les paramètres ?nageur= et &nage= dans l'URL au chargement."""
        url = self.router.url
        key = ""
        nage = ""
        if "nageur=" in url:
            try:
                key = url.split("nageur=")[1].split("&")[0].strip()
            except:
                key = ""
        if "nage=" in url:
            try:
                nage = url.split("nage=")[1].split("&")[0].replace("+", " ").strip()
            except:
                nage = ""
        if key and key in SWIMMERS:
            self.active_swimmer_key = key
            self.selected_nage_state = nage if nage else ""
            self.loading_init = False
            if nage:
                return [rx.call_script("document.title = 'PdC Swim'"), State.load_annotations]
            return rx.call_script("document.title = 'PdC Swim'")
        self.active_swimmer_key = ""
        self.selected_nage_state = ""
        self.loading_init = False
        if not self.is_authenticated:
            return rx.redirect("/login")
        return rx.call_script("document.title = 'PdC Swim'")

    def on_load_route(self):
        """Lit la clé nageur depuis le path /nageur/[key]."""
        url = self.router.url
        parts = [p for p in url.split("?")[0].split("/") if p]
        key = parts[-1] if parts else ""
        if key and key in SWIMMERS:
            self.active_swimmer_key = key
            self.selected_nage_state = ""
        else:
            self.active_swimmer_key = ""
            self.selected_nage_state = ""
        self.loading_init = False
        # Injecter le manifest spécifique au nageur + titre
        name = SWIMMERS.get(key, {}).get("name", "")
        return rx.call_script(
            f"document.title = '{name} Swim';"
            f"var l=document.querySelector('link[rel=manifest]');"
            f"if(l){{l.href='/{key}-manifest.json';}}"
            f"else{{var n=document.createElement('link');n.rel='manifest';n.href='/{key}-manifest.json';document.head.appendChild(n);}}"
        )

    # ── Propriétés du nageur actif ────────────────────────────────────────────

    @rx.var(cache=True)
    def swimmer(self) -> dict:
        if self.active_swimmer_key not in SWIMMERS:
            return {"name": "", "ffn_id": "", "gender": "M", "birth_year": 2000, "photo": ""}
        return SWIMMERS[self.active_swimmer_key]

    @rx.var(cache=True)
    def swimmer_name(self) -> str:
        return self.swimmer.get("name", "")

    @rx.var(cache=True)
    def swimmer_ffn_id(self) -> str:
        return self.swimmer.get("ffn_id", "")

    @rx.var(cache=True)
    def swimmer_gender(self) -> str:
        return self.swimmer.get("gender", "M")

    @rx.var(cache=True)
    def swimmer_birth_year(self) -> int:
        return self.swimmer.get("birth_year", 2000)

    @rx.var(cache=True)
    def swimmer_photo(self) -> str:
        return self.swimmer.get("photo", "")

    # ── Données actives ───────────────────────────────────────────────────────

    @rx.var(cache=True)
    def active_results(self) -> list:
        try:
            return _unpack(self.all_results_json).get(self.active_swimmer_key, [])
        except:
            return []

    @rx.var(cache=True)
    def active_rankings(self) -> dict:
        try:
            return _unpack(self.all_rankings_json).get(self.active_swimmer_key, {})
        except:
            return {}

    @rx.var(cache=True)
    def active_top10(self) -> dict:
        try:
            return _unpack(self.all_top10_json).get(self.active_swimmer_key, {})
        except:
            return {}

    # ── Navigation ────────────────────────────────────────────────────────────

    def select_swimmer(self, key: str):
        self.active_swimmer_key = key
        self.selected_nage_state = ""
        self.current_bassin = "50m"
        # Pas d'appel manuel a umami.track() : son script detecte deja
        # automatiquement les changements via history.replaceState.
        return rx.call_script(f"window.history.replaceState(null, '', '?nageur={key}')")

    def nav_to_accueil(self):
        self.active_swimmer_key = ""
        self.selected_nage_state = ""
        return rx.call_script("window.history.replaceState(null, '', '/')")

    def change_bassin(self, v: Union[str, list[str]]):
        self.current_bassin = v[0] if isinstance(v, list) else v
        yield rx.call_script("window.scrollTo({top: 0, behavior: 'instant'})")
        if self.selected_nage:
            yield State.render_chart

    @rx.event(background=True)
    async def nav_to_nage(self, n: str):
        # background=True : les classements sont recuperes via des requetes reseau
        # synchrones vers le site FFN (_fetch_one), qui peuvent prendre 1-3s. Sans ca,
        # ce handler bloquait le lock d'etat de toute la session pendant ce temps
        # (vu dans les logs Reflex : "state was held too longtime_taken=...").
        async with self:
            self.selected_nage_state = n
        yield State.load_annotations
        yield rx.call_script(
            "(function(){"
            "var u=new URL(window.location.href);"
            f"u.searchParams.set('nage', {json.dumps(n)});"
            "window.history.replaceState(null, '', u.pathname + u.search);"
            "})();"
        )
        # Charger les classements si pas en cache
        nage = n.rstrip(".")
        async with self:
            swimmer_key = self.active_swimmer_key
            bl = self.current_bassin
            deja_en_cache = bool(self.active_rankings.get(f"{nage}|{bl}"))
            ffn_id     = self.swimmer_ffn_id
            birth_year = self.swimmer_birth_year
            gender     = self.swimmer_gender
        if deja_en_cache:
            return  # déjà en cache
        sai        = current_season_year()
        cat        = sai - birth_year
        idepr = EPREUVE_CODES.get(gender, EPREUVE_CODES["M"]).get(nage)
        if not idepr: return
        async with self:
            self.nage_ranking_loading = True
        yield
        try:
            for bc, bll in [("25", "25m"), ("50", "50m")]:
                try:
                    _, epr_name, _, rank, top = _fetch_one((bc, bll, nage, idepr, sai, cat, "dept", ffn_id))
                    async with self:
                        all_rankings = _unpack(self.all_rankings_json)
                        nr = all_rankings.get(swimmer_key, {})
                        nr[f"{epr_name}|{bll}"] = rank
                        all_rankings[swimmer_key] = nr
                        self.all_rankings_json = _pack(all_rankings)
                        all_top10 = _unpack(self.all_top10_json)
                        nt = all_top10.get(swimmer_key, {})
                        nt[f"{epr_name}|{bll}|dept"] = top
                        all_top10[swimmer_key] = nt
                        self.all_top10_json = _pack(all_top10)
                    yield
                except Exception as e:
                    print(f"[nav_to_nage] ERREUR {nage}|{bll}: {e}")
        finally:
            async with self:
                self.nage_ranking_loading = False

    def load_annotations(self):
        """Releve les courses du nageur actif ayant des infos entraineur (pour l'etoile de l'historique)."""
        if self.active_swimmer_key:
            self.annotated_keys = list_annotated_races(self.active_swimmer_key)

    def nav_back_to_nageur(self):
        self.selected_nage_state = ""
        return rx.call_script(
            "(function(){"
            "var u=new URL(window.location.href);"
            "u.searchParams.delete('nage');"
            "window.history.replaceState(null, '', u.pathname + u.search);"
            "})();"
        )

    # ── Catégorie ─────────────────────────────────────────────────────────────

    @rx.var(cache=True)
    def current_category(self) -> str:
        return f"U{current_season_year() - self.swimmer_birth_year}"

    @rx.var(cache=True)
    def is_senior(self) -> bool:
        return (current_season_year() - self.swimmer_birth_year) > 18

    @rx.var(cache=True)
    def grille_age(self) -> int:
        """Age pris en compte par les grilles de qualification (saison GRILLES_SAISON)."""
        return GRILLES_SAISON - self.swimmer_birth_year

    @rx.var(cache=True)
    def grille_category(self) -> str:
        """Categorie de la grille : U14..U18, ou U18+ (19 ans et +)."""
        cat = f"U{self.grille_age}"
        return cat if cat in ["U14", "U15", "U16", "U17", "U18"] else "U18+"


    # ── Qualifications ────────────────────────────────────────────────────────

    _QUALIF_KEY_MAP = {
        "NL": "NL", "LIBRE": "NL",
        "BRA": "Bra", "DOS": "Dos", "PAP": "Pap", "4 N": "4 N",
    }

    def get_qualif_key(self, nage_full: str) -> str:
        n = nage_full.upper()
        dist = re.search(r'\d+', n)
        dist_str = dist.group() if dist else ""
        type_n = next((v for k, v in self._QUALIF_KEY_MAP.items() if k in n), "")
        return f"{dist_str} {type_n}".strip()

    @rx.var(cache=True)
    def qualif_time_val(self) -> str:
        if self.current_bassin != "50m": return ""
        gqf = grille_qualif_full(self.swimmer_gender)
        return gqf.get(self.grille_category, {}).get(self.get_qualif_key(self.selected_nage), "")

    @rx.var(cache=True)
    def qualif_rows(self) -> list[QualifRow]:
        if not self.selected_nage: return []
        age = self.grille_age
        if age in (12, 13):
            # U12/U13 : uniquement la Web Confrontation, en 50m comme en 25m
            return self._webconf_rows(f"U{age}")
        if age < 14 or self.current_bassin != "50m": return []
        cat_key = self.grille_category
        key = self.get_qualif_key(self.selected_nage)
        best = self.best_time_val
        rows = []
        for niveau, picto, label in NIVEAUX_QUALIF:
            if niveau == "france_u18" and age > 18:
                continue
            idx = NIVEAU_IDX[niveau]
            vals = GRILLES.get(self.swimmer_gender, {}).get(cat_key, {}).get(key, [])
            t_str = vals[idx] if len(vals) > idx else ""
            if not t_str:
                rows.append(QualifRow(picto=picto, label=label, temps="-", ecart="-", qualif=False))
                continue
            try:
                secs = to_sec(t_str)
                m = int(secs // 60); s = secs - m * 60
                temps_fmt = f"{m:02d}:{s:05.2f}"
            except:
                temps_fmt = t_str
            if best:
                try:
                    diff = to_sec(best) - secs
                    qualif = diff <= 0
                    ecart = f"-{abs(diff):.2f}s" if qualif else f"+{diff:.2f}s"
                except:
                    qualif, ecart = False, "-"
            else:
                qualif, ecart = False, "-"
            rows.append(QualifRow(picto=picto, label=label, temps=temps_fmt, ecart=ecart, qualif=qualif))
        return rows

    def _webconf_rows(self, cat: str) -> list[QualifRow]:
        temps = GRILLE_WEBCONF.get(self.current_bassin, {}).get(self.swimmer_gender, {}).get(cat, {}).get(
            self.get_qualif_key(self.selected_nage))
        if not temps: return []
        ecart, qualif = "-", False
        try:
            secs = to_sec(temps) if temps[0].isdigit() else None
        except ValueError:
            secs = None
        if secs is None:
            ecart = ""   # "Voir reglement" / "Ranking" : pas de temps a comparer
        else:
            m = int(secs // 60)
            temps = f"{m:02d}:{secs - m * 60:05.2f}"
            if self.best_time_val:
                diff = to_sec(self.best_time_val) - secs
                qualif = diff <= 0
                ecart = f"-{abs(diff):.2f}s" if qualif else f"+{diff:.2f}s"
        return [QualifRow(picto="🌐", label="Web Confrontation", temps=temps, ecart=ecart, qualif=qualif)]

    # ── Résultats ─────────────────────────────────────────────────────────────

    @rx.var(cache=True)
    def current_results_list(self) -> list[Result]:
        try: return [Result(**r) for r in self.active_results]
        except: return []

    @rx.var(cache=True)
    def available_nages(self) -> list[str]:
        return sorted(
            list({r.E for r in self.current_results_list if r.B == self.current_bassin}),
            key=lambda x: int(re.search(r'\d+', x).group()) if re.search(r'\d+', x) else 0,
        )

    @rx.var(cache=True)
    def nages_nl(self) -> list[str]:
        return [n for n in self.available_nages if "NL" in n.upper() or "LIBRE" in n.upper()]

    @rx.var(cache=True)
    def nages_bra(self) -> list[str]:
        return [n for n in self.available_nages if "BRA" in n.upper()]

    @rx.var(cache=True)
    def nages_pap(self) -> list[str]:
        return [n for n in self.available_nages if "PAP" in n.upper()]

    @rx.var(cache=True)
    def nages_dos(self) -> list[str]:
        return [n for n in self.available_nages if "DOS" in n.upper()]

    @rx.var(cache=True)
    def nages_4n(self) -> list[str]:
        return [n for n in self.available_nages if "4 N" in n.upper()]

    @rx.var(cache=True)
    def nage_best_points(self) -> dict[str, int]:
        """Meilleurs points FFN par epreuve dans le bassin courant."""
        best: dict[str, int] = {}
        for r in self.current_results_list:
            if r.B != self.current_bassin:
                continue
            m = re.search(r"\d+", r.P)
            if m:
                best[r.E] = max(best.get(r.E, 0), int(m.group()))
        return best

    @rx.var(cache=True)
    def nage_levels(self) -> dict[str, int]:
        """Intensite (%) du bleu de chaque bouton de nage : plus fonce = meilleurs points, sur l'echelle propre au nageur."""
        pts = self.nage_best_points
        if not pts:
            return {}
        lo, hi = min(pts.values()), max(pts.values())
        out = {}
        for nage, p in pts.items():
            t = ((p - lo) / (hi - lo)) ** NAGE_COLOR_GAMMA if hi > lo else 1.0
            out[nage] = round(NAGE_COLOR_MIN_PCT + (NAGE_COLOR_MAX_PCT - NAGE_COLOR_MIN_PCT) * t)
        return out

    @rx.var(cache=True)
    def nage_colors(self) -> dict[str, str]:
        return {n: f"color-mix(in srgb, var(--blue-9) {lv}%, transparent)" for n, lv in self.nage_levels.items()}

    @rx.var(cache=True)
    def nage_text_colors(self) -> dict[str, str]:
        return {n: ("white" if lv >= NAGE_COLOR_WHITE_TEXT_PCT else "var(--gray-12)") for n, lv in self.nage_levels.items()}

    @rx.var(cache=True)
    def nage_legend(self) -> list[int]:
        """[min, max] des meilleurs points affiches ; vide s'il n'y a pas d'ecart a representer."""
        pts = self.nage_best_points
        if len(pts) < 2 or min(pts.values()) == max(pts.values()):
            return []
        return [min(pts.values()), max(pts.values())]

    @rx.var(cache=True)
    def selected_nage(self) -> str:
        return self.selected_nage_state

    @rx.var(cache=True)
    def filtered_data(self) -> list[Result]:
        if not self.selected_nage: return []
        d = [r for r in self.current_results_list if r.E == self.selected_nage and r.B == self.current_bassin]
        return sorted(d, key=lambda x: datetime.strptime(x.D, "%d/%m/%Y"), reverse=True)

    @rx.var(cache=True)
    def best_time_val(self) -> str:
        if not self.filtered_data: return ""
        try: return min(self.filtered_data, key=lambda x: to_sec(x.T)).T
        except: return ""

    @rx.var(cache=True)
    def chart_data(self) -> list[dict]:
        """Données pour Recharts : liste de {date, secs, label, qualif}."""
        d = sorted(self.filtered_data, key=lambda x: datetime.strptime(x.D, "%d/%m/%Y"))
        if not d: return []
        q_val = self.qualif_time_val
        q_secs = to_sec(q_val) if q_val else None
        result = []
        for x in d:
            s = to_sec(x.T)
            d_iso = datetime.strptime(x.D, "%d/%m/%Y").strftime("%Y-%m-%d")
            result.append({
                "date": x.D,
                "month": x.D[3:],
                "iso": d_iso,
                "secs": round(s, 2),
                "label": x.T,
                "lieu": x.N,
                "type": x.V,
            })
        return result

    @rx.var(cache=True)
    def chart_config(self) -> dict:
        """Calcul atomique de step/min/max/ticks pour le graphe."""
        d = self.chart_data
        if not d: return {"step": 2, "min": 0, "max": 10, "ticks": []}
        mn_raw = min(r["secs"] for r in d)
        mx_raw = max(r["secs"] for r in d)
        amp = mx_raw - mn_raw if mx_raw > mn_raw else 1
        step = 1
        for s in [1, 2, 5, 10, 15, 20, 30, 60]:
            if amp / s <= 7:
                step = s
                break
        y_min = max(0, (int(mn_raw) // step) * step)
        y_max = (int(mx_raw) // step + 1) * step
        ticks = list(range(y_min, y_max + step, step))
        return {"step": step, "min": y_min, "max": y_max, "ticks": ticks}

    @rx.var(cache=True)
    def chart_step(self) -> int:
        return self.chart_config.get("step", 2)

    @rx.var(cache=True)
    def chart_y_min(self) -> int:
        return self.chart_config.get("min", 0)

    @rx.var(cache=True)
    def chart_y_max(self) -> int:
        return self.chart_config.get("max", 100)

    @rx.var(cache=True)
    def chart_ticks(self) -> list[dict]:
        ticks = self.chart_config.get("ticks", [])
        result = []
        for v in ticks:
            m = int(v // 60); s = v % 60
            label = f"{m:02d}:{s:02d}"
            result.append({"value": v, "label": label})
        return result

    @rx.var(cache=True)
    def chart_tick_values(self) -> list[int]:
        return [int(t["value"]) for t in self.chart_ticks]

    @rx.var(cache=True)
    def chart_tick_labels(self) -> list[str]:
        return [t["label"] for t in self.chart_ticks]

    @rx.var(cache=True)
    def chart_json(self) -> str:
        cfg = self.chart_config
        return json.dumps({
            "data": self.chart_data,
            "min": cfg.get("min", 0),
            "max": cfg.get("max", 100),
            "ticks": cfg.get("ticks", []),
        })

    def render_chart(self):
        payload = self.chart_json
        return rx.call_script(
            f"""(function(){{
  function draw(){{
  var el=document.getElementById('swc');
  if(!el||!window.Chart){{setTimeout(draw,100);return;}}
  if(el._ch){{el._ch.destroy();}}
  var p={payload};
  var d=p.data; var mn=p.min; var mx=p.max; var tk=p.ticks;
  var fmt=function(v){{
    var m=String(Math.floor(v/60)).padStart(2,'0');
    var s=String(Math.round(v%60)).padStart(2,'0');
    return m+':'+s;
  }};
  el._ch=new Chart(el,{{type:'line',
    data:{{datasets:[{{data:d.map(function(x){{return{{x:x.iso,y:x.secs,label:x.label,lieu:x.lieu,date:x.date,type:x.type}};}})
    ,borderColor:'#3b82f6',borderWidth:2,pointBackgroundColor:'#3b82f6',pointRadius:3,tension:0,pointHoverRadius:5}}]}},
    options:{{animation:false,plugins:{{legend:{{display:false}},tooltip:{{
      callbacks:{{
        title:function(items){{var r=items[0].raw;return r.lieu+' ('+r.date+')';}},
        afterTitle:function(items){{return items[0].raw.type;}},
        label:function(c){{return 'Temps : '+c.raw.label;}}
      }},
      displayColors:false,
      titleFont:{{size:11}},
      bodyFont:{{size:11}}
    }}}},
    scales:{{y:{{min:mn,max:mx,
      ticks:{{values:tk,callback:fmt,font:{{size:9}},autoSkip:false,maxTicksLimit:20}},
      afterBuildTicks:function(axis){{axis.ticks=tk.map(function(v){{return{{value:v}};}});}},
      grid:{{color:'#e5e7eb'}}}},
    x:{{type:'time',time:{{unit:'month',displayFormats:{{month:'MM/yyyy'}}}},ticks:{{font:{{size:9}}}},grid:{{display:false}}}}}}}}
  }});
  }} draw();
}})();"""
        )

    # ── Classements ───────────────────────────────────────────────────────────

    @rx.var(cache=True)
    def current_rankings(self) -> dict:
        return self.active_rankings

    @rx.var(cache=True)
    def selected_nage_rankings(self) -> dict:
        nage = self.selected_nage.rstrip(".")
        key = f"{nage}|{self.current_bassin}"
        return self.current_rankings.get(key, {"dept": "—", "region": "—", "national": "—"})

    @rx.var(cache=True)
    def ranking_national_txt(self) -> str:
        return self.selected_nage_rankings.get("national", "-")

    @rx.var(cache=True)
    def ranking_region_txt(self) -> str:
        return self.selected_nage_rankings.get("region", "-")

    @rx.var(cache=True)
    def ranking_dept_txt(self) -> str:
        return self.selected_nage_rankings.get("dept", "-")

    @rx.var(cache=True)
    def ranking_national_tc_txt(self) -> str:
        return self.selected_nage_rankings.get("national_tc", "-")

    @rx.var(cache=True)
    def ranking_region_tc_txt(self) -> str:
        return self.selected_nage_rankings.get("region_tc", "-")

    @rx.var(cache=True)
    def ranking_dept_tc_txt(self) -> str:
        return self.selected_nage_rankings.get("dept_tc", "-")

    @rx.var(cache=True)
    def ranking_title(self) -> str:
        return f"Classement {current_season_year()}"

    # ── Refresh ───────────────────────────────────────────────────────────────

    @rx.event(background=True)
    async def force_refresh(self):
        # background=True : les 2 requetes FFN (25m/50m, deja parallelisees en interne
        # via ThreadPoolExecutor) peuvent prendre jusqu'a 20s chacune. Sans ca, le
        # handler bloquait le lock d'etat de toute la session pendant tout ce temps.
        async with self:
            if self.loading or self.active_swimmer_key not in SWIMMERS:
                return
            self.loading = True
            ffn_id     = self.swimmer_ffn_id
            key        = self.active_swimmer_key
            existing   = self.active_results
        yield

        try:
            results_by_bassin = {
                "25m": [r for r in existing if r.get("B") == "25m"],
                "50m": [r for r in existing if r.get("B") == "50m"],
            }
            any_success = False
            with ThreadPoolExecutor(max_workers=2) as ex:
                futures_perf = {ex.submit(_fetch_perf, (bc, bl, ffn_id)): bl for bc, bl in [("25", "25m"), ("50", "50m")]}
                for f, bl in futures_perf.items():
                    try:
                        results_by_bassin[bl] = f.result(timeout=20)
                        any_success = True
                    except Exception as e:
                        print(f"[force_refresh] fetch_perf ERREUR ({bl}): {e}")

            async with self:
                # ── Performances 25m + 50m en parallèle ───────────────────
                # Remplacement par bassin, seulement si son scraping a reussi : si un
                # bassin echoue (timeout FFN, etc.), on garde ses anciennes donnees au
                # lieu d'ecraser tout le nageur avec une liste partielle (perte silencieuse).
                all_results  = _unpack(self.all_results_json)
                all_upd      = json.loads(self.all_last_update)   if self.all_last_update   not in ("{}", "") else {}
                all_results[key] = results_by_bassin["25m"] + results_by_bassin["50m"]
                if any_success:
                    all_upd[key] = time.time()
                self.all_results_json  = _pack(all_results)
                self.all_last_update   = json.dumps(all_upd)
                # Effacer classements et top10 pour forcer un rechargement à la demande
                all_rankings = _unpack(self.all_rankings_json)
                all_rankings[key] = {}
                self.all_rankings_json = _pack(all_rankings)
                all_top10 = _unpack(self.all_top10_json)
                all_top10[key] = {}
                self.all_top10_json = _pack(all_top10)

        except Exception as e:
            print(f"[force_refresh] ERREUR: {type(e).__name__}: {e}")
        finally:
            async with self:
                self.loading = False
                nage = self.selected_nage_state
        if nage:
            # Sur une page nage : les classements viennent d'etre effaces, les recharger
            # tout de suite (nav_to_nage) et redessiner le graphe avec les nouveaux temps.
            yield State.nav_to_nage(nage)
            yield State.render_chart

    # ── Top 10 ────────────────────────────────────────────────────────────────

    @rx.var(cache=True)
    def top10_dialog_data(self) -> list[Top10Entry]:
        try:
            entries = self.active_top10.get(self.top10_dialog_key, [])
            return [Top10Entry(**e) for e in entries]
        except:
            return []

    @rx.event(background=True)
    async def open_top10(self, scope: str):
        # background=True : _fetch_url() est une requete reseau synchrone vers la FFN,
        # qui bloquait sinon le lock d'etat de toute la session le temps de la requete
        # (meme anti-patron que nav_to_nage, cf. logs "state was held too long").
        async with self:
            nage = self.selected_nage.rstrip(".")
            self.top10_dialog_key = f"{nage}|{self.current_bassin}|{scope}"
            tc = scope.endswith("_tc")
            base_scope = scope.replace("_tc", "")
            labels = {"national": "France", "region": "AURA", "dept": "Isère"}
            cat = current_season_year() - self.swimmer_birth_year
            suffix = " TC" if tc else f" U{cat}"
            self.top10_dialog_title = f"Top 10 {labels[base_scope]}{suffix} — {nage} ({self.current_bassin})"
            self.top10_dialog_open = True
            deja_en_cache = f"{nage}|{self.current_bassin}|{scope}" in self.active_top10
            bl = self.current_bassin
            gender = self.swimmer_gender
            ffn_id = self.swimmer_ffn_id
            birth_year = self.swimmer_birth_year
        if deja_en_cache:
            return
        async with self:
            self.top10_loading = True
        idepr = EPREUVE_CODES.get(gender, EPREUVE_CODES["M"]).get(nage, None)
        if idepr is None:
            async with self:
                self.top10_loading = False
            return
        sai    = current_season_year()
        cat_val = sai - birth_year
        bc = "50" if bl == "50m" else "25"
        if tc or cat_val > 18:
            base_url = f"https://ffn.extranat.fr/webffn/nat_rankings.php?idact=nat&idopt=sai&go=epr&idbas={bc}&idepr={idepr}&idsai={sai}"
            suffix_map = {"national": "", "national_tc": "", "region": "&idreg=3004", "region_tc": "&idreg=3004", "dept": "&iddep=1611", "dept_tc": "&iddep=1611"}
            url = base_url + suffix_map.get(scope, "")
        else:
            base_url = f"https://ffn.extranat.fr/webffn/nat_rankings.php?idact=nat&idopt=sai&go=epr&idbas={bc}&idepr={idepr}&idsai={sai}&idcat={cat_val}"
            suffix_map = {"national": "", "region": "&idreg=3004", "dept": "&iddep=1611"}
            url = base_url + suffix_map.get(scope, "")
        try:
            h = _fetch_url(url)
            top = parse_top10(h, ffn_id)
        except:
            top = []

        async with self:
            all_top10_store = _unpack(self.all_top10_json)
            nageur_top10 = all_top10_store.get(self.active_swimmer_key, {})
            nageur_top10[f"{nage}|{bl}|{scope}"] = top
            all_top10_store[self.active_swimmer_key] = nageur_top10
            self.all_top10_json = _pack(all_top10_store)
            self.top10_loading = False

    def close_top10(self):
        self.top10_dialog_open = False

    # ── Splits dialog ─────────────────────────────────────────────────────────

    @rx.var(cache=True)
    def dialog_splits(self) -> list[SplitRow]:
        return self.dialog_splits_data

    def open_dialog(self, date: str, epreuve: str, bassin: str, temps: str, lieu: str, type_compet: str):
        self.dialog_date    = date
        self.dialog_epreuve = epreuve
        self.dialog_bassin  = bassin
        self.dialog_temps   = temps
        self.dialog_lieu    = lieu
        self.dialog_type    = type_compet
        rows: list[SplitRow] = []
        matched = None
        for r in self.filtered_data:
            if r.D == date and r.E == epreuve and r.B == bassin and r.T == temps:
                matched = r
                break
        if matched:
            if matched.S:
                rows = decode_splits(matched.S)
            if not rows:
                # Pas d'intermediaires FFN (ex: courses de 50m, un seul bassin) :
                # on synthetise une seule longueur couvrant la course entiere,
                # sinon les onglets Mouvements/Commentaires n'ont rien a afficher.
                dist_match = re.match(r"(\d+)", epreuve)
                dist_label = (dist_match.group(1) + "m") if dist_match else epreuve
                rows = [SplitRow(dist=dist_label, cumul=matched.T, partiel=matched.T, half="")]
        self.dialog_splits_data = rows
        race_key = "|".join((self.active_swimmer_key, date, epreuve, bassin, temps))
        if not self.is_coach and race_key not in self.annotated_keys:
            # Rien de saisi pour cette course : inutile de reveiller Neon (quota CU-heures).
            self.dialog_stroke_counts = [""] * len(rows)
            self.dialog_comment = ""
        else:
            # Les 2 requetes DB sont independantes -> en parallele plutot qu'en serie,
            # pour ne pas payer deux fois la latence reseau vers Neon a chaque ouverture.
            with ThreadPoolExecutor(max_workers=2) as ex:
                f_counts = ex.submit(load_stroke_counts, self.active_swimmer_key, date, epreuve, bassin, temps, len(rows))
                f_comment = ex.submit(load_comment, self.active_swimmer_key, date, epreuve, bassin, temps)
                self.dialog_stroke_counts = f_counts.result()
                self.dialog_comment = f_comment.result()
        self.dialog_open = True

    def close_dialog(self):
        self.dialog_open = False

    def set_stroke_count(self, index: int, value: str):
        clean = "".join(ch for ch in value if ch.isdigit())
        lst = list(self.dialog_stroke_counts)
        if 0 <= index < len(lst):
            lst[index] = clean
            self.dialog_stroke_counts = lst

    def save_race_data(self):
        """Enregistre les mouvements (par longueur) et le commentaire de la course."""
        if not self.is_coach:  # re-verification serveur - le rx.cond dans l'UI n'est qu'un filtre d'affichage
            return
        username = self.auth_payload.get("username", "")
        dist_labels = [s.dist for s in self.dialog_splits_data]
        with ThreadPoolExecutor(max_workers=2) as ex:
            f1 = ex.submit(
                save_stroke_counts_db, self.active_swimmer_key, self.dialog_date, self.dialog_epreuve,
                self.dialog_bassin, self.dialog_temps, dist_labels, self.dialog_stroke_counts, username,
            )
            f2 = ex.submit(
                save_comment_db, self.active_swimmer_key, self.dialog_date, self.dialog_epreuve,
                self.dialog_bassin, self.dialog_temps, self.dialog_comment, username,
            )
            f1.result()
            f2.result()
        race_key = "|".join((self.active_swimmer_key, self.dialog_date, self.dialog_epreuve, self.dialog_bassin, self.dialog_temps))
        has_info = any(v != "" for v in self.dialog_stroke_counts) or self.dialog_comment.strip() != ""
        others = [k for k in self.annotated_keys if k != race_key]
        self.annotated_keys = others + [race_key] if has_info else others
        yield rx.toast.success("Enregistré")

# ── 6. COMPOSANTS UI ─────────────────────────────────────────────────────────

def qualif_row_ui(r: QualifRow) -> rx.Component:
    return rx.hstack(
        rx.text(r.picto, font_size="0.9em", width="22px"),
        rx.text(r.label, font_size="0.75em", color=rx.color("gray", 11), flex_grow="1"),
        rx.text(r.temps, font_size="0.75em", font_weight="bold", color=rx.color("gray", 12), min_width="64px", white_space="nowrap", text_align="right"),
        rx.text(r.ecart, font_size="0.72em", font_weight="bold",
            color=rx.cond(r.qualif, rx.color("green", 9), rx.color("red", 9)),
            width="60px", text_align="right",
        ),
        spacing="2", align="center", width="100%",
    )

def nage_button(n: rx.Var[str]) -> rx.Component:
    return rx.button(
        n, on_click=lambda: State.nav_to_nage(n), variant="soft", width="100%",
        style={"background": State.nage_colors[n], "color": State.nage_text_colors[n]},
        _hover={"filter": "brightness(1.15)"},
    )

def nage_legend_ui() -> rx.Component:
    ramp = f"linear-gradient(to right, color-mix(in srgb, var(--blue-9) {NAGE_COLOR_MIN_PCT}%, transparent), color-mix(in srgb, var(--blue-9) {NAGE_COLOR_MAX_PCT}%, transparent))"
    return rx.cond(
        State.nage_legend.length() > 0,
        rx.vstack(
            rx.hstack(
                rx.text(State.nage_legend[0].to_string() + " pts", font_size="0.7em", color=rx.color("gray", 10)),
                rx.box(flex="1", height="8px", border_radius="4px", style={"background": ramp}),
                rx.text(State.nage_legend[1].to_string() + " pts", font_size="0.7em", color=rx.color("gray", 10)),
                width="100%", align="center", spacing="2",
            ),
            rx.text("Max. points par épreuve", font_size="0.7em", color=rx.color("gray", 9)),
            spacing="1", width="100%", align_items="center", padding_top="14px",
        ),
    )

def thin_divider() -> rx.Component:
    """Trait de separation toujours de 1px physique : un rx.divider() est un aplat de 1px CSS
    dont l'epaisseur varie (1 ou 2px ecran) selon sa position quand le zoom/DPR est fractionnaire ;
    une bordure est, elle, arrondie a une epaisseur constante."""
    return rx.box(width="100%", height="0", border_top="1px solid var(--gray-a6)")

def nage_group(nages) -> rx.Component:
    """Groupe de boutons d'une nage precede de son trait ; rien si le nageur ne l'a jamais nagee."""
    return rx.cond(
        nages.length() > 0,
        rx.fragment(
            thin_divider(),
            rx.grid(rx.foreach(nages, nage_button), columns="2", spacing="2", width="100%"),
        ),
    )

def ranking_value_ui(value: rx.Var, color: str) -> rx.Component:
    """Affiche un rang de classement, ou un spinner pendant son chargement
    (evite l'impression de bug pendant le court delai de recuperation FFN).
    Hauteur fixe pour que le passage spinner <-> texte ne fasse pas sauter
    le reste de la page (les deux ont une taille differente par defaut)."""
    return rx.box(
        rx.cond(
            State.nage_ranking_loading,
            rx.spinner(size="1", color=rx.color(color, 9)),
            rx.text(value, font_size="1em", font_weight="bold", color=rx.color(color, 9)),
        ),
        height="1.5em",
        display="flex",
        align_items="center",
        justify_content="center",
    )

def top10_row_ui(entry: Top10Entry) -> rx.Component:
    return rx.hstack(
        rx.text(entry.rang + ".",
            font_size="0.75em", color=rx.color("gray", 10), width="26px", text_align="right",
            font_weight=rx.cond(entry.moi, "bold", "normal"),
        ),
        rx.text(entry.nom,
            font_size="0.75em", flex_grow="1",
            color=rx.cond(entry.moi, rx.color("blue", 9), rx.color("gray", 12)),
            font_weight=rx.cond(entry.moi, "bold", "normal"),
        ),
        rx.text(entry.temps,
            font_size="0.75em", font_weight="bold",
            color=rx.cond(entry.moi, rx.color("blue", 9), rx.color("gray", 12)),
        ),
        spacing="2", align="center", width="100%",
        background_color=rx.cond(entry.moi, rx.color("blue", 2), "transparent"),
        border_radius="4px", padding_x="4px",
    )

def top10_dialog() -> rx.Component:
    return rx.dialog.root(
        rx.dialog.content(
            rx.vstack(
                rx.hstack(
                    rx.dialog.title(State.top10_dialog_title, font_weight="bold", font_size="0.85em", color=rx.color("gray", 12), margin="0"),
                    rx.spacer(),
                    rx.dialog.close(
                        rx.button(rx.icon(tag="x", size=16), variant="ghost", size="1", on_click=State.close_top10),
                    ),
                    width="100%", align="center",
                ),
                rx.dialog.description("Classement du nageur pour cette nage.", style=VISUALLY_HIDDEN_STYLE),
                rx.divider(),
                rx.cond(
                    State.top10_loading,
                    rx.center(rx.spinner(size="3"), padding="20px"),
                    rx.cond(
                        State.top10_dialog_data.length() > 0,
                        rx.vstack(rx.foreach(State.top10_dialog_data, top10_row_ui), spacing="1", width="100%"),
                        rx.text("Aucune donnée", font_size="0.8em", color=rx.color("gray", 10)),
                    ),
                ),
                spacing="3", width="100%",
            ),
            background_color=rx.color("gray", 1),
            border="1px solid var(--gray-4)",
            border_radius="16px",
            padding="16px",
            max_width="420px",
            width="92vw",
        ),
        open=State.top10_dialog_open,
        on_open_change=State.close_top10,
    )

ROW_HEIGHT = f"{DIALOG_ROW_HEIGHT_PX}px"

def split_row_ui(s: SplitRow) -> rx.Component:
    return rx.hstack(
        rx.text(s.dist + " :", font_size="0.75em", color=rx.color("gray", 10), width="52px", text_align="right"),
        rx.text(s.cumul,       font_size="0.75em", font_weight="bold", color=rx.color("gray", 12), width="64px"),
        rx.cond(
            s.partiel != "",
            rx.text("(" + s.partiel + ")", font_size="0.75em", color=rx.color("blue", 9), width="62px"),
            rx.box(width="62px"),
        ),
        rx.cond(
            s.half != "",
            rx.text("[" + s.half + "]", font_size="0.72em", color=rx.color("green", 9)),
            rx.box(),
        ),
        spacing="2", align="center", height=ROW_HEIGHT,
    )

def movement_row_ui(s: SplitRow, i: int) -> rx.Component:
    return rx.hstack(
        rx.text(s.dist + " :", font_size="0.75em", color=rx.color("gray", 10), width="52px", text_align="right"),
        rx.hstack(
            rx.cond(
                State.is_coach,
                rx.input(
                    value=State.dialog_stroke_counts[i],
                    on_change=lambda v: State.set_stroke_count(i, v),
                    placeholder="nb", width="52px", size="1", inputmode="numeric",
                    text_align="right",
                    style={"height": "20px", "minHeight": "20px", "paddingTop": "0px", "paddingBottom": "0px"},
                ),
                rx.cond(
                    State.dialog_stroke_counts[i] != "",
                    rx.text(State.dialog_stroke_counts[i], font_size="0.75em", font_weight="bold", color=rx.color("gray", 12), width="52px", text_align="right"),
                    rx.text("—", font_size="0.75em", color=rx.color("gray", 8), width="52px", text_align="right"),
                ),
            ),
            rx.text("mouv.", font_size="0.68em", color=rx.color("gray", 9)),
            spacing="2", align="center", height=ROW_HEIGHT,
        ),
        rx.spacer(),
        rx.cond(
            State.dialog_swim_index[i] != "",
            rx.text(State.dialog_swim_index[i] + " IN", font_size="0.72em", color=rx.color("purple", 9)),
            rx.box(),
        ),
        spacing="2", align="center", width="100%", height=ROW_HEIGHT, padding_right="14px",
    )

def splits_dialog() -> rx.Component:
    return rx.dialog.root(
        rx.dialog.content(
            rx.vstack(
                rx.hstack(
                    rx.vstack(
                        rx.dialog.title(State.dialog_lieu, font_weight="bold", font_size="0.9em", color=rx.color("gray", 12), margin="0"),
                        rx.text(State.dialog_date + "  " + State.dialog_type, font_size="0.72em", color=rx.color("gray", 10)),
                        spacing="0", align_items="start",
                    ),
                    rx.spacer(),
                    rx.dialog.close(
                        rx.button(rx.icon(tag="x", size=16), variant="ghost", size="1", on_click=State.close_dialog),
                    ),
                    width="100%", align="start",
                ),
                rx.dialog.description("Détail de la course : intermédiaires, mouvements et commentaires.", style=VISUALLY_HIDDEN_STYLE),
                rx.divider(),
                rx.tabs.root(
                    rx.tabs.list(
                        rx.tabs.trigger("Inter.", value="inter"),
                        rx.tabs.trigger(
                            "Mouv.", value="mvt", disabled=State.dialog_movements_tab_disabled,
                            style={"opacity": rx.cond(State.dialog_movements_tab_disabled, "0.35", "1"), "cursor": rx.cond(State.dialog_movements_tab_disabled, "not-allowed", "pointer")},
                        ),
                        rx.tabs.trigger(
                            "Comment.", value="com", disabled=State.dialog_comment_tab_disabled,
                            style={"opacity": rx.cond(State.dialog_comment_tab_disabled, "0.35", "1"), "cursor": rx.cond(State.dialog_comment_tab_disabled, "not-allowed", "pointer")},
                        ),
                    ),
                    rx.tabs.content(
                        rx.box(
                            rx.cond(
                                State.dialog_splits.length() > 0,
                                rx.vstack(
                                    rx.foreach(State.dialog_splits, split_row_ui),
                                    spacing="0", align_items="start", width="100%",
                                    style={"lineHeight": "1.2"},
                                ),
                                rx.text("Aucun temps de passage", font_size="0.8em", color=rx.color("gray", 10)),
                            ),
                            height=State.dialog_tab_height, overflow_y="auto", width="100%",
                        ),
                        value="inter", padding_top="6px",
                    ),
                    rx.tabs.content(
                        rx.box(
                            rx.cond(
                                State.dialog_splits.length() > 0,
                                rx.vstack(
                                    rx.foreach(State.dialog_splits, movement_row_ui),
                                    spacing="0", align_items="start", width="100%",
                                    style={"lineHeight": "1.2"},
                                ),
                                rx.text("Aucun temps de passage", font_size="0.8em", color=rx.color("gray", 10)),
                            ),
                            height=State.dialog_tab_height, overflow_y="auto", width="100%",
                        ),
                        value="mvt", padding_top="6px",
                    ),
                    rx.tabs.content(
                        rx.box(
                            rx.cond(
                                State.is_coach,
                                rx.text_area(
                                    placeholder="Commentaire sur la course...",
                                    value=State.dialog_comment,
                                    on_change=State.set_dialog_comment,
                                    width="100%", height="100%", resize="none",
                                ),
                                rx.cond(
                                    State.dialog_comment != "",
                                    rx.text(State.dialog_comment, font_size="0.8em", color=rx.color("gray", 12), white_space="pre-wrap"),
                                    rx.text("Aucun commentaire", font_size="0.8em", color=rx.color("gray", 10)),
                                ),
                            ),
                            height=State.dialog_tab_height, overflow_y="auto", width="100%",
                        ),
                        value="com", padding_top="6px",
                    ),
                    default_value="inter", width="100%",
                ),
                rx.cond(
                    State.is_coach,
                    rx.button("Enregistrer", on_click=State.save_race_data, width="100%", size="2"),
                    rx.box(),
                ),
                spacing="3", width="100%",
            ),
            background_color=rx.color("gray", 1),
            border="1px solid var(--gray-4)",
            border_radius="16px",
            padding="16px",
            max_width="360px",
            width="92vw",
        ),
        open=State.dialog_open,
        on_open_change=State.close_dialog,
    )

def swimmer_card(key: str, sw: dict) -> rx.Component:
    """Carte nageur compacte — photo 60px."""
    photo = sw.get("photo", "")
    age = current_season_year() - sw["birth_year"]
    cat = "TC" if age > 18 else f"U{age}"
    return rx.box(
        rx.hstack(
            rx.cond(
                photo != "",
                rx.image(src=f"/{photo}", width="52px", height="52px", border_radius="50%", object_fit="cover"),
                rx.box(
                    rx.text(sw["name"][0], font_size="1.2em", font_weight="bold", color=rx.color("blue", 9)),
                    width="52px", height="52px", border_radius="50%",
                    background_color=rx.color("blue", 3),
                    display="flex", align_items="center", justify_content="center",
                    flex_shrink="0",
                ),
            ),
            rx.vstack(
                rx.text(sw["name"], font_weight="bold", font_size="0.9em", color=rx.color("gray", 12)),
                rx.text(f"{sw['birth_year']} ({cat})", font_size="0.75em", color=rx.color("gray", 10)),
                spacing="0", align_items="start",
            ),
            spacing="3", align="center",
        ),
        padding="10px 14px",
        border_radius="10px",
        border="1px solid var(--gray-4)",
        background_color=rx.color("gray", 2),
        cursor="pointer",
        _hover={"background_color": rx.color("blue", 2), "border_color": rx.color("blue", 6)},
        on_click=State.select_swimmer(key),
        width="100%",
    )


def header_accueil() -> rx.Component:
    return rx.hstack(
        rx.image(src="/icon.jpg", width="40px", height="40px", border_radius="8px", object_fit="cover"),
        rx.text("Pont de Claix Natation", font_weight="bold", font_size="0.95em", color=rx.color("gray", 12)),
        rx.spacer(),
        rx.color_mode.button(variant="ghost"),
        rx.button(rx.icon(tag="settings"), on_click=State.open_settings, variant="ghost"),
        width="100%", align="center", padding_x="1em", padding_y="0.6em",
        border_bottom="1px solid var(--gray-4)",
        background_color=rx.color("gray", 1),
    )


def login_page() -> rx.Component:
    return rx.theme(
        rx.center(
            rx.vstack(
                rx.image(src="/icon.jpg", width="56px", height="56px", border_radius="12px", object_fit="cover"),
                rx.text("Connexion entraîneur / admin", font_weight="bold", font_size="1em", color=rx.color("gray", 12)),
                rx.input(
                    placeholder="Identifiant",
                    value=State.login_username,
                    on_change=State.set_login_username,
                    width="100%",
                ),
                rx.input(
                    placeholder="Mot de passe",
                    type="password",
                    value=State.login_password,
                    on_change=State.set_login_password,
                    width="100%",
                ),
                rx.cond(
                    State.login_error != "",
                    rx.text(State.login_error, color=rx.color("red", 9), font_size="0.8em"),
                    rx.box(),
                ),
                rx.button("Se connecter", on_click=State.login, width="100%"),
                rx.link(rx.text("Mot de passe oublié ?", font_size="0.8em", color=rx.color("blue", 9)), href="/forgot-password"),
                spacing="3",
                background_color=rx.color("gray", 1),
                border="1px solid var(--gray-4)",
                border_radius="16px",
                padding="24px",
                max_width="320px",
                width="92vw",
            ),
            min_height="100vh", width="100%",
        ),
    )

def settings_dialog() -> rx.Component:
    return rx.dialog.root(
        rx.dialog.content(
            rx.vstack(
                rx.hstack(
                    rx.vstack(
                        rx.dialog.title("Paramètres du compte", font_weight="bold", font_size="0.9em", color=rx.color("gray", 12), margin="0"),
                        rx.text(State.auth_payload.get("username", ""), font_size="0.72em", color=rx.color("gray", 10)),
                        spacing="0", align_items="start",
                    ),
                    rx.spacer(),
                    rx.dialog.close(
                        rx.button(rx.icon(tag="x", size=16), variant="ghost", size="1", on_click=State.close_settings),
                    ),
                    width="100%", align="start",
                ),
                rx.dialog.description("Changer de mot de passe, ou déclencher une sauvegarde.", style=VISUALLY_HIDDEN_STYLE),
                rx.divider(),
                rx.text("Changer de mot de passe", font_size="0.8em", font_weight="bold", color=rx.color("gray", 12)),
                rx.input(
                    placeholder="Mot de passe actuel", type="password",
                    value=State.settings_current_password, on_change=State.set_settings_current_password,
                    width="100%",
                ),
                rx.input(
                    placeholder="Nouveau mot de passe", type="password",
                    value=State.settings_new_password, on_change=State.set_settings_new_password,
                    width="100%",
                ),
                rx.input(
                    placeholder="Confirmer le nouveau mot de passe", type="password",
                    value=State.settings_new_password2, on_change=State.set_settings_new_password2,
                    width="100%",
                ),
                rx.cond(
                    State.settings_error != "",
                    rx.text(State.settings_error, color=rx.color("red", 9), font_size="0.8em"),
                    rx.box(),
                ),
                rx.cond(
                    State.settings_message != "",
                    rx.text(State.settings_message, color=rx.color("green", 9), font_size="0.8em"),
                    rx.box(),
                ),
                rx.button("Mettre à jour le mot de passe", on_click=State.change_password, width="100%"),
                rx.cond(
                    State.is_admin,
                    rx.fragment(
                        rx.divider(),
                        rx.button(
                            rx.icon(tag="download", size=14), "Déclencher une sauvegarde",
                            on_click=State.trigger_backup_now, variant="soft", width="100%",
                        ),
                    ),
                    rx.box(),
                ),
                rx.divider(),
                rx.button("Se déconnecter", on_click=State.logout, variant="soft", color_scheme="red", width="100%"),
                spacing="3", width="100%",
            ),
            background_color=rx.color("gray", 1),
            border="1px solid var(--gray-4)",
            border_radius="16px",
            padding="16px",
            max_width="360px",
            width="92vw",
        ),
        open=State.settings_dialog_open,
        on_open_change=State.close_settings,
    )

def forgot_password_page() -> rx.Component:
    return rx.theme(
        rx.center(
            rx.vstack(
                rx.image(src="/icon.jpg", width="56px", height="56px", border_radius="12px", object_fit="cover"),
                rx.text("Mot de passe oublié", font_weight="bold", font_size="1em", color=rx.color("gray", 12)),
                rx.text(
                    "Entrez votre adresse email, un lien de réinitialisation vous sera envoyé si un compte y est associé.",
                    font_size="0.78em", color=rx.color("gray", 10), text_align="center",
                ),
                rx.input(
                    placeholder="Adresse email",
                    value=State.forgot_email, on_change=State.set_forgot_email,
                    width="100%",
                ),
                rx.cond(
                    State.forgot_message != "",
                    rx.text(State.forgot_message, color=rx.color("green", 9), font_size="0.8em", text_align="center"),
                    rx.box(),
                ),
                rx.button("Envoyer le lien", on_click=State.request_password_reset, width="100%"),
                rx.link(rx.text("← Retour à la connexion", font_size="0.8em", color=rx.color("gray", 10)), href="/login"),
                spacing="3",
                background_color=rx.color("gray", 1),
                border="1px solid var(--gray-4)",
                border_radius="16px",
                padding="24px",
                max_width="320px",
                width="92vw",
            ),
            min_height="100vh", width="100%",
        ),
    )

def reset_password_page() -> rx.Component:
    return rx.theme(
        rx.center(
            rx.vstack(
                rx.image(src="/icon.jpg", width="56px", height="56px", border_radius="12px", object_fit="cover"),
                rx.text("Nouveau mot de passe", font_weight="bold", font_size="1em", color=rx.color("gray", 12)),
                rx.cond(
                    State.reset_username != "",
                    rx.fragment(
                        rx.input(
                            placeholder="Nouveau mot de passe", type="password",
                            value=State.reset_new_password, on_change=State.set_reset_new_password,
                            width="100%",
                        ),
                        rx.input(
                            placeholder="Confirmer le nouveau mot de passe", type="password",
                            value=State.reset_new_password2, on_change=State.set_reset_new_password2,
                            width="100%",
                        ),
                        rx.button("Réinitialiser", on_click=State.do_reset_password, width="100%"),
                    ),
                    rx.text("Lien invalide ou expiré — refaites une demande depuis la page de connexion.",
                        font_size="0.82em", color=rx.color("red", 9), text_align="center"),
                ),
                rx.cond(
                    State.reset_error != "",
                    rx.text(State.reset_error, color=rx.color("red", 9), font_size="0.8em"),
                    rx.box(),
                ),
                rx.cond(
                    State.reset_message != "",
                    rx.text(State.reset_message, color=rx.color("green", 9), font_size="0.8em"),
                    rx.box(),
                ),
                rx.link(rx.text("← Retour à la connexion", font_size="0.8em", color=rx.color("gray", 10)), href="/login"),
                spacing="3",
                background_color=rx.color("gray", 1),
                border="1px solid var(--gray-4)",
                border_radius="16px",
                padding="24px",
                max_width="320px",
                width="92vw",
            ),
            min_height="100vh", width="100%",
        ),
    )

def header_nageur() -> rx.Component:
    return rx.hstack(
        rx.cond(
            State.is_authenticated,
            # entraineur/admin connecte : logo cliquable -> retour a la liste des nageurs
            rx.image(
                src="/icon.jpg", width="40px", height="40px", border_radius="8px", object_fit="cover",
                cursor="pointer", on_click=State.nav_to_accueil,
            ),
            # visiteur non authentifie : logo statique, aucun lien vers l'espace entraineur
            rx.image(
                src="/icon.jpg", width="40px", height="40px", border_radius="8px", object_fit="cover",
            ),
        ),
        rx.spacer(),
        rx.hstack(
            rx.cond(
                State.swimmer_photo != "",
                rx.image(src="/" + State.swimmer_photo, width="36px", height="36px", border_radius="50%", object_fit="cover"),
                rx.box(
                    rx.text(State.swimmer_name[0], font_size="1.1em", font_weight="bold", color=rx.color("blue", 9)),
                    width="36px", height="36px", border_radius="50%",
                    background_color=rx.color("blue", 3),
                    display="flex", align_items="center", justify_content="center",
                ),
            ),
            rx.text(State.swimmer_name, font_weight="bold", font_size="0.9em", color=rx.color("gray", 12)),
            spacing="2", align="center",
            cursor="pointer", on_click=State.nav_back_to_nageur,
        ),
        rx.spacer(),
        rx.hstack(
            rx.color_mode.button(variant="ghost"),
            rx.button(rx.icon(tag="refresh-cw"), on_click=State.force_refresh, variant="ghost", loading=State.loading),
            spacing="1",
        ),
        width="100%", align="center", padding_x="1em", padding_y="0.6em",
        border_bottom="1px solid var(--gray-4)",
        background_color=rx.color("gray", 1),
        position="sticky", top="0", z_index="10",
    )

def header_nage() -> rx.Component:
    return header_nageur()

def index():
    l_style = dict(font_size="0.75em", font_weight="bold", color=rx.color("gray", 11), margin_bottom="4px", margin_left="4px")
    return rx.theme(
        rx.center(
        splits_dialog(),
        top10_dialog(),
        settings_dialog(),
        rx.cond(
            State.loading_init,
            rx.center(rx.spinner(size="3"), min_height="100vh"),
            rx.cond(
            State.active_swimmer_key == "",
            rx.cond(
                State.is_authenticated,
                # ── PAGE ACCUEIL : grille nageurs (reservee coach/admin) ──
                rx.vstack(
                    header_accueil(),
                    rx.vstack(
                        rx.text("Garçons", font_size="0.8em", font_weight="bold", color=rx.color("gray", 10), padding_x="1em"),
                        rx.vstack(
                            *[swimmer_card(k, v) for k, v in sorted(
                                ((k, v) for k, v in SWIMMERS.items() if v["gender"] == "M" and not v.get("hors_groupe")),
                                key=lambda x: x[1]["birth_year"], reverse=True
                            )],
                            spacing="2", width="100%", padding_x="1em",
                        ),
                        rx.text("Filles", font_size="0.8em", font_weight="bold", color=rx.color("gray", 10), padding_x="1em", padding_top="0.5em"),
                        rx.vstack(
                            *[swimmer_card(k, v) for k, v in sorted(
                                ((k, v) for k, v in SWIMMERS.items() if v["gender"] == "F" and not v.get("hors_groupe")),
                                key=lambda x: x[1]["birth_year"], reverse=True
                            )],
                            spacing="2", width="100%", padding_x="1em",
                        ),
                        rx.text("Hors groupe Philippe", font_size="0.8em", font_weight="bold", color=rx.color("gray", 10), padding_x="1em", padding_top="0.5em"),
                        rx.vstack(
                            *[swimmer_card(k, v) for k, v in sorted(
                                ((k, v) for k, v in SWIMMERS.items() if v.get("hors_groupe")),
                                key=lambda x: x[1]["birth_year"], reverse=True
                            )],
                            spacing="2", width="100%", padding_x="1em",
                        ),
                        spacing="2", width="100%", padding_y="1em",
                    ),
                    width=["100%", "420px"], spacing="0",
                ),
                # visiteur non authentifie : on_load redirige vers /login,
                # ceci ne s'affiche qu'un bref instant avant la redirection.
                rx.center(rx.spinner(size="3"), min_height="100vh"),
            ),
            rx.cond(
                State.selected_nage == "",
                # ── PAGE NAGEUR : liste des nages ────────────────────
                rx.vstack(
                    header_nageur(),
                    rx.vstack(
                        rx.vstack(
                            rx.text("Bassin", style=l_style),
                            rx.segmented_control.root(
                                rx.segmented_control.item("25m", value="25m"),
                                rx.segmented_control.item("50m", value="50m"),
                                on_change=State.change_bassin, value=State.current_bassin, width="100%",
                            ),
                            width="100%", align_items="start", spacing="0",
                        ),
                        rx.vstack(
                            rx.text("Nage", style=l_style),
                            rx.cond(
                                State.available_nages.length() > 0,
                                rx.vstack(
                                    rx.grid(rx.foreach(State.nages_nl,  nage_button), columns="2", spacing="2", width="100%"),
                                    nage_group(State.nages_bra),
                                    nage_group(State.nages_pap),
                                    nage_group(State.nages_dos),
                                    nage_group(State.nages_4n),
                                    nage_legend_ui(),
                                    spacing="2", width="100%",
                                ),
                                rx.center(
                                    rx.vstack(
                                        rx.text("Pas encore de données", font_size="0.9em", color=rx.color("gray", 10), font_weight="bold"),
                                        rx.hstack(
                                            rx.text("Appuyez sur", font_size="0.8em", color=rx.color("gray", 9)),
                                            rx.icon(tag="refresh-cw", size=14, color=rx.color("gray", 9)),
                                            rx.text("pour charger", font_size="0.8em", color=rx.color("gray", 9)),
                                            spacing="1", align="center",
                                        ),
                                        spacing="2", align="center",
                                    ),
                                    min_height="200px", width="100%",
                                ),
                            ),
                            width="100%", align_items="start", spacing="1",
                        ),
                        spacing="4", padding="1em", width="100%",
                    ),
                    width=["100%", "420px"], spacing="0",
                ),
                # ── PAGE NAGE : détail ───────────────────────────────
                rx.vstack(
                    header_nage(),
                    rx.vstack(
                        rx.hstack(
                            rx.icon_button(
                                rx.icon(tag="chevron-left", size=18),
                                on_click=State.nav_back_to_nageur,
                                variant="ghost", color_scheme="gray", size="2",
                            ),
                            rx.heading(State.selected_nage + " (" + State.current_bassin + ")", size="4", color=rx.color("gray", 12)),
                            spacing="2", align="center", width="100%",
                        ),
                        rx.segmented_control.root(
                            rx.segmented_control.item("25m", value="25m"),
                            rx.segmented_control.item("50m", value="50m"),
                            on_change=State.change_bassin, value=State.current_bassin, width="100%",
                        ),
                        rx.hstack(
                            rx.badge("RECORD : " + State.best_time_val, color_scheme="blue", variant="solid", size="3", flex_grow="1"),
                            width="100%",
                        ),
                        # ── Classements ──────────────────────────────
                        rx.vstack(
                            rx.text(State.ranking_title, font_size="0.72em", font_weight="bold", color=rx.color("gray", 11)),
                            rx.cond(
                                State.is_senior,
                                # ── Senior : TC uniquement ───────────
                                rx.hstack(
                                    rx.vstack(
                                        rx.hstack(rx.html('<svg width="16" height="11" viewBox="0 0 3 2" style="display:inline-block;vertical-align:middle;border-radius:1px;"><rect width="1" height="2" fill="#002395"/><rect width="1" height="2" x="1" fill="#fff"/><rect width="1" height="2" x="2" fill="#ed2939"/></svg>'), rx.text("France", font_size="0.7em", color=rx.color("gray", 11)), spacing="1", align="center"),
                                        ranking_value_ui(State.ranking_national_tc_txt, "blue"),
                                        spacing="0", align_items="center", flex_grow="1", cursor="pointer", on_click=State.open_top10("national_tc"),
                                    ),
                                    rx.divider(orientation="vertical", height="32px"),
                                    rx.vstack(
                                        rx.hstack(rx.text("🏔", font_size="0.8em"), rx.text("AURA", font_size="0.7em", color=rx.color("gray", 11)), spacing="1", align="center"),
                                        ranking_value_ui(State.ranking_region_tc_txt, "green"),
                                        spacing="0", align_items="center", flex_grow="1", cursor="pointer", on_click=State.open_top10("region_tc"),
                                    ),
                                    rx.divider(orientation="vertical", height="32px"),
                                    rx.vstack(
                                        rx.hstack(rx.text("📍", font_size="0.8em"), rx.text("Isère", font_size="0.7em", color=rx.color("gray", 11)), spacing="1", align="center"),
                                        ranking_value_ui(State.ranking_dept_tc_txt, "orange"),
                                        spacing="0", align_items="center", flex_grow="1", cursor="pointer", on_click=State.open_top10("dept_tc"),
                                    ),
                                    width="100%", align="center", padding_top="8px",
                                ),
                                # ── Jeune : onglets cat + TC ─────────
                                rx.tabs.root(
                                    rx.tabs.list(
                                        rx.tabs.trigger(State.current_category, value="cat", flex_grow="1"),
                                        rx.tabs.trigger("TC", value="tc", flex_grow="1"),
                                        width="100%",
                                    ),
                                    rx.tabs.content(
                                        rx.hstack(
                                            rx.vstack(
                                                rx.hstack(rx.html('<svg width="16" height="11" viewBox="0 0 3 2" style="display:inline-block;vertical-align:middle;border-radius:1px;"><rect width="1" height="2" fill="#002395"/><rect width="1" height="2" x="1" fill="#fff"/><rect width="1" height="2" x="2" fill="#ed2939"/></svg>'), rx.text("France", font_size="0.7em", color=rx.color("gray", 11)), spacing="1", align="center"),
                                                ranking_value_ui(State.ranking_national_txt, "blue"),
                                                spacing="0", align_items="center", flex_grow="1", cursor="pointer", on_click=State.open_top10("national"),
                                            ),
                                            rx.divider(orientation="vertical", height="32px"),
                                            rx.vstack(
                                                rx.hstack(rx.text("🏔", font_size="0.8em"), rx.text("AURA", font_size="0.7em", color=rx.color("gray", 11)), spacing="1", align="center"),
                                                ranking_value_ui(State.ranking_region_txt, "green"),
                                                spacing="0", align_items="center", flex_grow="1", cursor="pointer", on_click=State.open_top10("region"),
                                            ),
                                            rx.divider(orientation="vertical", height="32px"),
                                            rx.vstack(
                                                rx.hstack(rx.text("📍", font_size="0.8em"), rx.text("Isère", font_size="0.7em", color=rx.color("gray", 11)), spacing="1", align="center"),
                                                ranking_value_ui(State.ranking_dept_txt, "orange"),
                                                spacing="0", align_items="center", flex_grow="1", cursor="pointer", on_click=State.open_top10("dept"),
                                            ),
                                            width="100%", align="center", padding_top="8px",
                                        ),
                                        value="cat",
                                    ),
                                    rx.tabs.content(
                                        rx.hstack(
                                            rx.vstack(
                                                rx.hstack(rx.html('<svg width="16" height="11" viewBox="0 0 3 2" style="display:inline-block;vertical-align:middle;border-radius:1px;"><rect width="1" height="2" fill="#002395"/><rect width="1" height="2" x="1" fill="#fff"/><rect width="1" height="2" x="2" fill="#ed2939"/></svg>'), rx.text("France", font_size="0.7em", color=rx.color("gray", 11)), spacing="1", align="center"),
                                                ranking_value_ui(State.ranking_national_tc_txt, "blue"),
                                                spacing="0", align_items="center", flex_grow="1", cursor="pointer", on_click=State.open_top10("national_tc"),
                                            ),
                                            rx.divider(orientation="vertical", height="32px"),
                                            rx.vstack(
                                                rx.hstack(rx.text("🏔", font_size="0.8em"), rx.text("AURA", font_size="0.7em", color=rx.color("gray", 11)), spacing="1", align="center"),
                                                ranking_value_ui(State.ranking_region_tc_txt, "green"),
                                                spacing="0", align_items="center", flex_grow="1", cursor="pointer", on_click=State.open_top10("region_tc"),
                                            ),
                                            rx.divider(orientation="vertical", height="32px"),
                                            rx.vstack(
                                                rx.hstack(rx.text("📍", font_size="0.8em"), rx.text("Isère", font_size="0.7em", color=rx.color("gray", 11)), spacing="1", align="center"),
                                                ranking_value_ui(State.ranking_dept_tc_txt, "orange"),
                                                spacing="0", align_items="center", flex_grow="1", cursor="pointer", on_click=State.open_top10("dept_tc"),
                                            ),
                                            width="100%", align="center", padding_top="8px",
                                        ),
                                        value="tc",
                                    ),
                                    default_value="cat", width="100%",
                                ),
                            ),
                            spacing="1", align_items="start",
                            width="100%", padding="8px 12px",
                            border_radius="8px",
                            background_color=rx.color("gray", 2),
                            border="1px solid var(--gray-4)",
                        ),
                        # ── Qualifications ───────────────────────────
                        rx.cond(
                            State.qualif_rows.length() > 0,
                            rx.vstack(
                                rx.text(f"Qualifications {GRILLES_SAISON}", font_size="0.72em", font_weight="bold", color=rx.color("gray", 11)),
                                rx.foreach(State.qualif_rows, qualif_row_ui),
                                spacing="1", align_items="start",
                                width="100%", padding="8px 12px",
                                border_radius="8px",
                                background_color=rx.color("gray", 2),
                                border="1px solid var(--gray-4)",
                            ),
                        ),
                        rx.table.root(
                            rx.table.header(
                                rx.table.row(
                                    rx.table.column_header_cell("Date"),
                                    rx.table.column_header_cell("Temps"),
                                    rx.table.column_header_cell("Points", text_align="right"),
                                    rx.table.column_header_cell(
                                        rx.popover.root(
                                            rx.popover.trigger(
                                                rx.box(
                                                    rx.icon(tag="info", size=14, color=rx.color("gray", 10)),
                                                    display="inline-flex", cursor="pointer", title="Info entraîneur",
                                                ),
                                            ),
                                            rx.popover.content(
                                                rx.text("Une coche indique que l'entraîneur a saisi des mouvements ou un commentaire pour cette course.", font_size="0.8em"),
                                                size="1", max_width="220px",
                                            ),
                                        ),
                                        text_align="center", width="1%",
                                    ),
                                ),
                            ),
                            rx.table.body(
                                rx.foreach(
                                    State.filtered_data,
                                    lambda r: rx.table.row(
                                        rx.table.cell(r.D),
                                        rx.table.cell(rx.text(r.T, font_weight=rx.cond(r.T == State.best_time_val, "bold", "normal"), color=rx.cond(r.T == State.best_time_val, rx.color("blue", 9), rx.color("gray", 12)))),
                                        rx.table.cell(rx.text(r.P.split(" ")[0], color=rx.color("gray", 11)), text_align="right"),
                                        rx.table.cell(
                                            rx.cond(
                                                State.annotated_keys.contains(State.active_swimmer_key + "|" + r.D + "|" + r.E + "|" + r.B + "|" + r.T),
                                                rx.icon(tag="check", size=14, color=rx.color("gray", 11), title="Info entraîneur"),
                                            ),
                                            text_align="center",
                                        ),
                                        cursor="pointer",
                                        _hover={"background_color": "var(--gray-3)"},
                                        on_click=State.open_dialog(r.D, r.E, r.B, r.T, r.N, r.V),
                                    ),
                                ),
                            ),
                            width="100%", size="1", variant="surface",
                        ),
                        rx.box(
                            rx.el.canvas(
                                id="swc",
                                style={"width": "100%", "height": "220px"},
                                on_mount=State.render_chart,
                            ),
                            width="100%", border="1px solid var(--gray-4)",
                            border_radius="12px", overflow="hidden", padding="10px",
                        ),
                        spacing="4", padding="0.8em", width="100%", padding_bottom="5em",
                    ),
                    width=["100%", "420px"], spacing="0",
                ),
            ),
            ),
        ),
        min_height="0",
        ),
        appearance="inherit",
    )

app = rx.App(
    theme=rx.theme(appearance="inherit"),
    head_components=[
        # Analytics (Umami, respect de la vie privee, pas de cookie - pas de bandeau necessaire)
        # Umami ne regroupe que par chemin : on reecrit l'URL envoyee en /nageur/<cle>[/<nage>]
        # pour que chaque page nage ait sa propre ligne (l'adresse affichee dans le navigateur ne change pas).
        rx.el.script(
            "window.pdcUmamiBeforeSend=function(t,p){try{var u=new URL(p.url),q=u.searchParams,"
            "k=q.get('nageur'),n=q.get('nage'),m=u.pathname.match(/^\\/nageur\\/([^\\/]+)/);"
            "if(m)k=m[1];if(k){var s='/nageur/'+k;"
            "if(n)s+='/'+n.replace(/\\./g,'').trim().replace(/\\s+/g,'-');"
            "u.pathname=s;u.search='';p.url=u.toString();}}catch(e){}return p;};"
        ),
        rx.el.script(src="https://cloud.umami.is/script.js", defer=True, custom_attrs={"data-website-id": "1427d690-95e9-424b-98d8-3f68f017eafa", "data-before-send": "pdcUmamiBeforeSend"}),
        rx.el.script(src="https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.1/chart.umd.min.js", defer=True),
        rx.el.script(src="https://cdn.jsdelivr.net/npm/chartjs-adapter-date-fns@3/dist/chartjs-adapter-date-fns.bundle.min.js", defer=True),
        rx.el.script("document.documentElement.lang='fr';"),
        rx.el.script("try{['multi_results_v1','multi_ranks_v1','multi_top10_v1','multi_upd_v1'].forEach(function(k){localStorage.removeItem(k)})}catch(e){}"),
        rx.el.title("PdC Swim"),
        rx.el.meta(http_equiv="content-language", content="fr"),
        rx.el.style("html { overflow-y: scroll; }"),
        rx.el.link(rel="icon", type="image/jpeg", href="/icon.jpg"),
        rx.el.link(rel="apple-touch-icon", sizes="512x512", href="/icon.jpg"),
        rx.el.meta(name="apple-mobile-web-app-capable", content="yes"),
        rx.el.meta(name="apple-mobile-web-app-status-bar-style", content="default"),
        rx.el.meta(name="apple-mobile-web-app-title", content="PdC Swim"),
        rx.el.meta(name="mobile-web-app-capable", content="yes"),
    ],
)
app._api.add_route("/api/backup", backup_endpoint, methods=["GET"])
app.add_page(index, route="/", on_load=State.on_load)
app.add_page(login_page, route="/login")
app.add_page(forgot_password_page, route="/forgot-password")
app.add_page(reset_password_page, route="/reset-password", on_load=State.on_load_reset_password)
app.add_page(index, route="/nageur/tristan",  on_load=State.on_load_route)
app.add_page(index, route="/nageur/louis",    on_load=State.on_load_route)
app.add_page(index, route="/nageur/anthony",  on_load=State.on_load_route)
app.add_page(index, route="/nageur/matthieu", on_load=State.on_load_route)
app.add_page(index, route="/nageur/aline",    on_load=State.on_load_route)
app.add_page(index, route="/nageur/nola",     on_load=State.on_load_route)
app.add_page(index, route="/nageur/arthur",   on_load=State.on_load_route)
app.add_page(index, route="/nageur/corentin", on_load=State.on_load_route)
app.add_page(index, route="/nageur/olivia",   on_load=State.on_load_route)
app.add_page(index, route="/nageur/nathan",   on_load=State.on_load_route)
app.add_page(index, route="/nageur/lise",     on_load=State.on_load_route)
app.add_page(index, route="/nageur/anna",     on_load=State.on_load_route)
app.add_page(index, route="/nageur/oscar",    on_load=State.on_load_route)