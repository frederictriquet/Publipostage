#!/usr/bin/env python3
"""Publipostage - Publie des vidéos sur Instagram et TikTok depuis la ligne de commande."""

import argparse
import atexit
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
import traceback

import requests

from instagram_auth import fetch_instagram_account, get_instagram_token
from profiles import ProfileError, load_config, load_profile

INSTAGRAM_API = "https://graph.instagram.com/v25.0"
TIKTOK_API = "https://open.tiktokapis.com/v2"
LITTERBOX_URL = "https://litterbox.catbox.moe/resources/internals/api.php"
UGUU_URL = "https://uguu.se/upload?output=text"
CATBOX_URL = "https://catbox.moe/user/api.php"
TEMP_HOST_RETENTION = "72h"
# PrivaSend (self-hosted): the instance URL comes from config.toml, the upload token from
# the PRIVASEND_TOKEN environment variable. Files are deleted once publishing is over.
PRIVASEND_TTL = "24h"
PRIVASEND_TYPES = {".mp4": "video/mp4", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png"}
# Taille maximale (Mo) : borne haute, la limite réelle est déclarée par hébergeur.
TEMP_MAX_SIZE_MB = 1000
YOUTUBE_SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]


# --- Diagnostic ---

VERBOSE = False


def log(msg):
    """Message normal sur stdout."""
    print(msg)


def err(msg):
    """Message d'erreur sur stderr (toujours affiché)."""
    print(msg, file=sys.stderr)


def debug(msg):
    """Message de diagnostic détaillé, affiché seulement avec --verbose."""
    if VERBOSE:
        print(f"  [debug] {msg}", file=sys.stderr)


def redact(text):
    """Masque les tokens dans un texte destiné à l'affichage."""
    text = re.sub(r"(access_token=)[^&\s'\"]+", r"\1<TOKEN>", text)
    return re.sub(r"(Bearer )\S+", r"\1<TOKEN>", text)


def indent(text, prefix="    "):
    """Indente chaque ligne d'un bloc de texte."""
    return "\n".join(prefix + line for line in str(text).splitlines())


def describe_response(resp, max_body=2000):
    """Décrit une réponse HTTP : statut, headers utiles, corps (tronqué)."""
    body = resp.text or ""
    truncated = f"... [{len(body)} octets au total]" if len(body) > max_body else ""
    lines = [
        f"HTTP {resp.status_code} {resp.reason}",
        f"URL      : {redact(resp.url)}",
        f"Type     : {resp.headers.get('Content-Type', '?')}",
        f"Corps    : {redact(body[:max_body])}{truncated}",
    ]
    trace = resp.headers.get("x-fb-trace-id") or resp.headers.get("x-fb-rev")
    if trace:
        lines.append(f"Trace    : {trace}")
    return "\n".join(lines)


def format_meta_error(resp):
    """Formate l'erreur d'une réponse Meta/Instagram en exploitant tous ses champs.

    L'API Graph renvoie un objet `error` riche (message, code, subcode, message
    utilisateur, fbtrace_id) qu'il faut restituer intégralement : c'est la seule
    information exploitable pour diagnostiquer un refus.
    """
    try:
        payload = resp.json()
    except ValueError:
        return describe_response(resp)

    error = payload.get("error")
    if not isinstance(error, dict):
        return describe_response(resp)

    lines = [f"HTTP {resp.status_code} — {error.get('message', 'erreur sans message')}"]
    fields = [
        ("Type", error.get("type")),
        ("Code", error.get("code")),
        ("Sous-code", error.get("error_subcode")),
        ("Titre utilisateur", error.get("error_user_title")),
        ("Message utilisateur", error.get("error_user_msg")),
        ("fbtrace_id", error.get("fbtrace_id")),
    ]
    lines += [f"{label:<20}: {value}" for label, value in fields if value not in (None, "")]

    code = error.get("error_subcode") or error.get("code")
    hint = IG_ERROR_CODES.get(code) if isinstance(code, int) else None
    if hint:
        lines.append(f"{'Signification':<20}: {hint}")
    lines.append(f"{'Endpoint':<20}: {resp.request.method} {redact(resp.url)}")
    return "\n".join(lines)


def read_caption(path):
    """Lit le texte de caption depuis un fichier."""
    with open(path, encoding="utf-8") as f:
        return f.read().strip()


def parse_yt_caption(caption_text):
    """Extrait le titre (1ère ligne) et la description (reste) pour YouTube."""
    lines = caption_text.split("\n", 1)
    title = lines[0].strip()
    description = lines[1].strip() if len(lines) > 1 else ""
    return title, description


def timestamp_to_ms(ts):
    """Convertit un timestamp en millisecondes.

    Formats acceptés : "5", "5.5", "0:05", "00:00:05"
    """
    if ":" in ts:
        parts = ts.split(":")
        if len(parts) == 3:
            h, m, s = parts
            seconds = int(h) * 3600 + int(m) * 60 + float(s)
        elif len(parts) == 2:
            m, s = parts
            seconds = int(m) * 60 + float(s)
        else:
            raise ValueError(f"Format de timestamp invalide : {ts}")
    else:
        seconds = float(ts)
    return int(seconds * 1000)


def probe_video(video_path):
    """Sonde la vidéo avec ffprobe. Retourne un dict, ou None si ffprobe est absent.

    Sert à détecter localement ce qu'Instagram refuserait (codec, durée, ratio) au lieu
    d'attendre un `status_code=ERROR` cinq minutes après l'upload.
    """
    if not shutil.which("ffprobe"):
        debug("ffprobe absent : contrôle local du média désactivé")
        return None
    cmd = [
        "ffprobe", "-v", "error", "-print_format", "json",
        "-show_entries", "format=duration:stream=codec_type,codec_name,width,height",
        video_path,
    ]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=True)
    except (subprocess.SubprocessError, OSError) as exc:
        err(f"  Avertissement : ffprobe a échoué ({type(exc).__name__} : {exc}), "
            "contrôle local du média ignoré")
        return None

    try:
        data = json.loads(out.stdout)
    except ValueError as exc:
        err(f"  Avertissement : sortie ffprobe illisible ({exc})")
        return None

    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    return {
        "duration": float(data.get("format", {}).get("duration") or 0),
        "codec": video.get("codec_name"),
        "width": video.get("width"),
        "height": video.get("height"),
        "audio_codec": audio.get("codec_name") if audio else None,
    }


def check_reels_constraints(info):
    """Retourne la liste des contraintes Reels violées par la vidéo sondée."""
    problems = []
    if not info:
        return problems
    if info["codec"] and info["codec"] not in ("h264", "hevc"):
        problems.append(
            f"codec vidéo {info['codec']} (Instagram attend H.264, éventuellement HEVC) "
            "→ erreur 2207026 probable"
        )
    if info["audio_codec"] and info["audio_codec"] != "aac":
        problems.append(f"codec audio {info['audio_codec']} (Instagram attend AAC)")
    if info["audio_codec"] is None:
        problems.append("aucune piste audio (les Reels sans audio sont souvent rejetés)")
    if info["duration"] and not 3 <= info["duration"] <= 900:
        problems.append(
            f"durée {info['duration']:.1f}s hors des bornes Reels (3s à 15min)"
        )
    if info["width"] and info["height"]:
        ratio = info["width"] / info["height"]
        if not 0.01 <= ratio <= 10:
            problems.append(f"dimensions aberrantes {info['width']}x{info['height']}")
        elif not 0.5 <= ratio <= 0.5626:
            problems.append(
                f"ratio {ratio:.3f} ({info['width']}x{info['height']}) hors du format "
                "vertical attendu (9:16 = 0.5625) : Instagram recadrera ou refusera"
            )
    return problems


