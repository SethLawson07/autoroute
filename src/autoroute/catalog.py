import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor

import httpx

from autoroute.config import (
    ENV_KEYS, LIGHT_FAMILIES, MODES, Config, ModelConfig, get_api_key, get_mode, load_orchestrator,
)

logger = logging.getLogger(__name__)

SUPPORTED = MODES["all"]

_DATED = re.compile(r"^(.*?)-(\d{8}|\d{4}-\d{2}-\d{2}|\d{4})$")
_OPENAI_CHAT = ("gpt-", "chatgpt-", "o1", "o3", "o4")
_OPENAI_EXCLUDE = (
    "audio", "realtime", "image", "tts", "transcribe", "embedding",
    "moderation", "search", "instruct", "whisper", "dall-e", "codex",
)

_GEMINI_EXCLUDE = (
    "embedding", "imagen", "tts", "image", "live", "audio",
    "aqa", "veo", "learnlm", "robotics",
    "latest",  # alias listés par l'API mais refusés via LangChain (404 « API version v1 »)
)

def list_models(provider: str) -> list[str]:
    key = get_api_key(provider)
    if key is None:
        raise ValueError(f"Missing API key for {provider}")

    if provider == "openai":
        r = httpx.get(
            "https://api.openai.com/v1/models",
            headers={"Authorization": f"Bearer {key}"},
            timeout=30,
        )
        r.raise_for_status()
        return sorted(m["id"] for m in r.json()["data"])

    if provider == "anthropic":
        ids: list[str] = []
        params: dict = {"limit": 1000}
        while True:
            r = httpx.get(
                "https://api.anthropic.com/v1/models",
                headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
                params=params,
                timeout=30,
            )
            r.raise_for_status()
            data = r.json()
            ids += [m["id"] for m in data["data"]]
            if not data.get("has_more"):
                break
            params["after_id"] = data["last_id"]
        return sorted(ids)

    if provider == "google_genai":
        names: list[str] = []
        params: dict = {"pageSize": 1000}
        while True:
            r = httpx.get(
                "https://generativelanguage.googleapis.com/v1beta/models",
                headers={"x-goog-api-key": key},
                params=params,
                timeout=30,
            )
            r.raise_for_status()
            data = r.json()
            names += [
                m["name"].removeprefix("models/")
                for m in data.get("models", [])
                if "generateContent" in m.get("supportedGenerationMethods", [])
            ]
            token = data.get("nextPageToken")
            if not token:
                break
            params["pageToken"] = token
        return sorted(names)

    if provider == "mistralai":
        r = httpx.get(
            "https://api.mistral.ai/v1/models",
            headers={"Authorization": f"Bearer {key}"},
            timeout=30,
        )
        r.raise_for_status()
        return sorted(
            m["id"]
            for m in r.json()["data"]
            if m.get("capabilities", {}).get("completion_chat", False)
        )

    raise ValueError(f"Unsupported provider: {provider}")


def _dedupe_dated(ids: list[str]) -> list[str]:
    """Garde l'alias s'il existe, sinon la version datée la plus récente."""
    groups: dict[str, list[str]] = {}
    for i in ids:
        m = _DATED.match(i)
        groups.setdefault(m.group(1) if m else i, []).append(i)
    return sorted(base if base in group else max(group) for base, group in groups.items())


def _drop_retired_gemini(ids: list[str]) -> list[str]:
    """Écarte les modèles que Google liste encore mais refuse à l'appel (404).

    `countTokens` renvoie le même 404 que l'appel final, sans rien générer. Toute autre
    erreur (quota, panne, lenteur) garde le modèle : elle ne dit pas qu'il est retiré.
    """
    if not ids:
        return ids

    with httpx.Client(headers={"x-goog-api-key": get_api_key("google_genai")}, timeout=5) as client:

        def retired(name: str) -> bool:
            try:
                r = client.post(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{name}:countTokens",
                    json={"contents": [{"parts": [{"text": "Hi"}]}]},
                )
            except httpx.HTTPError:
                return False
            return r.status_code == 404

        with ThreadPoolExecutor(max_workers=30) as pool:
            dead = list(pool.map(retired, ids))
    return [i for i, is_dead in zip(ids, dead) if not is_dead]


