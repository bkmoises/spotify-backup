import json
import logging
import os
import sys
import time
from urllib.parse import urlsplit

import requests
from dotenv import load_dotenv
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

SPOTIFY_API = "https://api.spotify.com/v1"
PLAYLIST_FILE = "spotify-backup.json"
SAVED_TRACKS_FILE = "spotify-liked-songs.json"
PLAYLIST_SCOPES = {"playlist-read-private", "playlist-read-collaborative"}
TIMEOUT = (10, 60)
REQUIRED_ENVS = (
    "GIST_ID", "GIST_TOKEN", "USER_ID", "CLIENT_ID", "CLIENT_SECRET", "REFRESH_TOKEN"
)


class BackupError(Exception):
    """A coleta não é segura para publicação."""


def create_session():
    session = requests.Session()
    retries = Retry(
        total=3,
        backoff_factor=1,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset(("GET", "POST")),
        respect_retry_after_header=True,
    )
    session.mount("https://", HTTPAdapter(max_retries=retries))
    return session


def request_json(session, method, url, **kwargs):
    response = session.request(method, url, timeout=TIMEOUT, **kwargs)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or "error" in payload:
        raise BackupError("Resposta inválida da API; publicação cancelada.")
    return payload


def get_access_token_from_refresh(session, refresh_token, client_id, client_secret):
    payload = request_json(
        session, "POST", "https://accounts.spotify.com/api/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
            "client_secret": client_secret,
        },
    )
    token = payload.get("access_token")
    if not isinstance(token, str) or not token:
        raise BackupError("Spotify não retornou um token de acesso válido.")
    scope = payload.get("scope")
    if "scope" in payload and not isinstance(scope, str):
        raise BackupError("Spotify retornou escopos em formato inválido.")
    return token, set(scope.split()) if scope is not None else None


def fetch_all_items(session, url, headers):
    """Não aceite uma página ausente, repetida ou incompleta como coleção vazia."""
    items = []
    visited = set()
    expected_total = None
    while url is not None:
        if not isinstance(url, str):
            raise BackupError("Link de paginação inválido.")
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or parsed.netloc != "api.spotify.com"
                or not parsed.path.startswith("/v1/") or url in visited):
            raise BackupError("Link de paginação inválido ou repetido.")
        visited.add(url)
        page = request_json(session, "GET", url, headers=headers)
        total = page.get("total")
        if (not isinstance(page.get("items"), list) or "next" not in page
                or type(total) is not int or total < 0):
            raise BackupError("Página do Spotify sem items, next ou total válidos.")
        if expected_total is None:
            expected_total = total
        if total != expected_total:
            raise BackupError("A coleção mudou durante a coleta; tente novamente.")
        items.extend(page["items"])
        url = page["next"]
        if len(items) > total or (url is not None and not page["items"]):
            raise BackupError("Paginação inconsistente; publicação cancelada.")
    if len(items) != expected_total:
        raise BackupError("Coleta incompleta; o total recebido difere do esperado.")
    return items


def serialize_track(entry):
    if not isinstance(entry, dict) or not ("item" in entry or "track" in entry):
        raise BackupError("Item de playlist inválido; publicação cancelada.")
    # Spotify usa item na API atual e track nas respostas legadas.
    track = entry["item"] if "item" in entry else entry["track"]
    if track is None:
        # Preserve a posição de uma faixa removida ou indisponível.
        return {"track_id": None, "artist": None, "name": None, "unavailable": True}
    if not isinstance(track, dict) or not isinstance(track.get("name"), str):
        raise BackupError("Metadados da faixa inválidos; publicação cancelada.")
    artists = track.get("artists", [])
    if not isinstance(artists, list) or any(
        not isinstance(artist, dict) or not isinstance(artist.get("name"), str)
        for artist in artists
    ):
        raise BackupError("Metadados de artistas inválidos.")
    return {
        "track_id": track.get("id"),
        "artist": artists[0]["name"] if artists else None,
        "name": track["name"],
        "artists": [artist["name"] for artist in artists],
        "uri": track.get("uri"),
        "type": track.get("type", "track"),
        "is_local": bool(entry.get("is_local") or track.get("is_local")),
        "added_at": entry.get("added_at"),
    }


def collect_backup(session, config):
    token, scopes = get_access_token_from_refresh(
        session, config["REFRESH_TOKEN"], config["CLIENT_ID"], config["CLIENT_SECRET"]
    )
    headers = {"Authorization": f"Bearer {token}"}
    profile = request_json(session, "GET", f"{SPOTIFY_API}/me", headers=headers)
    if profile.get("id") != config["USER_ID"]:
        raise BackupError("O token Spotify não corresponde ao USER_ID configurado.")
    playlists = []
    seen_ids = set()
    for playlist in fetch_all_items(session, f"{SPOTIFY_API}/me/playlists", headers):
        if (not isinstance(playlist, dict) or not isinstance(playlist.get("id"), str)
                or not playlist["id"] or not isinstance(playlist.get("name"), str)
                or playlist["id"] in seen_ids):
            raise BackupError("Playlist inválida ou duplicada na resposta do Spotify.")
        playlist_id = playlist["id"]
        seen_ids.add(playlist_id)
        entries = fetch_all_items(
            session, f"{SPOTIFY_API}/playlists/{playlist_id}/items", headers
        )
        summary = playlist.get("items", playlist.get("tracks"))
        if summary is not None and (
            not isinstance(summary, dict) or type(summary.get("total")) is not int
            or summary["total"] != len(entries)
        ):
            raise BackupError("O total de faixas da playlist mudou durante a coleta.")
        snapshot_id = playlist.get("snapshot_id")
        if snapshot_id is not None:
            current = request_json(
                session, "GET", f"{SPOTIFY_API}/playlists/{playlist_id}", headers=headers
            )
            if not isinstance(snapshot_id, str) or current.get("snapshot_id") != snapshot_id:
                raise BackupError("A playlist foi alterada durante a coleta; tente novamente.")
        playlists.append({
            "id": playlist_id, "name": playlist["name"],
            "tracks": [serialize_track(entry) for entry in entries],
        })
    backup = {PLAYLIST_FILE: playlists}
    if scopes is None or "user-library-read" in scopes:
        backup[SAVED_TRACKS_FILE] = [
            serialize_track(entry)
            for entry in fetch_all_items(session, f"{SPOTIFY_API}/me/tracks", headers)
        ]
    else:
        logging.warning("Músicas Curtidas não serão atualizadas: falta o escopo user-library-read.")
    if not any(playlist["tracks"] for playlist in playlists) and not backup.get(SAVED_TRACKS_FILE):
        raise BackupError("Backup totalmente vazio; o Gist existente será preservado.")
    return backup, scopes