class TempHostError(RuntimeError):
    """Échec d'un hébergeur temporaire (upload ou URL résultante inutilisable)."""


def verify_public_url(url, expected_kind, expected_size=None):
    """Vérifie qu'une URL sert bien le média attendu, publiquement et sans auth.

    Instagram télécharge la vidéo depuis cette URL : si l'hébergeur renvoie une page
    HTML (interstitiel, expiration, quota), le container part en ERROR sans que rien
    ne l'indique côté API. On télécharge donc le début du fichier pour contrôler le
    type MIME, la taille et la signature binaire AVANT d'envoyer l'URL à la plateforme.

    Lève TempHostError avec le détail exact de ce qui a été servi.
    """
    try:
        resp = requests.get(url, stream=True, timeout=60, headers={"Range": "bytes=0-2047"})
    except requests.RequestException as exc:
        raise TempHostError(f"URL injoignable ({type(exc).__name__} : {exc})") from exc

    with resp:
        if resp.status_code not in (200, 206):
            raise TempHostError(
                f"l'URL répond HTTP {resp.status_code} {resp.reason} "
                f"(attendu 200/206)\n{indent(describe_response(resp))}"
            )
        content_type = resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
        length = resp.headers.get("Content-Length")
        head = next(resp.iter_content(2048), b"")

    debug(f"vérification {url} -> {content_type}, {length} octets, redirections : {len(resp.history)}")

    if content_type.startswith("text/") or head[:15].lstrip().lower().startswith((b"<!doctype", b"<html")):
        raise TempHostError(
            f"l'URL sert une page HTML au lieu du média "
            f"(Content-Type: {content_type or 'inconnu'}, {length or '?'} octets).\n"
            f"    Début du contenu : {head[:120]!r}\n"
            f"    L'hébergeur a probablement expiré le fichier ou renvoie un interstitiel ; "
            f"Instagram téléchargerait ce HTML et rejetterait le média."
        )

    kind_ok = {
        "video": lambda ct: ct.startswith("video/") or ct in ("application/octet-stream", "binary/octet-stream"),
        "image": lambda ct: ct.startswith("image/") or ct in ("application/octet-stream", "binary/octet-stream"),
    }[expected_kind]
    if content_type and not kind_ok(content_type):
        raise TempHostError(
            f"type de contenu inattendu : {content_type} (attendu {expected_kind}/*)"
        )

    if expected_kind == "video" and head[4:8] != b"ftyp":
        raise TempHostError(
            f"le contenu servi n'est pas un MP4 valide "
            f"(signature attendue 'ftyp', reçu {head[:12]!r})"
        )

    # Content-Length d'une réponse partielle ne vaut que pour le fragment demandé :
    # on ne compare la taille que sur une réponse complète (200).
    if expected_size and resp.status_code == 200 and length and abs(int(length) - expected_size) > 1024:
        raise TempHostError(
            f"taille servie incohérente : {int(length)} octets contre "
            f"{expected_size} attendus (fichier tronqué ou remplacé)"
        )

    return content_type or "?"


def _post_file(name, url, file_path, *, field, extra=None, attempts=3):
    """POST multipart d'un fichier, avec retry sur les erreurs serveur transitoires.

    Retourne la réponse. Lève TempHostError avec le détail HTTP en cas d'échec.
    """
    for attempt in range(attempts):
        with open(file_path, "rb") as f:
            try:
                resp = requests.post(
                    url,
                    data=extra or {},
                    files={field: (os.path.basename(file_path), f)},
                    timeout=600,
                )
            except requests.RequestException as exc:
                if attempt == attempts - 1:
                    raise TempHostError(f"réseau injoignable — {type(exc).__name__} : {exc}") from exc
                reason = f"{type(exc).__name__} : {exc}"
            else:
                if resp.ok:
                    return resp
                if resp.status_code < 500 or attempt == attempts - 1:
                    raise TempHostError(
                        f"upload refusé\n{indent(describe_response(resp, max_body=400))}"
                    )
                reason = f"HTTP {resp.status_code} {resp.reason}"

        delay = 5 * (attempt + 1)
        err(f"  Hébergeur {name} : {reason}, nouvelle tentative dans {delay}s...")
        time.sleep(delay)

    raise TempHostError("échec après plusieurs tentatives")


def _plain_url_response(name, resp):
    """Valide une réponse dont le corps est censé être l'URL brute du fichier."""
    url = resp.text.strip()
    if not url.startswith("http"):
        raise TempHostError(
            f"réponse inattendue de {name} (HTTP {resp.status_code}, "
            f"{len(resp.content)} octets) : {url[:200]!r}"
        )
    return url


# Fichiers déposés sur PrivaSend pendant ce run, supprimés à la sortie : (base_url, id).
_privasend_uploads = []


def _privasend_config():
    """Retourne (base_url, token) ou lève TempHostError si la configuration manque."""
    base = load_config().get("privasend", {}).get("url", "").rstrip("/")
    token = os.environ.get("PRIVASEND_TOKEN")
    if not base:
        raise TempHostError("url absente de la section [privasend] de config.toml")
    if not token:
        raise TempHostError("variable PRIVASEND_TOKEN non définie (attendue dans ~/.zprofile)")
    return base, token


def _upload_privasend(file_path):
    """Upload sur l'instance PrivaSend (PUT /api/v1/files). Retourne l'URL directe."""
    base, token = _privasend_config()
    ext = os.path.splitext(file_path)[1].lower()
    content_type = PRIVASEND_TYPES.get(ext)
    if not content_type:
        raise TempHostError(f"type de fichier non accepté par PrivaSend : {ext or '(sans extension)'}")

    with open(file_path, "rb") as f:
        try:
            resp = requests.put(
                f"{base}/api/v1/files",
                params={"name": os.path.basename(file_path), "ttl": PRIVASEND_TTL},
                data=f,
                headers={"Authorization": f"Bearer {token}", "Content-Type": content_type},
                timeout=600,
            )
        except requests.RequestException as exc:
            raise TempHostError(f"réseau injoignable — {type(exc).__name__} : {exc}") from exc

    if resp.status_code != 201:
        raise TempHostError(f"upload refusé\n{indent(describe_response(resp, max_body=400))}")
    try:
        data = resp.json()
        file_id, url = data["id"], data["url"]
    except (ValueError, KeyError, TypeError) as exc:
        raise TempHostError(
            f"réponse inattendue (HTTP 201) : {resp.text[:200]!r}"
        ) from exc

    if not _privasend_uploads:
        atexit.register(delete_privasend_uploads)
    _privasend_uploads.append((base, file_id))
    debug(f"privasend : id={file_id}, expire {data.get('expiresAt', '?')}")
    return url


