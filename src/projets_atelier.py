"""Le contrat de l'Atelier pour les applications de bureau, cote Blender.

Contrat : `docs/vision/apps-bureau-contrat.md` du depot atelier-sspcloud.

Chaque projet de l'Atelier a un dossier sur le volume du service, sous
`ATELIER_PROJETS_RACINE` (`/projects/atelier` par defaut) : `<racine>/<slug>/`.

**Echange de fichiers.** L'Atelier lit et ecrit ce dossier par trois routes,
authentifiees par la cle du connecteur :

  - `GET  /v1/projets/{slug}/fichiers`           -> {"fichiers": [{chemin, taille, sha256}]}
    La scene ouverte du projet est d'abord enregistree, sauf `?enregistrer=non`
    (l'Atelier regarde les fichiers pendant que l'agent travaille).
  - `GET  /v1/projets/{slug}/fichiers/{chemin}`  -> le contenu en flux, en-tete X-Sha256
  - `PUT  /v1/projets/{slug}/fichiers/{chemin}`  <- le contenu en flux, X-Sha256 obligatoire

Rien ne sort du dossier du projet : chemin relatif, `/` comme separateur, ni
`..`, ni `.`, ni morceau vide, et aucun lien symbolique n'est suivi, ni en
lecture, ni en ecriture, ni dans la liste. Un depot s'ecrit dans un fichier
provisoire voisin, verifie, puis remplace la cible d'un coup : un depot rate
ne laisse ni fichier partiel ni ancien contenu abime.

**Projet courant.** Une requete MCP qui porte `X-Atelier-Projet: <slug>`
travaille dans le dossier de ce projet : sauvegardes, chargements et liste
des `.blend`, et variable `PROJET_DIR` donnee au code Python execute (le
repertoire courant de Blender, partage, ne bouge pas). Sans l'en-tete, rien
ne change.
"""

from __future__ import annotations

import hashlib
import os
import re
import threading
import uuid
from contextvars import ContextVar
from pathlib import Path
from typing import Awaitable, Callable, Iterator

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

ENTETE_PROJET = "X-Atelier-Projet"
RACINE_PAR_DEFAUT = "/projects/atelier"
PREFIXE_PROVISOIRE = ".atelier-depot-"
MORCEAU = 1024 * 1024
DEPOT_MAX_OCTETS = int(os.environ.get("ATELIER_DEPOT_MAX_MO", "2048")) * 1024 * 1024

_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,99}$")
_SHA = re.compile(r"^[0-9a-fA-F]{64}$")
_LECTEUR = re.compile(r"^[A-Za-z]:")

PROJET_COURANT: ContextVar[str | None] = ContextVar("projet_atelier", default=None)


class CheminRefuse(ValueError):
    """Un chemin qui sortirait du dossier du projet."""


# ── Le dossier d'un projet ───────────────────────────────────────────────────

def racine() -> Path:
    return Path(os.environ.get("ATELIER_PROJETS_RACINE") or RACINE_PAR_DEFAUT)


def slug_valide(slug) -> bool:
    return isinstance(slug, str) and bool(_SLUG.match(slug))


def dossier_du_projet(slug: str, base: Path | None = None) -> Path:
    if not slug_valide(slug):
        raise ValueError(f"projet invalide : {slug!r}")
    return (base if base is not None else racine()) / slug


def chemin_sur(chemin: str) -> str:
    """Un chemin relatif, `/` comme separateur, sans `..`, `.`, morceau vide, ni racine."""
    if not isinstance(chemin, str) or not chemin or "\\" in chemin or "\x00" in chemin:
        raise CheminRefuse(f"chemin refuse : {chemin!r}")
    if chemin.startswith("/") or _LECTEUR.match(chemin):
        raise CheminRefuse(f"chemin absolu refuse : {chemin!r}")
    morceaux = chemin.split("/")
    if any(m in ("", ".", "..") for m in morceaux):
        raise CheminRefuse(f"chemin refuse : {chemin!r}")
    return chemin


