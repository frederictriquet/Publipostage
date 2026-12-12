#!/usr/bin/env python3
"""Gestion automatique du token Instagram (refresh silencieux, saisie manuelle si révoqué)."""

import argparse
import json
import os
import sys
from datetime import datetime, timedelta

import requests

from profiles import ProfileError, load_profile

INSTAGRAM_REFRESH_URL = "https://graph.instagram.com/refresh_access_token"
INSTAGRAM_ME_URL = "https://graph.instagram.com/v25.0/me"
REFRESH_THRESHOLD_DAYS = 7


def _describe_api_error(resp):
    """Résume une réponse d'erreur Meta : statut, message, codes et fbtrace_id."""
    try:
        error = resp.json().get("error")
    except ValueError:
        error = None
    if not isinstance(error, dict):
        return f"HTTP {resp.status_code} — {resp.text[:300] or 'corps vide'}"
    details = [
        f"{label} {error[key]}"
        for label, key in (("code", "code"), ("sous-code", "error_subcode"), ("fbtrace_id", "fbtrace_id"))
        if error.get(key) not in (None, "")
    ]
    suffix = f" ({', '.join(details)})" if details else ""
    return f"HTTP {resp.status_code} — {error.get('message', 'erreur sans message')}{suffix}"


def fetch_instagram_account(token):
    """Vérifie un token par un appel en lecture seule et retourne le compte associé.

    Retourne le dict {user_id, username, account_type, ...} de GET /me.
    Lève RuntimeError avec l'erreur de l'API si le token est refusé.
    """
    try:
        resp = requests.get(
            INSTAGRAM_ME_URL,
            params={"fields": "user_id,username,account_type", "access_token": token},
            timeout=30,
        )
    except requests.RequestException as exc:
        raise RuntimeError(f"API Instagram injoignable ({type(exc).__name__} : {exc})") from exc
    if not resp.ok:
        raise RuntimeError(f"token refusé par l'API Instagram : {_describe_api_error(resp)}")
    return resp.json()


def _load_token(token_path):
    """Charge le token depuis le fichier du profil, ou None si absent."""
    if not os.path.exists(token_path):
        return None
    with open(token_path) as f:
        return json.load(f)


def _save_token(token_path, access_token, expires_at):
    """Persiste le token et sa date d'expiration."""
    with open(token_path, "w") as f:
        json.dump({"access_token": access_token, "expires_at": expires_at.isoformat()}, f, indent=2)


def _refresh_token(token_path, token):
    """Renouvelle le token via l'endpoint Instagram (aucune auth requise, juste le token)."""
    print("  Renouvellement du token Instagram...")  # noqa: T201
    resp = requests.get(
        INSTAGRAM_REFRESH_URL,
        params={"grant_type": "ig_refresh_token", "access_token": token},
        timeout=30,
    )
    if not resp.ok:
        raise RuntimeError(f"Échec du refresh Instagram : {resp.status_code} {resp.text}")
    data = resp.json()
    expires_at = datetime.now() + timedelta(seconds=data.get("expires_in", 5184000))  # noqa: DTZ005
    _save_token(token_path, data["access_token"], expires_at)
    print(f"  Token renouvelé (expire le {expires_at.strftime('%Y-%m-%d')}).")  # noqa: T201
    return data["access_token"]