def delete_privasend_uploads():
    """Supprime les fichiers déposés sur PrivaSend pendant ce run (appelé à la sortie)."""
    token = os.environ.get("PRIVASEND_TOKEN")
    while _privasend_uploads:
        base, file_id = _privasend_uploads.pop()
        try:
            resp = requests.delete(
                f"{base}/api/v1/files/{file_id}",
                headers={"Authorization": f"Bearer {token}"},
                timeout=30,
            )
        except requests.RequestException as exc:
            err(f"  Avertissement : fichier PrivaSend {file_id} non supprimé "
                f"({type(exc).__name__} : {exc}), il expirera après {PRIVASEND_TTL}")
            continue
        if resp.status_code in (204, 404):
            debug(f"privasend : fichier {file_id} supprimé (HTTP {resp.status_code})")
        else:
            err(f"  Avertissement : fichier PrivaSend {file_id} non supprimé, "
                f"il expirera après {PRIVASEND_TTL}")
            err(indent(describe_response(resp, max_body=400)))


def _upload_litterbox(file_path):
    """Upload sur litterbox (catbox, rétention 72 h). Retourne l'URL directe."""
    resp = _post_file(
        "litterbox", LITTERBOX_URL, file_path,
        field="fileToUpload",
        extra={"reqtype": "fileupload", "time": TEMP_HOST_RETENTION},
    )
    return _plain_url_response("litterbox", resp)


def _upload_uguu(file_path):
    """Upload sur uguu.se (rétention 3 h). Retourne l'URL directe."""
    resp = _post_file("uguu", UGUU_URL, file_path, field="files[]")
    return _plain_url_response("uguu", resp)


def _upload_catbox(file_path):
    """Upload sur catbox.moe. ATTENTION : hébergement permanent, pas temporaire."""
    resp = _post_file(
        "catbox", CATBOX_URL, file_path,
        field="fileToUpload",
        extra={"reqtype": "fileupload"},
    )
    url = _plain_url_response("catbox", resp)
    err(f"  Attention : catbox héberge le fichier de façon PERMANENTE ({url})")
    return url


# Hébergeurs essayés dans l'ordre (fallback si l'un est en panne ou sert une URL morte).
# max_mb : limite annoncée par l'hébergeur ; on saute ceux qui ne peuvent pas prendre le fichier.
TEMP_HOSTS = [
    ("privasend", _upload_privasend, 1000),
    ("litterbox", _upload_litterbox, 1000),
    ("uguu", _upload_uguu, 128),
    ("catbox", _upload_catbox, 200),
]


def upload_temp(file_path, kind="video"):
    """Upload un fichier sur un hébergement temporaire, retourne l'URL publique vérifiée.

    Essaie chaque hébergeur de TEMP_HOSTS à tour de rôle : si le premier échoue
    (panne, timeout, réponse invalide) OU si l'URL produite ne sert pas réellement
    le média (page HTML, fichier expiré), on bascule sur le suivant.
    """
    size_bytes = os.path.getsize(file_path)
    file_size = size_bytes / (1024 * 1024)
    if file_size > TEMP_MAX_SIZE_MB:
        err(
            f"Erreur : fichier trop volumineux ({file_size:.0f} Mo, "
            f"max {TEMP_MAX_SIZE_MB} Mo)"
        )
        sys.exit(1)

    errors = []
    for name, uploader, max_mb in TEMP_HOSTS:
        if file_size > max_mb:
            detail = f"fichier trop gros pour cet hébergeur ({file_size:.0f} Mo > {max_mb} Mo)"
            errors.append((name, detail))
            err(f"  Hébergeur {name} ignoré : {detail}")
            continue

        try:
            url = uploader(file_path)
        except Exception as exc:  # noqa: BLE001 - on veut basculer quel que soit l'échec
            detail = f"{type(exc).__name__} : {exc}"
            errors.append((name, detail))
            err(f"  Hébergeur {name} indisponible :")
            err(indent(detail, "    "))
            debug(traceback.format_exc())
            continue

        try:
            content_type = verify_public_url(url, kind, expected_size=size_bytes)
        except TempHostError as exc:
            detail = f"URL {url} inutilisable — {exc}"
            errors.append((name, detail))
            err(f"  Hébergeur {name} rejeté :")
            err(indent(detail, "    "))
            continue

        debug(f"hébergeur {name} validé : {url} ({content_type})")
        return url

    raise RuntimeError(
        "Aucun hébergeur temporaire n'a fourni une URL exploitable :\n"
        + "\n".join(f"  - {name} : {detail}" for name, detail in errors)
        + "\n  Vérifie ta connexion, ou ajoute un hébergeur dans TEMP_HOSTS."
    )


# --- Instagram ---

IG_MAX_RETRIES = 3
IG_RETRY_BACKOFF = [5, 15, 30]  # seconds between attempts
# A container ending in ERROR cannot be reused: recreate it. Measured failure rate on a
# valid media/URL is around 50%, so 4 attempts bring the odds of success above 90%.
IG_CONTAINER_ATTEMPTS = 4
# Backoff before recreating a failed container. Kept long on purpose: a container ending
# in ERROR often coincides with Meta throttling the app, which needs time to clear.
IG_CONTAINER_BACKOFF = [30, 60, 120]
# Rate-limit errors (code 4) are transitory, unlike other 4xx: they get their own retry.
IG_RATE_LIMIT_CODES = {4, 17, 32, 613}
IG_RATE_LIMIT_BACKOFF = [60, 180]

# Dernier état de quota renvoyé par l'API, pour l'inclure dans les diagnostics.
LAST_IG_USAGE = {}

# Codes d'erreur de publication Meta (error.code / error_subcode et status Container).
# Source : docs Meta "Content Publishing - Error Codes".
IG_ERROR_CODES = {
    2207001: "Erreur serveur Instagram, réessayer plus tard",
    2207003: "Timeout au téléchargement du média depuis l'URL fournie",
    2207004: "Image trop volumineuse (max 8 Mo)",
    2207005: "Format d'image non supporté (JPEG requis)",
    2207006: "Média introuvable à l'URL fournie, ou accès refusé",
    2207008: "Container expiré ou inexistant (validité 24 h)",
    2207009: "Ratio d'image invalide (doit être entre 4:5 et 1.91:1)",
    2207010: "Caption trop longue (max 2200 caractères)",
    2207020: "Média expiré : recréer le container",
    2207023: "Type de média inconnu",
    2207026: "Format vidéo non supporté (MP4/MOV, H.264 + AAC requis) — "
             "vérifie aussi que l'URL sert bien la vidéo et non une page HTML",
    2207027: "Média pas encore prêt à la publication",
    2207028: "Carrousel invalide (2 à 10 éléments requis)",
    2207032: "Échec de création du container côté Instagram",
    2207035: "Tags produits invalides",
    2207036: "Tags produits : permissions insuffisantes",
    2207037: "Tags produits : coordonnées invalides",
    2207040: "Trop de mentions (@) dans la caption",
    2207050: "Compte Instagram restreint ou inactif",
    2207051: "Publication bloquée : activité considérée comme spam",
    2207052: "URI du média inaccessible pour Instagram (URL privée, expirée ou 4xx)",
    2207053: "Erreur inconnue au téléchargement de la vidéo",
    2207057: "thumb_offset hors de la durée de la vidéo",
    190: "Token d'accès invalide ou expiré — relance `python instagram_auth.py`",
    10: "Permission manquante sur l'app (instagram_business_content_publish)",
    100: "Paramètre invalide ou champ inexistant dans la requête",
    4: "Quota d'appels API dépassé",
}