def _sans_lien(dossier: Path, chemin: str) -> Path:
    """La cible de `chemin` sous `dossier`, refusee si un element existant est un lien."""
    courant = dossier
    if courant.is_symlink():
        raise CheminRefuse(f"lien symbolique refuse : {chemin!r}")
    for morceau in chemin.split("/"):
        courant = courant / morceau
        if courant.is_symlink():
            raise CheminRefuse(f"lien symbolique refuse : {chemin!r}")
    return courant


# ── Les empreintes ───────────────────────────────────────────────────────────

_empreintes: dict[str, tuple[int, int, str]] = {}
_verrou = threading.Lock()


def _sha_du_fichier(chemin: Path) -> str:
    etat = chemin.stat()
    cle = str(chemin)
    with _verrou:
        connu = _empreintes.get(cle)
    if connu and connu[0] == etat.st_size and connu[1] == etat.st_mtime_ns:
        return connu[2]
    empreinte = hashlib.sha256()
    with chemin.open("rb") as flux:
        for morceau in iter(lambda: flux.read(MORCEAU), b""):
            empreinte.update(morceau)
    sha = empreinte.hexdigest()
    with _verrou:
        _empreintes[cle] = (etat.st_size, etat.st_mtime_ns, sha)
    return sha


def lister(dossier: Path) -> list[dict]:
    if not dossier.is_dir() or dossier.is_symlink():
        return []
    fichiers = []
    for haut, sous_dossiers, noms in os.walk(dossier, followlinks=False):
        sous_dossiers[:] = sorted(d for d in sous_dossiers if not os.path.islink(os.path.join(haut, d)))
        for nom in sorted(noms):
            if nom.startswith(PREFIXE_PROVISOIRE):
                continue
            plein = Path(haut) / nom
            if plein.is_symlink() or not plein.is_file():
                continue
            relatif = plein.relative_to(dossier).as_posix()
            try:
                fichiers.append({"chemin": relatif, "taille": plein.stat().st_size, "sha256": _sha_du_fichier(plein)})
            except OSError:
                continue
    return fichiers


def _morceaux(chemin: Path) -> Iterator[bytes]:
    with chemin.open("rb") as flux:
        yield from iter(lambda: flux.read(MORCEAU), b"")


# ── Les routes d'echange ─────────────────────────────────────────────────────

def _refus(statut: int, message: str) -> JSONResponse:
    return JSONResponse(status_code=statut, content={"erreur": message})