def _prompt_new_token(token_path, account_id=None):
    """Demande un nouveau token Instagram, le vérifie auprès de l'API, puis l'enregistre.

    Un token refusé par l'API n'est jamais écrit : RuntimeError est levée.
    account_id : ID attendu du compte (variable du profil) ; un écart est signalé.
    """
    print()  # noqa: T201
    print(f"  Token Instagram manquant ou révoqué ({os.path.basename(token_path)}).")  # noqa: T201
    print("  Pour obtenir un nouveau token :")  # noqa: T201
    print("  1. Va sur https://developers.facebook.com/apps et ouvre l'app 'publipostage'")  # noqa: T201
    print("  2. Use cases > Instagram API > API setup with Instagram login")  # noqa: T201
    print("  3. Clique sur « Generate token » pour le compte voulu et copie le token")  # noqa: T201
    print()  # noqa: T201
    try:
        token = input("  Colle le token ici : ").strip()
    except EOFError as exc:
        raise RuntimeError("Aucun token fourni (entrée standard fermée).") from exc
    if not token:
        raise RuntimeError("Aucun token fourni.")

    # Read-only check first: a token rejected by the API must never be saved.
    account = fetch_instagram_account(token)
    user_id = str(account.get("user_id", "?"))
    print(f"  Compte : @{account.get('username', '?')} (user_id {user_id})")
    if account_id and user_id != str(account_id):
        print(
            f"  Attention : ce user_id diffère de l'ID du profil ({account_id}) : "
            "le token appartient à un autre compte que celui configuré."
        )

    # Refresh gives the real expiry date, but a freshly generated token cannot always be refreshed.
    try:
        return _refresh_token(token_path, token)
    except RuntimeError as exc:
        print(f"  Renouvellement impossible pour l'instant : {exc}")
        expires_at = datetime.now() + timedelta(days=60)  # noqa: DTZ005
        _save_token(token_path, token, expires_at)
        print(f"  Token sauvegardé (expire estimé le {expires_at.strftime('%Y-%m-%d')}).")  # noqa: T201
        return token


def get_instagram_token(token_path, account_id=None) -> str:
    """Retourne un token Instagram valide depuis token_path. Refresh automatique si < 7 jours restants.

    Lève RuntimeError si un nouveau token est demandé et refusé par l'API.
    """
    token_data = _load_token(token_path)

    if token_data:
        expires_at = datetime.fromisoformat(token_data["expires_at"])
        remaining = expires_at - datetime.now()  # noqa: DTZ005

        if remaining.days > REFRESH_THRESHOLD_DAYS:
            return token_data["access_token"]

        if remaining.total_seconds() > 0:
            return _refresh_token(token_path, token_data["access_token"])

        print("  Token Instagram expiré.")  # noqa: T201

    return _prompt_new_token(token_path, account_id)


def main(argv=None):
    """Initialise ou vérifie le token Instagram d'un profil (point d'entrée CLI)."""
    parser = argparse.ArgumentParser(description="Initialise ou vérifie le token Instagram d'un profil")
    parser.add_argument("--profile", help="Profil défini dans config.toml (défaut : default_profile)")
    args = parser.parse_args(argv)
    try:
        profile = load_profile(args.profile)
    except ProfileError as exc:
        print(f"Erreur : {exc}", file=sys.stderr)
        sys.exit(1)
    token_path = profile["instagram_token_file"]
    print(f"Profil {profile['name']!r} : {token_path}")

    account_id = os.environ.get(profile["instagram_account_id_env"])
    try:
        token = get_instagram_token(token_path, account_id)
        # The stored token may have been revoked since it was saved: check it with the
        # API and ask for a new one if refused, instead of reporting it as active.
        try:
            account = fetch_instagram_account(token)
        except RuntimeError as exc:
            print(f"  Token enregistré refusé : {exc}")
            token = _prompt_new_token(token_path, account_id)
            account = fetch_instagram_account(token)
    except RuntimeError as exc:
        print(f"Erreur : {exc}", file=sys.stderr)
        print("Aucun nouveau token enregistré.", file=sys.stderr)
        sys.exit(1)
    user_id = str(account.get("user_id", "?"))
    print(f"\nCompte : @{account.get('username', '?')} (user_id {user_id})")
    if account_id and user_id != str(account_id):
        print(f"Attention : ce user_id diffère de {profile['instagram_account_id_env']}={account_id}.")
    token_data = _load_token(token_path)
    if token_data:
        expires_at = datetime.fromisoformat(token_data["expires_at"])
        remaining = expires_at - datetime.now()  # noqa: DTZ005
        print(f"Token actif : {token[:20]}...")  # noqa: T201
        print(f"Expire le : {expires_at.strftime('%Y-%m-%d')} ({remaining.days} jours restants)")  # noqa: T201


if __name__ == "__main__":
    main()