def _is_rate_limited(resp):
    """Vrai si la réponse est un throttle Meta (transitoire), pas un refus définitif."""
    if resp.status_code not in (400, 403, 429):
        return False
    try:
        error = resp.json().get("error", {})
    except ValueError:
        return resp.status_code == 429
    return error.get("code") in IG_RATE_LIMIT_CODES


def record_ig_usage(resp):
    """Mémorise les en-têtes de quota Meta et alerte quand on approche du plafond.

    Meta renvoie l'usage courant dans `x-app-usage` / `x-business-use-case-usage`.
    Un dépassement se traduit ensuite par un 403 code 4, et — observé sur ce compte —
    par des containers qui finissent en ERROR sans explication : ces compteurs sont donc
    la seule alerte précoce disponible.
    """
    for header in ("x-app-usage", "x-business-use-case-usage", "x-ad-account-usage"):
        raw = resp.headers.get(header)
        if not raw:
            continue
        try:
            value = json.loads(raw)
        except ValueError:
            value = raw
        LAST_IG_USAGE[header] = value
        debug(f"{header}: {raw}")

        # Les pourcentages sont imbriqués différemment selon l'en-tête : on ratisse.
        percents = [v for v in re.findall(r"\d+", raw)] if isinstance(value, str) else []
        if isinstance(value, dict):
            percents = [str(v) for v in value.values() if isinstance(v, (int, float))]
        elif isinstance(value, list):
            percents = [
                str(v) for entry in value for v in (entry or {}).values()
                if isinstance(v, (int, float))
            ]
        high = [int(v) for v in percents if v.isdigit() and int(v) >= 75]
        if high:
            err(
                f"  Attention : quota API Instagram à {max(high)}% ({header}) — "
                "au-delà, Meta renvoie des erreurs 403 et des containers en ERROR."
            )


def ig_usage_report(token, account_id=None):
    """Rapport de quota : plafond de publication 24 h + derniers en-têtes d'usage."""
    lines = []
    if account_id:
        try:
            resp = _ig_request(
                "GET",
                f"{INSTAGRAM_API}/{account_id}/content_publishing_limit",
                retry=False,
                params={"fields": "config,quota_usage", "access_token": token},
            )
            entries = resp.json().get("data") or [{}]
            config = entries[0].get("config", {})
            used = entries[0].get("quota_usage")
            total = config.get("quota_total")
            window = config.get("quota_duration")
            lines.append(
                f"Quota publication : {used}/{total} sur "
                f"{(window or 0) // 3600} h"
                + ("  ← PLAFOND ATTEINT" if used is not None and used == total else "")
            )
        except InstagramError as exc:
            lines.append(f"Quota publication : indisponible ({exc.summary})")

    if LAST_IG_USAGE:
        for header, value in LAST_IG_USAGE.items():
            lines.append(f"{header} : {json.dumps(value, ensure_ascii=False)}")
    else:
        lines.append("Aucun en-tête de quota reçu de l'API.")
    return "\n".join(lines)


class InstagramError(RuntimeError):
    """Erreur Instagram porteuse du détail complet renvoyé par l'API."""

    def __init__(self, summary, detail=None):
        self.summary = summary
        self.detail = detail
        super().__init__(summary if not detail else f"{summary}\n{indent(detail)}")


def _ig_request(method, url, *, retry=True, **kwargs):
    """Effectue une requête vers l'API Instagram avec retry sur les erreurs serveur.

    Les 5xx (et erreurs réseau) sont réessayés avec backoff : un 500 corps vide de
    graph.instagram.com est généralement un incident transitoire côté Meta.
    Les 4xx (token, requête invalide) ne sont PAS réessayés — ils ne se résoudront pas seuls.

    Toute erreur définitive est levée en InstagramError contenant l'intégralité de la
    réponse Meta (message, code, sous-code, fbtrace_id), pas un HTTPError générique.
    """
    kwargs.setdefault("timeout", 30)
    debug(f"{method} {url}")
    rate_limited = 0
    for attempt in range(IG_MAX_RETRIES):
        last = attempt == IG_MAX_RETRIES - 1
        try:
            resp = requests.request(method, url, **kwargs)
        except requests.RequestException as exc:
            if not retry or last:
                raise InstagramError(
                    f"échec réseau vers l'API Instagram ({type(exc).__name__})",
                    f"{exc}\nEndpoint : {method} {url}",
                ) from exc
            reason = f"{type(exc).__name__} : {exc}"
        else:
            debug(f"-> HTTP {resp.status_code} ({len(resp.content)} octets)")
            record_ig_usage(resp)
            if resp.ok:
                return resp

            # Un rate limit (code 4 & co) est transitoire : on attend plus longtemps
            # et on réessaie, contrairement aux autres 4xx qui ne se résoudront pas.
            if _is_rate_limited(resp) and retry and rate_limited < len(IG_RATE_LIMIT_BACKOFF):
                delay = IG_RATE_LIMIT_BACKOFF[rate_limited]
                rate_limited += 1
                err(
                    f"  Instagram : quota d'appels API dépassé, pause de {delay}s "
                    f"avant nouvelle tentative ({rate_limited}/{len(IG_RATE_LIMIT_BACKOFF)})..."
                )
                debug(format_meta_error(resp))
                time.sleep(delay)
                continue

            # Autres 4xx : erreur définitive, on ne réessaie pas.
            if resp.status_code < 500 or not retry or last:
                raise InstagramError(
                    f"appel API refusé (HTTP {resp.status_code})",
                    format_meta_error(resp),
                )
            reason = f"HTTP {resp.status_code} {resp.reason} — {redact(resp.text[:300]) or 'corps vide'}"

        delay = IG_RETRY_BACKOFF[min(attempt, len(IG_RETRY_BACKOFF) - 1)]
        err(
            f"  Instagram : erreur serveur ({reason}), nouvelle tentative "
            f"dans {delay}s ({attempt + 2}/{IG_MAX_RETRIES})..."
        )
        time.sleep(delay)

    # Ne devrait jamais être atteint : la dernière itération lève toujours.
    raise InstagramError("échec après plusieurs tentatives")


# Champs de container tentés dans l'ordre : Graph rejette la requête entière si un
# champ n'existe pas (#100), on dégrade donc jusqu'à obtenir une réponse.
IG_CONTAINER_FIELDS = [
    "id,status,status_code,video_status",
    "id,status,status_code",
    "id,status_code",
    "id",
]


def ig_container_details(container_id, token):
    """Récupère le maximum d'informations disponibles sur un container.

    Retourne (dict des données, liste des champs refusés par l'API).
    """
    rejected = []
    for fields in IG_CONTAINER_FIELDS:
        try:
            resp = _ig_request(
                "GET",
                f"{INSTAGRAM_API}/{container_id}",
                retry=False,
                params={"fields": fields, "access_token": token},
            )
        except InstagramError as exc:
            rejected.append(fields)
            debug(f"champs '{fields}' refusés : {exc.summary}")
            continue
        return resp.json(), rejected
    return {}, rejected