def routeur(
    authentifier: Callable[[Request], Awaitable[bool]],
    racine_fn: Callable[[], Path] = racine,
    *,
    avant_liste: Callable[[str], Awaitable[None]] | None = None,
    fichier_ouvert: Callable[[], str] | None = None,
    ouvrir: Callable[[str], Awaitable[JSONResponse]] | None = None,
) -> APIRouter:
    """Les routes d'echange d'un projet.

    `avant_liste(slug)` : appele avant de lister le dossier (la scene ouverte
    du projet y est enregistree, la copie de l'Atelier est a jour), sauf quand
    la requete demande `enregistrer=non`.
    `fichier_ouvert()` : le fichier que Blender a ouvert ; un depot sur ce
    fichier est refuse, sinon le prochain enregistrement l'ecraserait.
    `ouvrir(slug)` : `POST /v1/projets/{slug}/ouvrir` ouvre la scene du projet.
    """
    r = APIRouter()

    async def _cible(request: Request, slug: str, chemin: str | None):
        if not await authentifier(request):
            return None, _refus(401, "authentification requise")
        if not slug_valide(slug):
            return None, _refus(404, "projet inconnu")
        dossier = dossier_du_projet(slug, racine_fn())
        if chemin is None:
            return dossier, None
        try:
            return (dossier, _sans_lien(dossier, chemin_sur(chemin))), None
        except CheminRefuse as exc:
            return None, _refus(400, str(exc))

    @r.get("/v1/projets/{slug}/fichiers")
    async def liste(request: Request, slug: str):
        dossier, refus = await _cible(request, slug, None)
        if refus:
            return refus
        if avant_liste is not None and request.query_params.get("enregistrer") != "non":
            try:
                await avant_liste(slug)
            except Exception:  # noqa: BLE001 - la liste reste servie, sans enregistrement
                pass
        return {"fichiers": await run_in_threadpool(lister, dossier)}

    @r.get("/v1/projets/{slug}/fichiers/{chemin:path}")
    async def lire(request: Request, slug: str, chemin: str):
        cible, refus = await _cible(request, slug, chemin)
        if refus:
            return refus
        _, fichier = cible
        if not fichier.is_file() or fichier.name.startswith(PREFIXE_PROVISOIRE):
            return _refus(404, "fichier absent")
        sha = await run_in_threadpool(_sha_du_fichier, fichier)
        return StreamingResponse(
            _morceaux(fichier),
            media_type="application/octet-stream",
            headers={"X-Sha256": sha, "Content-Length": str(fichier.stat().st_size)},
        )

    @r.put("/v1/projets/{slug}/fichiers/{chemin:path}")
    async def deposer(request: Request, slug: str, chemin: str):
        cible, refus = await _cible(request, slug, chemin)
        if refus:
            return refus
        dossier, fichier = cible
        annonce = request.headers.get("X-Sha256", "")
        if not _SHA.match(annonce):
            return _refus(400, "en-tete X-Sha256 absent ou invalide")
        longueur = request.headers.get("content-length", "")
        if longueur.isdigit() and int(longueur) > DEPOT_MAX_OCTETS:
            return _refus(413, "fichier trop gros")
        if fichier.exists() and not fichier.is_file():
            return _refus(400, "la cible n'est pas un fichier")
        ouvert = fichier_ouvert() if fichier_ouvert is not None else ""
        if ouvert and Path(ouvert).resolve() == fichier.resolve():
            return _refus(409, "ce fichier est la scene ouverte dans Blender : le deposer ecraserait le travail en cours")
        try:
            fichier.parent.mkdir(parents=True, exist_ok=True)
            # Un lien a pu apparaitre entre la verification et la creation.
            _sans_lien(dossier, chemin)
        except (OSError, CheminRefuse) as exc:
            return _refus(400, f"dossier impossible : {type(exc).__name__}")
        provisoire = fichier.parent / f"{PREFIXE_PROVISOIRE}{uuid.uuid4().hex}"
        empreinte = hashlib.sha256()
        taille = 0
        try:
            with provisoire.open("wb") as flux:
                async for morceau in request.stream():
                    taille += len(morceau)
                    if taille > DEPOT_MAX_OCTETS:
                        return _refus(413, "fichier trop gros")
                    empreinte.update(morceau)
                    flux.write(morceau)
            sha = empreinte.hexdigest()
            if sha != annonce.lower():
                return _refus(422, "sha256 different de celui annonce")
            os.replace(provisoire, fichier)
        finally:
            provisoire.unlink(missing_ok=True)
        return JSONResponse(status_code=201, content={"chemin": chemin, "taille": taille, "sha256": sha})

    if ouvrir is not None:
        @r.post("/v1/projets/{slug}/ouvrir")
        async def ouvrir_projet(request: Request, slug: str):
            _, refus = await _cible(request, slug, None)
            if refus:
                return refus
            return await ouvrir(slug)

    return r


# ── Le projet courant d'une requete MCP ──────────────────────────────────────

def dossier_courant() -> Path | None:
    slug = PROJET_COURANT.get()
    return dossier_du_projet(slug) if slug else None


def fichier_blend(nom: str) -> str:
    """Le chemin du `.blend` `nom` : dans le dossier du projet courant s'il y en a un."""
    dossier = dossier_courant()
    if dossier is None:
        return f"/projects/{nom}.blend"
    if not isinstance(nom, str) or not nom or "/" in nom or "\\" in nom or "\x00" in nom or nom in (".", ".."):
        raise ValueError(f"nom de projet Blender refuse : {nom!r}")
    dossier.mkdir(parents=True, exist_ok=True)
    return str(dossier / f"{nom}.blend")


def prefixe_code() -> str:
    """Une ligne a placer devant le code execute dans Blender : PROJET_DIR, le dossier du projet.

    Pas de changement de repertoire courant : Blender est partage, et son
    repertoire courant suivrait le dernier projet appelant.
    """
    dossier = dossier_courant()
    if dossier is None:
        return ""
    dossier.mkdir(parents=True, exist_ok=True)
    d = repr(str(dossier))
    return f"PROJET_DIR = {d}\n"
