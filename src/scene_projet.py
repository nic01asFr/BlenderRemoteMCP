"""Une scene par projet de l'Atelier, dans le Blender partage (mode mono).

Il n'y a qu'un Blender, donc une seule scene ouverte a la fois. Chaque projet
de l'Atelier a la sienne, sous son dossier : `<racine>/<slug>/<slug>.blend`
par defaut, ou le dernier `.blend` du projet qu'on y a ouvert.

**Ouvrir.** Un appel d'outil qui porte `X-Atelier-Projet: <slug>` travaille
sur la scene de ce projet : si une autre est ouverte, la garde l'enregistre,
puis ouvre celle du projet (la cree si elle n'existe pas).

**Ne rien ecraser.**
  - La scene quittee est enregistree dans SON fichier avant toute bascule ;
    une scene modifiee qui n'appartient a aucun projet est copiee dans
    `ATELIER_SCENES_SANS_PROJET` (`/projects/scenes`), son fichier d'origine
    n'est pas touche. Si l'enregistrement echoue, rien ne bascule.
  - Un projet qui a appele Blender il y a moins de `ATELIER_SCENE_BAIL_S`
    secondes (600) garde la main : un autre projet est refuse (`Occupe`) avec
    le temps a attendre, sans que rien ne soit modifie.
  - Toutes les bascules passent par un seul verrou.

**Savoir si la scene a change.** Le drapeau de Blender (`bpy.data.is_dirty`) ne
suffit pas : il suit les gestes faits a l'ecran et reste faux quand un script
modifie `bpy.data`. La garde note donc elle-meme chaque appel d'outil qui peut
ecrire, jusqu'au prochain enregistrement.

**Enregistrer.** `enregistrer_si_modifiee` enregistre la scene d'un projet
dans son fichier si elle a change : appele periodiquement, et avant que
l'Atelier ne lise le dossier du projet (la copie de fin de tour est a jour).

Les appels sans en-tete ne passent pas par la garde : ils travaillent sur la
scene ouverte, comme avant.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from src import projets_atelier

BAIL_PAR_DEFAUT_S = 600
FICHIER_ETAT = ".scene-ouverte.json"

# Les outils qui ne font que lire ; tout autre outil est tenu pour une ecriture.
_LECTURES = ("get_", "list_", "gn_list_", "mat_list_", "detect_", "blender_desktop_ui")

# Executer du code dans Blender : rend le dict de l'API (`success`, `result`, `error`).
Executer = Callable[[str], Awaitable[dict]]


def outil_ecrit(nom: str) -> bool:
    """Cet outil a-t-il pu changer la scene ? Dans le doute, oui."""
    return not str(nom or "").startswith(_LECTURES)


class Occupe(Exception):
    """Un autre projet a la main sur le Blender partage."""

    def __init__(self, projet: str, reessayer_dans_s: int):
        self.projet = projet
        self.reessayer_dans_s = reessayer_dans_s
        super().__init__(
            f"Blender travaille en ce moment sur le projet {projet!r} (une seule scene a la fois). "
            f"Rien n'a ete modifie. Reessayer dans {reessayer_dans_s} s environ."
        )


class EchecScene(Exception):
    """Blender n'a pas pu enregistrer ou ouvrir une scene : rien n'a bascule."""


def bail_s() -> int:
    try:
        return max(0, int(os.environ.get("ATELIER_SCENE_BAIL_S", BAIL_PAR_DEFAUT_S)))
    except ValueError:
        return BAIL_PAR_DEFAUT_S


def dossier_sans_projet() -> Path:
    return Path(os.environ.get("ATELIER_SCENES_SANS_PROJET") or "/projects/scenes")


def fichier_par_defaut(slug: str, base: Path | None = None) -> Path:
    return projets_atelier.dossier_du_projet(slug, base) / f"{slug}.blend"


def projet_du_fichier(fichier: str, base: Path | None = None) -> str | None:
    """Le projet dont `fichier` est une scene (un `.blend` sous son dossier), ou None."""
    if not fichier:
        return None
    racine = (base if base is not None else projets_atelier.racine()).resolve()
    try:
        relatif = Path(fichier).resolve().relative_to(racine)
    except ValueError:
        return None
    if len(relatif.parts) < 2 or not relatif.name.endswith(".blend"):
        return None
    slug = relatif.parts[0]
    return slug if projets_atelier.slug_valide(slug) else None


# ── Le code envoye a Blender ─────────────────────────────────────────────────

CODE_ETAT = (
    "import bpy\n"
    "result = {'fichier': bpy.data.filepath, 'modifie': bool(bpy.data.is_dirty)}\n"
)


def code_bascule(*, enregistrer: str | None, copier_vers: str | None, ouvrir: str, creer: bool) -> str:
    """Enregistre la scene quittee, puis ouvre (ou cree) celle du projet, dans cet ordre.

    Une exception a l'enregistrement arrete tout : la scene ouverte ne change pas.
    """
    lignes = ["import bpy, os"]
    if enregistrer:
        lignes.append(f"bpy.ops.wm.save_as_mainfile(filepath={enregistrer!r})")
    if copier_vers:
        lignes.append(f"os.makedirs(os.path.dirname({copier_vers!r}), exist_ok=True)")
        lignes.append(f"bpy.ops.wm.save_as_mainfile(filepath={copier_vers!r}, copy=True)")
    if creer:
        lignes.append(f"os.makedirs(os.path.dirname({ouvrir!r}), exist_ok=True)")
        lignes.append("bpy.ops.wm.read_homefile(use_empty=False)")
        lignes.append(f"bpy.ops.wm.save_as_mainfile(filepath={ouvrir!r})")
    else:
        lignes.append(f"bpy.ops.wm.open_mainfile(filepath={ouvrir!r})")
    lignes.append("result = {'fichier': bpy.data.filepath, 'modifie': bool(bpy.data.is_dirty)}")
    return "\n".join(lignes) + "\n"


def code_enregistrer(fichier: str) -> str:
    return (
        "import bpy\n"
        f"if bpy.data.filepath == {fichier!r}:\n"
        "    bpy.ops.wm.save_mainfile()\n"
        "    result = True\n"
        "else:\n"
        "    result = False\n"
    )


@dataclass
class EtatBlender:
    fichier: str
    modifie: bool


# ── La garde ─────────────────────────────────────────────────────────────────

class GardeScene:
    def __init__(
        self,
        executer: Executer,
        *,
        horloge: Callable[[], float] = time.time,
        racine_fn: Callable[[], Path] = projets_atelier.racine,
        sans_projet_fn: Callable[[], Path] = dossier_sans_projet,
        bail_fn: Callable[[], int] = bail_s,
    ):
        self._executer = executer
        self._horloge = horloge
        self._racine_fn = racine_fn
        self._sans_projet_fn = sans_projet_fn
        self._bail_fn = bail_fn
        self._verrou = asyncio.Lock()
        self._activite: dict[str, float] = {}
        self._dernier_fichier: dict[str, str] = {}
        self._fichier_connu: str = ""
        # Un outil a ecrit dans la scene ouverte depuis son dernier enregistrement.
        self._ecrite = False
        self._charge = False

    # -- etat persiste (survit a un redemarrage du serveur MCP)

    def _chemin_etat(self) -> Path:
        return self._racine_fn() / FICHIER_ETAT

    def _charger(self) -> None:
        if self._charge:
            return
        self._charge = True
        try:
            brut = json.loads(self._chemin_etat().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(brut, dict):
            self._activite = {
                k: float(v) for k, v in (brut.get("activite") or {}).items()
                if projets_atelier.slug_valide(k) and isinstance(v, (int, float))
            }
            self._dernier_fichier = {
                k: str(v) for k, v in (brut.get("dernier_fichier") or {}).items()
                if projets_atelier.slug_valide(k) and isinstance(v, str)
            }
            self._ecrite = brut.get("ecrite") is True

    def _ecrire(self) -> None:
        chemin = self._chemin_etat()
        try:
            chemin.parent.mkdir(parents=True, exist_ok=True)
            provisoire = chemin.with_name(chemin.name + ".tmp")
            provisoire.write_text(
                json.dumps({
                    "activite": self._activite,
                    "dernier_fichier": self._dernier_fichier,
                    "ecrite": self._ecrite,
                }),
                encoding="utf-8",
            )
            os.replace(provisoire, chemin)
        except OSError:
            pass

    # -- lecture

    @property
    def fichier_connu(self) -> str:
        """Le dernier fichier ouvert vu par la garde ('' : inconnu)."""
        return self._fichier_connu

    async def _appeler(self, code: str) -> Any:
        reponse = await self._executer(code)
        if not isinstance(reponse, dict) or not reponse.get("success"):
            erreur = reponse.get("error") if isinstance(reponse, dict) else reponse
            raise EchecScene(f"Blender a refuse : {erreur}")
        return reponse.get("result")

    async def _etat(self) -> EtatBlender:
        brut = await self._appeler(CODE_ETAT) or {}
        etat = EtatBlender(fichier=str(brut.get("fichier") or ""), modifie=self._ecrite or bool(brut.get("modifie")))
        self._fichier_connu = etat.fichier
        return etat

    def _toucher(self, slug: str, fichier: str | None = None) -> None:
        self._activite[slug] = self._horloge()
        if fichier:
            self._dernier_fichier[slug] = fichier
        self._ecrire()

    def _fichier_du_projet(self, slug: str) -> tuple[str, bool]:
        """Le fichier a ouvrir pour ce projet, et s'il faut le creer."""
        racine = self._racine_fn()
        dernier = self._dernier_fichier.get(slug)
        if dernier and projet_du_fichier(dernier, racine) == slug and Path(dernier).is_file():
            return dernier, False
        defaut = fichier_par_defaut(slug, racine)
        return str(defaut), not defaut.is_file()

    # -- les gestes

    async def assurer(self, slug: str) -> dict:
        """La scene de `slug` est ouverte au retour, ou `Occupe` / `EchecScene` sans rien changer."""
        if not projets_atelier.slug_valide(slug):
            raise ValueError(f"projet invalide : {slug!r}")
        async with self._verrou:
            self._charger()
            racine = self._racine_fn()
            etat = await self._etat()
            proprio = projet_du_fichier(etat.fichier, racine)
            if proprio == slug:
                self._toucher(slug, etat.fichier)
                return {"projet": slug, "fichier": etat.fichier, "bascule": False}

            if proprio is not None:
                ecoule = self._horloge() - self._activite.get(proprio, 0.0)
                reste = self._bail_fn() - ecoule
                if reste > 0:
                    raise Occupe(proprio, int(reste) + 1)

            enregistrer = etat.fichier if (proprio is not None and etat.modifie) else None
            copier_vers = None
            if proprio is None and etat.modifie:
                horodatage = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                origine = Path(etat.fichier).stem if etat.fichier else "sans-titre"
                copier_vers = str(self._sans_projet_fn() / f"{origine}-avant-{slug}-{horodatage}.blend")
            ouvrir, creer = self._fichier_du_projet(slug)

            brut = await self._appeler(
                code_bascule(enregistrer=enregistrer, copier_vers=copier_vers, ouvrir=ouvrir, creer=creer)
            ) or {}
            ouvert = str(brut.get("fichier") or "")
            self._fichier_connu = ouvert
            if ouvert != ouvrir:
                raise EchecScene(f"Blender a ouvert {ouvert!r} au lieu de {ouvrir!r}")
            self._ecrite = False
            if proprio is not None:
                self._dernier_fichier[proprio] = etat.fichier
            self._toucher(slug, ouvert)
            return {
                "projet": slug,
                "fichier": ouvert,
                "bascule": True,
                "cree": creer,
                "quittee": etat.fichier or None,
                "enregistree": enregistrer,
                "copiee_vers": copier_vers,
            }

    async def noter_ecriture(self) -> None:
        """Un outil appele sans projet a pu changer la scene ouverte."""
        async with self._verrou:
            self._charger()
            if not self._ecrite:
                self._ecrite = True
                self._ecrire()

    async def apres_appel(self, slug: str, *, ecriture: bool = True) -> None:
        """Un outil du projet vient de travailler : il garde la main, et son fichier est retenu.

        `ecriture` : l'outil a pu changer la scene ; elle reste a enregistrer.
        """
        async with self._verrou:
            self._charger()
            self._ecrite = self._ecrite or ecriture
            try:
                etat = await self._etat()
            except EchecScene:
                self._toucher(slug)
                return
            if projet_du_fichier(etat.fichier, self._racine_fn()) == slug:
                self._toucher(slug, etat.fichier)
            else:
                self._toucher(slug)

    async def enregistrer_si_modifiee(self, slug: str | None = None) -> str | None:
        """Enregistre la scene ouverte dans son fichier si elle appartient a un projet
        (a `slug` s'il est donne) et a change. Rend le fichier enregistre, ou None."""
        async with self._verrou:
            self._charger()
            etat = await self._etat()
            proprio = projet_du_fichier(etat.fichier, self._racine_fn())
            if proprio is None or (slug is not None and proprio != slug) or not etat.modifie:
                return None
            if await self._appeler(code_enregistrer(etat.fichier)):
                if self._ecrite:
                    self._ecrite = False
                    self._ecrire()
                return etat.fichier
            return None