def ig_create_container(account_id, token, video_url, caption, thumb_offset=None, cover_url=None):
    """Crée un container média Instagram."""
    data = {
        "media_type": "REELS",
        "video_url": video_url,
        "caption": caption,
        "access_token": token,
    }
    if thumb_offset is not None:
        data["thumb_offset"] = thumb_offset
    if cover_url:
        data["cover_url"] = cover_url

    resp = _ig_request("POST", f"{INSTAGRAM_API}/{account_id}/media", data=data)
    payload = resp.json()
    container_id = payload.get("id")
    if not container_id:
        raise InstagramError(
            "l'API n'a retourné aucun id de container",
            f"Réponse : {json.dumps(payload, ensure_ascii=False)}",
        )
    return container_id


def ig_diagnose_container(container_id, token, video_url, account_id=None):
    """Construit un rapport de diagnostic complet pour un container en échec."""
    data, rejected = ig_container_details(container_id, token)
    lines = [f"Container   : {container_id}"]
    if data:
        lines.append(f"Réponse API : {json.dumps(data, ensure_ascii=False, indent=2)}")
    else:
        lines.append("Réponse API : aucune information exploitable retournée")
    if rejected:
        lines.append(f"Champs non supportés par l'API : {', '.join(rejected)}")

    # `status` contient parfois "Error: <code> ..." : on en extrait le code documenté.
    raw = " ".join(str(v) for v in data.values())
    for code in {int(m) for m in re.findall(r"\b(2207\d{3}|\b19\d)\b", raw)}:
        if code in IG_ERROR_CODES:
            lines.append(f"Code {code} : {IG_ERROR_CODES[code]}")

    if video_url:
        lines.append(f"URL source  : {video_url}")
        try:
            content_type = verify_public_url(video_url, "video")
        except TempHostError as exc:
            lines.append(f"URL source INVALIDE au moment du diagnostic : {exc}")
        else:
            lines.append(
                f"URL source toujours valide et téléchargeable ({content_type}), "
                "l'hébergement est donc hors de cause.\n"
                "Meta ne fournit aucun détail sur ce type d'ERROR. Mesuré sur ce compte : "
                "un même média à la même URL alterne ERROR et FINISHED d'un essai à l'autre "
                "(~50 % d'échec), sans lien avec la caption ni thumb_offset. "
                "Si toutes les tentatives échouent, réessaie plus tard ; en cas d'échec "
                "persistant, vérifie le statut du compte "
                "(instagram.com/accounts/account_status/)."
            )

    lines.append(indent(ig_usage_report(token, account_id), "").strip() or "")
    return "\n".join(line for line in lines if line)


def ig_wait_for_ready(container_id, token, video_url=None, account_id=None, timeout=300, interval=5):
    """Attend que le container Instagram soit prêt.

    Lève InstagramError avec un diagnostic complet en cas d'échec ou de timeout :
    `status_code` seul ("ERROR") ne dit rien d'exploitable.
    """
    elapsed = 0
    last_data = {}
    while elapsed < timeout:
        resp = _ig_request(
            "GET",
            f"{INSTAGRAM_API}/{container_id}",
            params={"fields": "status_code,status", "access_token": token},
        )
        last_data = resp.json()
        status = last_data.get("status_code")

        if status == "FINISHED":
            return True
        if status in ("ERROR", "EXPIRED"):
            raise InstagramError(
                f"le traitement du média a échoué (status_code={status})",
                ig_diagnose_container(container_id, token, video_url, account_id),
            )

        log(f"  Instagram : {status}... ({elapsed}s)")
        time.sleep(interval)
        elapsed += interval

    raise InstagramError(
        f"timeout après {timeout}s d'attente "
        f"(dernier statut : {last_data.get('status_code', 'inconnu')})",
        ig_diagnose_container(container_id, token, video_url),
    )


def ig_publish(account_id, container_id, token):
    """Publie le média sur Instagram."""
    resp = _ig_request(
        "POST",
        f"{INSTAGRAM_API}/{account_id}/media_publish",
        data={"creation_id": container_id, "access_token": token},
    )
    return resp.json()


def publish_instagram(account_id, token, video_url, caption, thumb_offset=None, cover_url=None):
    """Flux complet de publication Instagram.

    Un container qui finit en ERROR est définitivement perdu : il faut en recréer un.
    Ce `status_code=ERROR` est largement intermittent côté Meta (mesuré ~50 % d'échec
    sur un média et une URL par ailleurs valides), donc on recrée le container jusqu'à
    IG_CONTAINER_ATTEMPTS fois avant de déclarer l'échec.
    """
    log("\n[Instagram]")
    debug(f"compte {account_id}, vidéo {video_url}, thumb_offset={thumb_offset}, cover={cover_url}")

    for attempt in range(1, IG_CONTAINER_ATTEMPTS + 1):
        log(f"  Création du container ({attempt}/{IG_CONTAINER_ATTEMPTS})...")
        container_id = ig_create_container(
            account_id, token, video_url, caption,
            thumb_offset=thumb_offset, cover_url=cover_url,
        )
        log(f"  Container : {container_id}")

        log("  Traitement...")
        try:
            ig_wait_for_ready(container_id, token, video_url=video_url, account_id=account_id)
        except InstagramError as exc:
            if attempt == IG_CONTAINER_ATTEMPTS:
                raise InstagramError(
                    f"{exc.summary} — {IG_CONTAINER_ATTEMPTS} tentatives infructueuses",
                    exc.detail,
                ) from exc
            delay = IG_CONTAINER_BACKOFF[min(attempt - 1, len(IG_CONTAINER_BACKOFF) - 1)]
            err(
                f"  Instagram : {exc.summary}. Cet échec est fréquemment transitoire "
                f"(throttling côté Meta) : nouveau container dans {delay}s..."
            )
            debug(exc.detail or "")
            time.sleep(delay)
            continue

        log("  Publication...")
        result = ig_publish(account_id, container_id, token)
        log(f"  OK ! ID : {result.get('id')}")
        if attempt > 1:
            log(f"  (réussi à la {attempt}e tentative)")
        return True

    # Inatteignable : la dernière tentative publie ou lève.
    raise InstagramError("échec inattendu du flux de publication")


# --- TikTok ---


class TikTokError(RuntimeError):
    """Erreur TikTok porteuse du détail complet renvoyé par l'API."""

    def __init__(self, summary, detail=None):
        self.summary = summary
        self.detail = detail
        super().__init__(summary if not detail else f"{summary}\n{indent(detail)}")


def _tt_request(method, url, token, **kwargs):
    """Requête vers l'API TikTok, avec remontée intégrale des erreurs."""
    kwargs.setdefault("timeout", 30)
    headers = kwargs.pop("headers", {})
    headers.setdefault("Authorization", f"Bearer {token}")
    headers.setdefault("Content-Type", "application/json")
    debug(f"{method} {url}")
    try:
        resp = requests.request(method, url, headers=headers, **kwargs)
    except requests.RequestException as exc:
        raise TikTokError(
            f"échec réseau vers l'API TikTok ({type(exc).__name__})",
            f"{exc}\nEndpoint : {method} {url}",
        ) from exc

    debug(f"-> HTTP {resp.status_code} ({len(resp.content)} octets)")
    if not resp.ok:
        raise TikTokError(
            f"appel API refusé (HTTP {resp.status_code})", describe_response(resp)
        )
    return resp