def list_chat_models(provider: str) -> list[str]:
    try:
        ids = list_models(provider)
    except httpx.HTTPStatusError as e:
        raise ValueError(f"key rejected or API unavailable ({e.response.status_code})")
    except (KeyError, TypeError, AttributeError, json.JSONDecodeError) as e:
        # Format de réponse changé par le fournisseur : on ignore ce fournisseur, pas tout.
        raise ValueError(f"unexpected API response ({type(e).__name__})") from e
    if provider == "openai":
        ids = [
            i for i in ids
            if i.startswith(_OPENAI_CHAT) and not any(x in i for x in _OPENAI_EXCLUDE)
        ]

    if provider == "google_genai":
        ids = [
            i for i in ids
            if i.startswith("gemini") and not any(x in i for x in _GEMINI_EXCLUDE)
        ]
        ids = _drop_retired_gemini(ids)
    return _dedupe_dated(ids)


def _resolve_orchestrator(wanted: str, models: list[ModelConfig]) -> str:
    if ":" in wanted:
        provider, name = wanted.split(":", 1)
        matches = [m for m in models if m.provider == provider and m.name == name]
    else:
        matches = [m for m in models if m.name == wanted]

    if not matches:
        raise ValueError(
            f"Orchestrator '{wanted}' not found among the available models "
            "(missing API key or unavailable model). Check with 'autoroute models'."
        )
    if len(matches) > 1:
        raise ValueError(f"'{wanted}' exists at several providers: write provider:name")
    return matches[0].spec


MAX_ORCHESTRATORS = 3  # l'orchestrateur + 2 de secours


def _orchestrator_rank(m: ModelConfig) -> tuple:
    """Clé de tri : petit modèle d'abord, stable avant preview, puis le plus récent."""
    name = m.name.lower()
    tokens = re.split(r"[-_.:/]", name)
    light = any(family in tokens for family in LIGHT_FAMILIES)
    unstable = any(t in tokens for t in ("preview", "exp", "experimental"))
    numbers = [int(n) for n in re.findall(r"\d+", name)]
    return (
        not light,
        unstable,
        "latest" not in tokens,               # un alias « latest » suit les nouvelles versions
        not numbers,                          # sans numéro : on ne sait pas dater
        tuple(-n for n in numbers),           # numéros les plus grands d'abord
        name,
    )


def _pick_orchestrators(mode: str, models: list[ModelConfig]) -> list[str]:
    """Jusqu'à MAX_ORCHESTRATORS orchestrateurs, choisis parmi les modèles découverts.

    Un fournisseur après l'autre (ordre du mode), pour qu'une panne chez l'un laisse un
    orchestrateur chez un autre. Aucun nom figé : la liste suit l'évolution des fournisseurs.
    """
    return pick_spread(models, MODES[mode], MAX_ORCHESTRATORS)


def pick_spread(models: list[ModelConfig], providers, limit: int) -> list[str]:
    """Jusqu'à `limit` modèles, petits modèles d'abord, un fournisseur après l'autre."""
    ranked = {
        p: sorted((m for m in models if m.provider == p), key=_orchestrator_rank)
        for p in providers
    }
    picked: list[str] = []
    while len(picked) < limit and any(ranked.values()):
        for p in providers:
            if ranked[p] and len(picked) < limit:
                picked.append(ranked[p].pop(0).spec)
    return picked


def discover_config(path: str | None = None, mode: str | None = None) -> Config:
    """Modèles découverts et orchestrateurs. Sans `mode`, respecte AUTOROUTE_MODE (souveraineté)."""
    mode = mode or get_mode()
    wanted = load_orchestrator(path, mode)
    models: list[ModelConfig] = []
    errors: list[str] = []

    for provider in MODES[mode]:
        if get_api_key(provider) is None:
            continue
        try:
            models += [
                ModelConfig(name=name, provider=provider)
                for name in list_chat_models(provider)
            ]
        except (ValueError, httpx.HTTPError) as e:
            errors.append(f"{provider}: {e}")

    if errors and models:
        logger.warning("Providers skipped: " + "; ".join(errors))
    if not models:
        keys = " or ".join(ENV_KEYS[p] for p in MODES[mode])
        detail = f" Errors: {'; '.join(errors)}" if errors else ""
        raise ValueError(f"No model found in '{mode}' mode: check {keys} (environment variable or .env).{detail}")
    picked = _pick_orchestrators(mode, models)
    if wanted:
        try:
            forced = _resolve_orchestrator(wanted, models)
            picked = [forced] + [o for o in picked if o != forced][: MAX_ORCHESTRATORS - 1]
        except ValueError as e:
            # Ne pas casser l'application : on prévient et on garde le choix automatique.
            logger.warning(f"{e} Using the automatic choice: {picked[0]}.")
    return Config(orchestrator=picked[0], backup_orchestrators=picked[1:], models=models, mode=mode)