def read_previous_file(session, headers, gist, filename):
    files = gist.get("files")
    if not isinstance(files, dict):
        raise BackupError("Resposta do Gist sem arquivos válidos.")
    if filename not in files:
        return []
    file = files[filename]
    if not isinstance(file, dict):
        raise BackupError("Backup anterior indisponível; publicação cancelada.")
    content = file.get("content")
    if file.get("truncated"):
        raw_url = file.get("raw_url")
        if not isinstance(raw_url, str):
            raise BackupError("Backup truncado sem URL de conteúdo completo.")
        parsed = urlsplit(raw_url)
        if parsed.scheme != "https" or parsed.netloc != "gist.githubusercontent.com":
            raise BackupError("URL inválida para o conteúdo do backup anterior.")
        response = session.request("GET", raw_url, headers=headers, timeout=TIMEOUT)
        response.raise_for_status()
        if type(file.get("size")) is int and len(response.content) != file["size"]:
            raise BackupError("Download incompleto do backup anterior.")
        content = response.content.decode("utf-8")
    if not isinstance(content, str):
        raise BackupError("Backup anterior sem conteúdo; publicação cancelada.")
    try:
        previous = json.loads(content)
    except ValueError as exc:
        raise BackupError("Backup anterior não é JSON válido; publicação cancelada.") from exc
    if not isinstance(previous, list):
        raise BackupError("Formato inesperado no backup anterior.")
    return previous


def publish_backup(session, config, backup, scopes):
    url = f'https://api.github.com/gists/{config["GIST_ID"]}'
    headers = {
        "Authorization": f'Bearer {config["GIST_TOKEN"]}',
        "Accept": "application/vnd.github+json",
    }
    gist = request_json(session, "GET", url, headers=headers)
    previous_playlists = read_previous_file(session, headers, gist, PLAYLIST_FILE)
    playlists = backup[PLAYLIST_FILE]
    if previous_playlists and not playlists:
        raise BackupError("Uma coleção antes preenchida retornou vazia; Gist preservado.")
    if SAVED_TRACKS_FILE in backup:
        previous_saved = read_previous_file(session, headers, gist, SAVED_TRACKS_FILE)
        if previous_saved and not backup[SAVED_TRACKS_FILE]:
            raise BackupError("Uma coleção antes preenchida retornou vazia; Gist preservado.")
    previous_counts = {}
    for playlist in previous_playlists:
        if (not isinstance(playlist, dict) or not isinstance(playlist.get("id"), str)
                or not isinstance(playlist.get("tracks"), list)):
            raise BackupError("Playlist inválida no backup anterior; Gist preservado.")
        previous_counts[playlist["id"]] = len(playlist["tracks"])
    if scopes is not None and (missing_scopes := PLAYLIST_SCOPES - scopes):
        logging.warning("A cobertura de playlists pode ser limitada sem os escopos %s.",
                        ", ".join(sorted(missing_scopes)))
        if previous_counts.keys() - {playlist["id"] for playlist in playlists}:
            raise BackupError("Playlists do backup anterior ficaram ausentes com permissões limitadas; Gist preservado.")
    for playlist in playlists:
        if previous_counts.get(playlist["id"], 0) and not playlist["tracks"]:
            raise BackupError("Uma playlist antes preenchida retornou vazia; Gist preservado.")
    data = {
        "description": time.strftime("Backup realizado em %d/%m/%Y às %H:%M:%S UTC", time.gmtime()),
        "files": {
            filename: {"content": json.dumps(content, indent=2, ensure_ascii=False)}
            for filename, content in backup.items()
        },
    }
    # Uma única gravação, somente depois que todas as coleções foram validadas.
    request_json(session, "PATCH", url, headers=headers, json=data)


def main():
    load_dotenv()
    missing = [name for name in REQUIRED_ENVS if not os.getenv(name, "").strip()]
    if missing:
        logging.error("Variáveis de ambiente faltando: %s", ", ".join(missing))
        return 1
    config = {name: os.environ[name].strip() for name in REQUIRED_ENVS}
    try:
        with create_session() as session:
            backup, scopes = collect_backup(session, config)
            publish_backup(session, config, backup, scopes)
    except BackupError as exc:
        logging.error("Backup cancelado: %s", exc)
        return 1
    except (requests.RequestException, ValueError) as exc:
        # Não registre o corpo da resposta, tokens ou conteúdo privado.
        response = getattr(exc, "response", None)
        logging.error(
            "Falha de comunicação ou resposta inválida (%s, HTTP %s); verifique a execução.",
            type(exc).__name__, getattr(response, "status_code", "indisponível"),
        )
        return 1
    logging.info("Backup realizado com sucesso!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