def tt_init_upload(token, caption, video_size, thumb_offset=None):
    """Initialise l'upload vidéo sur TikTok."""
    post_info = {
        "title": caption,
        "privacy_level": "SELF_ONLY",
    }
    if thumb_offset is not None:
        post_info["video_cover_timestamp_ms"] = thumb_offset

    data = {
        "post_info": post_info,
        "source_info": {
            "source": "FILE_UPLOAD",
            "video_size": video_size,
            "chunk_size": video_size,
            "total_chunk_count": 1,
        },
    }

    resp = _tt_request(
        "POST", f"{TIKTOK_API}/post/publish/video/init/", token, json=data
    )
    result = resp.json()
    error = result.get("error", {})
    if error.get("code") not in ("ok", None):
        raise TikTokError(
            f"initialisation refusée : {error.get('code')}",
            f"Message   : {error.get('message')}\n"
            f"log_id    : {error.get('log_id')}\n"
            f"Requête   : video_size={video_size}, thumb_offset={thumb_offset}",
        )
    payload = result.get("data") or {}
    if not payload.get("publish_id") or not payload.get("upload_url"):
        raise TikTokError(
            "réponse d'initialisation incomplète",
            json.dumps(result, ensure_ascii=False, indent=2),
        )
    return payload["publish_id"], payload["upload_url"]


def tt_upload_video(upload_url, video_path, video_size):
    """Upload la vidéo sur TikTok."""
    with open(video_path, "rb") as f:
        try:
            resp = requests.put(
                upload_url,
                headers={
                    "Content-Range": f"bytes 0-{video_size - 1}/{video_size}",
                    "Content-Type": "video/mp4",
                },
                data=f,
                timeout=600,
            )
        except requests.RequestException as exc:
            raise TikTokError(
                f"échec réseau pendant l'upload ({type(exc).__name__})", str(exc)
            ) from exc
    if not resp.ok:
        raise TikTokError(
            f"upload de la vidéo refusé (HTTP {resp.status_code})", describe_response(resp)
        )


def tt_wait_for_publish(token, publish_id, timeout=300, interval=5):
    """Attend que la vidéo TikTok soit publiée.

    Lève TikTokError avec la réponse complète en cas d'échec ou de timeout.
    """
    elapsed = 0
    data = {}
    while elapsed < timeout:
        resp = _tt_request(
            "POST",
            f"{TIKTOK_API}/post/publish/status/fetch/",
            token,
            json={"publish_id": publish_id},
        )
        data = resp.json()
        status = (data.get("data") or {}).get("status")

        if status == "PUBLISH_COMPLETE":
            return True
        if status in ("FAILED", "PUBLISH_FAILED"):
            payload = data.get("data") or {}
            raise TikTokError(
                f"la publication a échoué : {payload.get('fail_reason', 'raison non fournie')}",
                f"publish_id : {publish_id}\n"
                f"Réponse    : {json.dumps(data, ensure_ascii=False, indent=2)}",
            )

        log(f"  TikTok : {status}... ({elapsed}s)")
        time.sleep(interval)
        elapsed += interval

    raise TikTokError(
        f"timeout après {timeout}s d'attente",
        f"publish_id : {publish_id}\n"
        f"Dernière réponse : {json.dumps(data, ensure_ascii=False, indent=2)}",
    )


def publish_tiktok(token, video_path, caption, thumb_offset=None):
    """Flux complet de publication TikTok."""
    log("\n[TikTok]")
    video_size = os.path.getsize(video_path)

    log("  Initialisation...")
    publish_id, upload_url = tt_init_upload(token, caption, video_size, thumb_offset)
    log(f"  Publish ID : {publish_id}")

    size_mb = video_size / (1024 * 1024)
    log(f"  Upload ({size_mb:.1f} Mo)...")
    tt_upload_video(upload_url, video_path, video_size)

    log("  Traitement...")
    tt_wait_for_publish(token, publish_id)

    log(f"  OK ! Publish ID : {publish_id}")
    return True


# --- YouTube ---


class YouTubeError(RuntimeError):
    """Erreur YouTube porteuse du détail complet renvoyé par l'API."""

    def __init__(self, summary, detail=None):
        self.summary = summary
        self.detail = detail
        super().__init__(summary if not detail else f"{summary}\n{indent(detail)}")


def format_google_error(exc):
    """Extrait le détail exploitable d'une googleapiclient.errors.HttpError."""
    status = getattr(getattr(exc, "resp", None), "status", "?")
    raw = getattr(exc, "content", b"") or b""
    try:
        payload = json.loads(raw)
    except (ValueError, TypeError):
        return f"HTTP {status}\nCorps : {raw[:1000]!r}"

    error = payload.get("error", {})
    lines = [f"HTTP {status} — {error.get('message', 'erreur sans message')}"]
    for item in error.get("errors", []):
        lines.append(
            f"  reason={item.get('reason')} domain={item.get('domain')} "
            f"message={item.get('message')}"
        )
    if error.get("status"):
        lines.append(f"Statut : {error['status']}")
    return "\n".join(lines)


def yt_get_credentials(token_path):
    """Charge et rafraîchit les credentials YouTube depuis le token stocké du profil."""
    try:
        from google.oauth2.credentials import Credentials
        from google.auth.transport.requests import Request
    except ImportError as exc:
        raise YouTubeError(
            "dépendance google-auth manquante",
            f"{exc}\nLance : uv pip install -r requirements.txt",
        ) from exc

    if not os.path.isfile(token_path):
        raise YouTubeError(
            "aucun token YouTube stocké",
            f"Fichier attendu : {token_path}\nLance : python youtube_auth.py",
        )

    try:
        creds = Credentials.from_authorized_user_file(token_path, YOUTUBE_SCOPES)
    except (ValueError, KeyError) as exc:
        raise YouTubeError(
            f"token YouTube illisible ({token_path})",
            f"{type(exc).__name__} : {exc}\nSupprime le fichier et relance : python youtube_auth.py",
        ) from exc

    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except Exception as exc:  # noqa: BLE001 - toute panne de refresh doit être explicite
            raise YouTubeError(
                "échec du renouvellement du token YouTube",
                f"{type(exc).__name__} : {exc}\nRelance : python youtube_auth.py",
            ) from exc
        with open(token_path, "w") as f:
            f.write(creds.to_json())

    if not creds or not creds.valid:
        raise YouTubeError(
            "credentials YouTube invalides après chargement",
            f"expired={getattr(creds, 'expired', '?')}, "
            f"refresh_token={'oui' if getattr(creds, 'refresh_token', None) else 'non'}\n"
            "Relance : python youtube_auth.py",
        )
    return creds


def publish_youtube(video_path, title, description, token_path, privacy="private"):
    """Flux complet de publication YouTube."""
    try:
        from googleapiclient.discovery import build
        from googleapiclient.errors import HttpError
        from googleapiclient.http import MediaFileUpload
    except ImportError as exc:
        raise YouTubeError(
            "dépendance google-api-python-client manquante",
            f"{exc}\nLance : uv pip install -r requirements.txt",
        ) from exc

    log("\n[YouTube]")
    creds = yt_get_credentials(token_path)

    youtube = build("youtube", "v3", credentials=creds)
    body = {
        "snippet": {
            "title": title,
            "description": description,
            "categoryId": "10",  # Catégorie Musique
        },
        "status": {
            "privacyStatus": privacy,
        },
    }

    size_mb = os.path.getsize(video_path) / (1024 * 1024)
    log(f"  Upload ({size_mb:.1f} Mo)...")
    media = MediaFileUpload(video_path, mimetype="video/mp4", resumable=True)
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)

    response = None
    while response is None:
        try:
            status, response = request.next_chunk()
        except HttpError as exc:
            raise YouTubeError(
                "l'API YouTube a refusé l'upload", format_google_error(exc)
            ) from exc
        if status:
            log(f"  YouTube : {int(status.progress() * 100)}%...")

    video_id = response.get("id")
    if not video_id:
        raise YouTubeError(
            "réponse YouTube sans id de vidéo",
            json.dumps(response, ensure_ascii=False, indent=2),
        )
    log(f"  OK ! Video ID : {video_id}")
    return True


# --- Commun ---


def resolve_path(path, media_dir):
    """Résout un chemin : absolu tel quel, relatif cherché dans media_dir puis cwd."""
    if os.path.isabs(path):
        return path
    if media_dir:
        candidate = os.path.join(media_dir, path)
        if os.path.exists(candidate):
            return candidate
    return path


def list_available_media(media_dir):
    """Liste les médias publiables (paires .mp4 + .txt) dans media_dir."""
    if not os.path.isdir(media_dir):
        print(f"Erreur : répertoire introuvable : {media_dir}", file=sys.stderr)
        sys.exit(1)

    videos = {os.path.splitext(f)[0] for f in os.listdir(media_dir) if f.endswith(".mp4")}
    texts = {os.path.splitext(f)[0] for f in os.listdir(media_dir) if f.endswith(".txt")}
    available = sorted(videos & texts)

    if not available:
        print(f"Aucun média publiable dans {media_dir}", file=sys.stderr)
        print("(il faut un .mp4 ET un .txt avec le même nom)", file=sys.stderr)
        sys.exit(1)

    return available


def prompt_media_choice(available):
    """Affiche la liste et demande à l'utilisateur de choisir."""
    print("Médias disponibles :\n")
    for i, name in enumerate(available, 1):
        print(f"  {i}. {name}")
    print("\n  0. Quitter\n")

    while True:
        try:
            choice = input("Choix (numéro, ou Entrée pour un aléatoire) : ").strip()
            if not choice:
                name = random.choice(available)
                print(f"Choix aléatoire : {name}")
                return name
            num = int(choice)
            if num == 0:
                print("Abandon, rien n'a été publié.")
                sys.exit(0)
            idx = num - 1
            if 0 <= idx < len(available):
                return available[idx]
        except (ValueError, EOFError):
            pass
        print(f"Choix invalide, entre 0 et {len(available)}")


def main():
    parser = argparse.ArgumentParser(
        description="Publie une vidéo sur Instagram et/ou TikTok"
    )
    parser.add_argument(
        "--profile",
        help="Profil de publication défini dans config.toml (défaut : default_profile)",
    )
    parser.add_argument("--video", help="Chemin vers le fichier vidéo")
    parser.add_argument("--texte", help="Chemin vers le fichier texte (caption)")

    thumb = parser.add_mutually_exclusive_group()
    thumb.add_argument(
        "--thumbnail", help="Image de couverture (fichier local ou URL)"
    )
    thumb.add_argument(
        "--thumbnail-at",
        help="Timestamp pour la couverture (ex: 5, 0:05, 00:00:05)",
    )
    parser.add_argument(
        "--platform", choices=["ig", "tt", "yt", "all"], default="all",
        help="Plateforme cible : ig (Instagram), tt (TikTok), yt (YouTube), all (toutes)",
    )
    parser.add_argument(
        "--yt-privacy", choices=["private", "unlisted", "public"], default="private",
        help="Visibilité YouTube (défaut : private)",
    )
    parser.add_argument(
        "--auto", action="store_true",
        help="Publie un média aléatoire de media_dir sans demander (comme Entrée dans le menu)",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Simule la publication sans poster",
    )
    parser.add_argument(
        "--verbose", "-v", action="store_true",
        help="Affiche la trace détaillée des appels API (diagnostic)",
    )

    args = parser.parse_args()

    global VERBOSE  # noqa: PLW0603 - flag de diagnostic global au processus
    VERBOSE = args.verbose

    # Profil : dossiers et identifiants des comptes à utiliser.
    try:
        profile = load_profile(args.profile)
    except ProfileError as exc:
        err(f"Erreur : {exc}")
        sys.exit(1)
    profile_name = profile["name"]
    media_dir = profile.get("media_dir")
    if args.thumbnail_at is None:
        args.thumbnail_at = profile.get("thumbnail_at")

    # Instagram visé sans ID de compte : échec explicite plutôt que de l'ignorer
    # ou de publier sur un autre compte.
    ig_id_env = profile["instagram_account_id_env"]
    ig_account_id = os.environ.get(ig_id_env)
    if args.platform in ("ig", "all") and not ig_account_id:
        err(
            f"Erreur : profil {profile_name!r} : variable d'environnement {ig_id_env} "
            "non définie (ID du compte Instagram).\n"
            f"  Définis-la dans .envrc, ou choisis une autre plateforme avec --platform."
        )
        sys.exit(1)

    if args.auto and (args.video or args.texte):
        parser.error("--auto est incompatible avec --video et --texte")

    # Mode interactif (ou aléatoire avec --auto) si --video et --texte ne sont pas fournis
    if not args.video and not args.texte:
        if not media_dir:
            parser.error("--video et --texte requis (ou configurer media_dir dans config.toml)")
        available = list_available_media(media_dir)
        if args.auto:
            chosen = random.choice(available)
            print(f"Choix aléatoire : {chosen}")
        else:
            chosen = prompt_media_choice(available)
        args.video = os.path.join(media_dir, f"{chosen}.mp4")
        args.texte = os.path.join(media_dir, f"{chosen}.txt")
    elif not args.video or not args.texte:
        parser.error("--video et --texte doivent être fournis ensemble")

    # Résolution des chemins via media_dir
    args.video = resolve_path(args.video, media_dir)
    args.texte = resolve_path(args.texte, media_dir)
    if args.thumbnail and not args.thumbnail.startswith(("http://", "https://")):
        args.thumbnail = resolve_path(args.thumbnail, media_dir)

    # Validation des fichiers
    if not os.path.isfile(args.video):
        parser.error(f"Vidéo introuvable : {args.video}")
    if not os.path.isfile(args.texte):
        parser.error(f"Fichier texte introuvable : {args.texte}")

    # Plateformes disponibles
    ig_token = None
    if args.platform in ("ig", "all"):
        try:
            ig_token = get_instagram_token(profile["instagram_token_file"], ig_account_id)
        except RuntimeError as exc:
            err(f"Erreur : profil {profile_name!r} : token Instagram indisponible : {exc}")
            sys.exit(1)
    tt_token = os.environ.get(profile["tiktok_token_env"])
    yt_token_path = profile["youtube_token_file"]

    has_ig = bool(ig_account_id and ig_token) and args.platform in ("ig", "all")
    has_tt = bool(tt_token) and args.platform in ("tt", "all")
    has_yt = os.path.isfile(yt_token_path) and args.platform in ("yt", "all")

    # Read-only token check, in dry run and real run alike: a token revoked since it
    # was saved must stop the run before any upload or publication.
    ig_account = None
    if has_ig:
        try:
            ig_account = fetch_instagram_account(ig_token)
        except RuntimeError as exc:
            err(f"Erreur : profil {profile_name!r} : {exc}")
            err(f"  Renouvelle le token : python instagram_auth.py --profile {profile_name}")
            err("Aucune publication effectuée.")
            sys.exit(1)
        if str(ig_account.get("user_id")) != str(ig_account_id):
            err(
                f"Erreur : profil {profile_name!r} : le token Instagram appartient au compte "
                f"@{ig_account.get('username', '?')} (user_id {ig_account.get('user_id')}), "
                f"pas à {ig_id_env}={ig_account_id}."
            )
            err("Aucune publication effectuée.")
            sys.exit(1)

    if not args.dry_run and not has_ig and not has_tt and not has_yt:
        print("Erreur : aucune plateforme configurée ou sélectionnée", file=sys.stderr)
        sys.exit(1)

    platforms = []
    if has_ig:
        platforms.append("Instagram")
    if has_tt:
        platforms.append("TikTok")
    if has_yt:
        platforms.append("YouTube")

    caption = read_caption(args.texte)
    yt_title, yt_description = parse_yt_caption(caption)
    size_mb = os.path.getsize(args.video) / (1024 * 1024)
    print(f"Caption : {caption[:80]}{'...' if len(caption) > 80 else ''}")

    # Contrôle local du média : mieux vaut refuser tout de suite que découvrir
    # un ERROR opaque cinq minutes après l'upload.
    video_info = probe_video(args.video)
    if video_info:
        log(
            f"Média : {video_info['width']}x{video_info['height']}, "
            f"{video_info['duration']:.1f}s, {video_info['codec']}"
            f"{'/' + video_info['audio_codec'] if video_info['audio_codec'] else ' (sans audio)'}"
        )
        problems = check_reels_constraints(video_info)
        if problems and has_ig:
            err("\nAvertissement : la vidéo viole des contraintes Instagram Reels :")
            for problem in problems:
                err(f"  - {problem}")
            err("  La publication est tentée quand même, mais un échec est probable.\n")

    # Thumbnail
    thumb_offset = None
    cover_url = None

    if args.thumbnail_at:
        thumb_offset = timestamp_to_ms(args.thumbnail_at)
        print(f"Couverture : frame à {args.thumbnail_at}")
    elif args.thumbnail:
        if args.thumbnail.startswith(("http://", "https://")):
            cover_url = args.thumbnail
        else:
            if not os.path.isfile(args.thumbnail):
                parser.error(f"Image introuvable : {args.thumbnail}")
            if not args.dry_run:
                log("Upload de l'image de couverture...")
                try:
                    cover_url = upload_temp(args.thumbnail, kind="image")
                except RuntimeError as exc:
                    err("\nErreur : impossible d'héberger l'image de couverture.")
                    err(indent(str(exc), "  "))
                    sys.exit(1)
                log(f"  OK : {cover_url}")

    if args.dry_run:
        print(f"\n[DRY RUN] Résumé :")
        print(f"  Vidéo      : {args.video} ({size_mb:.1f} Mo)")
        print(f"  Caption    : {caption[:80]}{'...' if len(caption) > 80 else ''}")
        if thumb_offset is not None:
            print(f"  Thumbnail  : frame à {thumb_offset}ms")
        elif cover_url:
            print(f"  Thumbnail  : {cover_url}")
        if has_yt:
            print(f"  YT Titre   : {yt_title}")
            print(f"  YT Desc    : {yt_description[:60]}{'...' if len(yt_description) > 60 else ''}")
            print(f"  YT Privacy : {args.yt_privacy}")
        if ig_account:
            print(f"  Instagram  : @{ig_account.get('username', '?')} (user_id {ig_account['user_id']}, token vérifié)")
        print(f"  Plateformes: {', '.join(platforms) if platforms else 'aucune configurée'}")
        print(f"\nAucune publication effectuée.")
        return

    # Quota Instagram : un plafond atteint se manifeste sinon par des containers
    # en ERROR sans explication, après plusieurs minutes d'attente inutile.
    if has_ig:
        for line in ig_usage_report(ig_token, ig_account_id).splitlines():
            log(f"Instagram — {line}")

    # Upload temporaire pour Instagram (TikTok upload directement)
    video_url = None
    if has_ig:
        log(f"\nUpload temporaire de la vidéo ({size_mb:.1f} Mo)...")
        try:
            video_url = upload_temp(args.video, kind="video")
        except RuntimeError as exc:
            err("\nErreur : impossible d'exposer la vidéo à Instagram.")
            err(indent(str(exc), "  "))
            err("\nAucune publication effectuée.")
            sys.exit(1)
        log(f"  OK : {video_url}")

    # Publication. Chaque échec est capturé avec son diagnostic complet pour être
    # réaffiché dans le résumé : l'utilisateur ne doit pas avoir à remonter la sortie.
    results = {}

    def run(platform, func, *func_args, **func_kwargs):
        try:
            func(*func_args, **func_kwargs)
        except (InstagramError, TikTokError, YouTubeError) as exc:
            err(f"  {platform} ECHEC : {exc.summary}")
            if exc.detail:
                err(indent(exc.detail))
            results[platform] = (False, exc.summary, exc.detail)
        except Exception as exc:  # noqa: BLE001 - une plateforme en panne n'annule pas les autres
            err(f"  {platform} ECHEC : {type(exc).__name__} : {exc}")
            debug(traceback.format_exc())
            results[platform] = (False, f"{type(exc).__name__} : {exc}", traceback.format_exc())
        else:
            results[platform] = (True, "publié", None)

    if has_ig:
        run(
            "Instagram", publish_instagram,
            ig_account_id, ig_token, video_url, caption,
            thumb_offset=thumb_offset, cover_url=cover_url,
        )

    if has_tt:
        run(
            "TikTok", publish_tiktok,
            tt_token, args.video, caption, thumb_offset=thumb_offset,
        )

    if has_yt:
        run(
            "YouTube", publish_youtube,
            args.video, yt_title, yt_description, yt_token_path, privacy=args.yt_privacy,
        )

    # Résumé
    log("\n--- Résumé ---")
    for platform, (success, reason, _) in results.items():
        log(f"  {platform} : {'OK' if success else 'ECHEC'} — {reason}")

    failures = {p: d for p, (ok, _, d) in results.items() if not ok and d}
    if failures:
        err("\n--- Diagnostic des échecs ---")
        for platform, detail in failures.items():
            err(f"[{platform}]")
            err(indent(detail))
        if not VERBOSE:
            err("\nRelance avec --verbose pour la trace complète des appels API.")

    # Déplacement seulement si au moins une publication a réussi
    if any(ok for ok, _, _ in results.values()):
        published_dir = profile.get("published_dir")
        if published_dir:
            os.makedirs(published_dir, exist_ok=True)
            for path in (args.video, args.texte):
                dest = os.path.join(published_dir, os.path.basename(path))
                shutil.move(path, dest)
                log(f"  Déplacé : {os.path.basename(path)} -> Published/")

    if not all(ok for ok, _, _ in results.values()):
        sys.exit(1)


if __name__ == "__main__":
    main()
