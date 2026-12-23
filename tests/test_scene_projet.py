"""Une scene par projet dans le Blender partage : ouvrir, ne rien ecraser, enregistrer.

Le code que la garde envoie est reellement execute, contre un faux `bpy` qui
ecrit de vrais fichiers : ce qui est teste, c'est ce que Blender ferait.
"""

import asyncio
import sys
import types
from pathlib import Path

import pytest

from src import scene_projet as sp


class FauxBlender:
    """Un Blender minimal : une scene ouverte (un contenu), un fichier, un drapeau 'modifie'."""

    def __init__(self, fichier: str = "", contenu: str = "", modifie: bool = False):
        self.fichier = fichier
        self.contenu = contenu
        self.modifie = modifie
        self.codes: list[str] = []
        self.echouer_enregistrement = False
        faux = self

        class Data:
            @property
            def filepath(self):
                return faux.fichier

            @property
            def is_dirty(self):
                return faux.modifie

        class Wm:
            @staticmethod
            def save_as_mainfile(filepath, copy=False):
                if faux.echouer_enregistrement:
                    raise RuntimeError("disque plein")
                Path(filepath).write_text(faux.contenu, encoding="utf-8")
                if not copy:
                    faux.fichier = filepath
                    faux.modifie = False

            @staticmethod
            def save_mainfile():
                Wm.save_as_mainfile(faux.fichier)

            @staticmethod
            def open_mainfile(filepath):
                faux.contenu = Path(filepath).read_text(encoding="utf-8")
                faux.fichier = filepath
                faux.modifie = False

            @staticmethod
            def read_homefile(use_empty=False):
                faux.contenu = "scene vide"
                faux.fichier = ""
                faux.modifie = False

        self.bpy = types.SimpleNamespace(data=Data(), ops=types.SimpleNamespace(wm=Wm))

    async def executer(self, code: str) -> dict:
        self.codes.append(code)
        espace = {"result": None}
        ancien = sys.modules.get("bpy")
        sys.modules["bpy"] = self.bpy
        try:
            exec(code, espace)
        except Exception as e:  # comme l'API de Blender
            return {"success": False, "error": f"{type(e).__name__}: {e}"}
        finally:
            if ancien is None:
                sys.modules.pop("bpy", None)
            else:
                sys.modules["bpy"] = ancien
        return {"success": True, "result": espace.get("result")}

    def travailler(self, contenu: str) -> None:
        """Ce qu'un agent ou la personne fait dans la scene ouverte."""
        self.contenu = contenu
        self.modifie = True


    def scripter(self, contenu: str) -> None:
        """Un script `bpy.data` : la scene change, le drapeau 'modifie' de Blender ne bouge pas."""
        self.contenu = contenu


class Horloge:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


@pytest.fixture
def monde(tmp_path):
    racine = tmp_path / "atelier"
    racine.mkdir()
    sans_projet = tmp_path / "scenes"
    blender = FauxBlender(fichier=str(tmp_path / "ancien.blend"), contenu="ancienne scene")
    (tmp_path / "ancien.blend").write_text("ancienne scene", encoding="utf-8")
    horloge = Horloge()
    garde = sp.GardeScene(
        blender.executer,
        horloge=horloge,
        racine_fn=lambda: racine,
        sans_projet_fn=lambda: sans_projet,
        bail_fn=lambda: 600,
    )
    return types.SimpleNamespace(
        racine=racine, sans_projet=sans_projet, blender=blender, horloge=horloge, garde=garde, tmp=tmp_path
    )


def lancer(coro):
    return asyncio.run(coro)


# ── Ouvrir la scene du projet ────────────────────────────────────────────────

def test_premier_appel_cree_la_scene_du_projet(monde):
    r = lancer(monde.garde.assurer("bati-3d"))
    attendu = monde.racine / "bati-3d" / "bati-3d.blend"
    assert r["bascule"] and r["cree"]
    assert monde.blender.fichier == str(attendu)
    assert attendu.read_text(encoding="utf-8") == "scene vide"


def test_scene_existante_rouverte(monde):
    dossier = monde.racine / "bati-3d"
    dossier.mkdir()
    (dossier / "bati-3d.blend").write_text("maquette du quartier", encoding="utf-8")
    lancer(monde.garde.assurer("bati-3d"))
    assert monde.blender.contenu == "maquette du quartier"


def test_deja_ouverte_rien_ne_bascule(monde):
    lancer(monde.garde.assurer("bati-3d"))
    monde.blender.travailler("travail en cours")
    r = lancer(monde.garde.assurer("bati-3d"))
    assert r["bascule"] is False
    assert monde.blender.contenu == "travail en cours" and monde.blender.modifie


# ── Ne rien ecraser ──────────────────────────────────────────────────────────

def test_scene_d_un_autre_projet_enregistree_avant_de_basculer(monde):
    lancer(monde.garde.assurer("projet-a"))
    monde.blender.travailler("travail de A")
    monde.horloge.t += 601
    lancer(monde.garde.assurer("projet-b"))
    assert (monde.racine / "projet-a" / "projet-a.blend").read_text(encoding="utf-8") == "travail de A"
    assert monde.blender.fichier == str(monde.racine / "projet-b" / "projet-b.blend")


def test_projet_actif_garde_la_main(monde):
    lancer(monde.garde.assurer("projet-a"))
    monde.blender.travailler("travail de A")
    monde.horloge.t += 30
    with pytest.raises(sp.Occupe) as exc:
        lancer(monde.garde.assurer("projet-b"))
    assert exc.value.projet == "projet-a"
    assert 560 <= exc.value.reessayer_dans_s <= 571
    # Rien n'a bouge : A est toujours ouvert, son travail non enregistre intact.
    assert monde.blender.fichier == str(monde.racine / "projet-a" / "projet-a.blend")
    assert monde.blender.contenu == "travail de A" and monde.blender.modifie


def test_chaque_appel_du_projet_prolonge_sa_main(monde):
    lancer(monde.garde.assurer("projet-a"))
    monde.horloge.t += 500
    lancer(monde.garde.apres_appel("projet-a"))
    monde.horloge.t += 500
    with pytest.raises(sp.Occupe):
        lancer(monde.garde.assurer("projet-b"))


def test_scene_sans_projet_modifiee_copiee_sans_toucher_l_original(monde):
    monde.blender.travailler("retouches non enregistrees")
    r = lancer(monde.garde.assurer("bati-3d"))
    copies = list(monde.sans_projet.glob("ancien-avant-bati-3d-*.blend"))
    assert len(copies) == 1 and r["copiee_vers"] == str(copies[0])
    assert copies[0].read_text(encoding="utf-8") == "retouches non enregistrees"
    assert (monde.tmp / "ancien.blend").read_text(encoding="utf-8") == "ancienne scene"


def test_scene_sans_projet_intacte_pas_de_copie(monde):
    lancer(monde.garde.assurer("bati-3d"))
    assert not monde.sans_projet.exists()


def test_echec_d_enregistrement_rien_ne_bascule(monde):
    lancer(monde.garde.assurer("projet-a"))
    monde.blender.travailler("travail de A")
    monde.horloge.t += 601
    monde.blender.echouer_enregistrement = True
    with pytest.raises(sp.EchecScene):
        lancer(monde.garde.assurer("projet-b"))
    assert monde.blender.fichier == str(monde.racine / "projet-a" / "projet-a.blend")
    assert monde.blender.contenu == "travail de A"
    assert not (monde.racine / "projet-b").exists()


def test_retour_au_dernier_fichier_du_projet(monde):
    # L'agent de A a enregistre une variante : c'est elle qu'on retrouve.
    lancer(monde.garde.assurer("projet-a"))
    variante = monde.racine / "projet-a" / "variante.blend"
    monde.blender.travailler("variante de A")
    lancer(monde.blender.executer(f"import bpy\nbpy.ops.wm.save_as_mainfile(filepath={str(variante)!r})\n"))
    lancer(monde.garde.apres_appel("projet-a"))
    monde.horloge.t += 601
    lancer(monde.garde.assurer("projet-b"))
    monde.horloge.t += 601
    lancer(monde.garde.assurer("projet-a"))
    assert monde.blender.fichier == str(variante)
    assert monde.blender.contenu == "variante de A"


def test_l_etat_survit_a_un_redemarrage(monde):
    lancer(monde.garde.assurer("projet-a"))
    autre = sp.GardeScene(
        monde.blender.executer,
        horloge=monde.horloge,
        racine_fn=lambda: monde.racine,
        sans_projet_fn=lambda: monde.sans_projet,
        bail_fn=lambda: 600,
    )
    monde.horloge.t += 10
    with pytest.raises(sp.Occupe):
        lancer(autre.assurer("projet-b"))


def test_slug_invalide_refuse(monde):
    with pytest.raises(ValueError):
        lancer(monde.garde.assurer("../etc"))


# ── Enregistrer ──────────────────────────────────────────────────────────────

def test_enregistrer_si_modifiee(monde):
    lancer(monde.garde.assurer("bati-3d"))
    monde.blender.travailler("toits drapes")
    fichier = lancer(monde.garde.enregistrer_si_modifiee("bati-3d"))
    assert fichier == str(monde.racine / "bati-3d" / "bati-3d.blend")
    assert Path(fichier).read_text(encoding="utf-8") == "toits drapes"
    assert lancer(monde.garde.enregistrer_si_modifiee("bati-3d")) is None


def test_enregistrer_ne_touche_pas_un_autre_projet_ni_une_scene_sans_projet(monde):
    monde.blender.travailler("retouches")
    assert lancer(monde.garde.enregistrer_si_modifiee()) is None
    assert (monde.tmp / "ancien.blend").read_text(encoding="utf-8") == "ancienne scene"
    lancer(monde.garde.assurer("projet-a"))
    monde.blender.travailler("travail de A")
    assert lancer(monde.garde.enregistrer_si_modifiee("projet-b")) is None


def test_le_travail_d_un_script_est_enregistre_sans_drapeau_de_blender(monde):
    # Vu le 23/12 : une centaine d'objets poses par des scripts, `is_dirty` faux,
    # aucun enregistrement en 50 minutes.
    lancer(monde.garde.assurer("bati-3d"))
    monde.blender.scripter("colonnade")
    lancer(monde.garde.apres_appel("bati-3d"))
    fichier = lancer(monde.garde.enregistrer_si_modifiee("bati-3d"))
    assert fichier and Path(fichier).read_text(encoding="utf-8") == "colonnade"
    assert lancer(monde.garde.enregistrer_si_modifiee("bati-3d")) is None


def test_le_travail_d_un_script_survit_au_changement_de_projet(monde):
    lancer(monde.garde.assurer("projet-a"))
    monde.blender.scripter("colonnade")
    lancer(monde.garde.apres_appel("projet-a"))
    monde.horloge.t += 601
    lancer(monde.garde.assurer("projet-b"))
    assert (monde.racine / "projet-a" / "projet-a.blend").read_text(encoding="utf-8") == "colonnade"
    # La scene ouverte ensuite n'a rien a enregistrer.
    assert lancer(monde.garde.enregistrer_si_modifiee()) is None


def test_un_appel_de_lecture_ne_fait_rien_enregistrer(monde):
    lancer(monde.garde.assurer("bati-3d"))
    lancer(monde.garde.apres_appel("bati-3d", ecriture=False))
    assert lancer(monde.garde.enregistrer_si_modifiee("bati-3d")) is None


def test_un_script_sans_projet_est_copie_avant_la_bascule(monde):
    monde.blender.scripter("essai sans projet")
    lancer(monde.garde.noter_ecriture())
    r = lancer(monde.garde.assurer("bati-3d"))
    assert Path(r["copiee_vers"]).read_text(encoding="utf-8") == "essai sans projet"


def test_l_ecriture_a_enregistrer_survit_a_un_redemarrage(monde):
    lancer(monde.garde.assurer("bati-3d"))
    monde.blender.scripter("colonnade")
    lancer(monde.garde.apres_appel("bati-3d"))
    autre = sp.GardeScene(
        monde.blender.executer,
        horloge=monde.horloge,
        racine_fn=lambda: monde.racine,
        sans_projet_fn=lambda: monde.sans_projet,
        bail_fn=lambda: 600,
    )
    fichier = lancer(autre.enregistrer_si_modifiee("bati-3d"))
    assert fichier and Path(fichier).read_text(encoding="utf-8") == "colonnade"


def test_un_enregistrement_rate_reste_a_faire(monde):
    lancer(monde.garde.assurer("bati-3d"))
    monde.blender.scripter("colonnade")
    lancer(monde.garde.apres_appel("bati-3d"))
    monde.blender.echouer_enregistrement = True
    with pytest.raises(sp.EchecScene):
        lancer(monde.garde.enregistrer_si_modifiee("bati-3d"))
    monde.blender.echouer_enregistrement = False
    assert lancer(monde.garde.enregistrer_si_modifiee("bati-3d"))


@pytest.mark.parametrize("outil,ecrit", [
    ("execute_python", True), ("create_object", True), ("undo", True), ("outil_inconnu", True),
    ("get_scene_info", False), ("get_screenshot", False), ("list_objects", False),
])
def test_quels_outils_ecrivent(outil, ecrit):
    assert sp.outil_ecrit(outil) is ecrit


# ── Le fichier d'un projet ───────────────────────────────────────────────────

def test_projet_du_fichier(tmp_path):
    assert sp.projet_du_fichier(str(tmp_path / "bati-3d" / "x.blend"), tmp_path) == "bati-3d"
    assert sp.projet_du_fichier(str(tmp_path / "bati-3d" / "rendus" / "x.blend"), tmp_path) == "bati-3d"
    assert sp.projet_du_fichier(str(tmp_path / "x.blend"), tmp_path) is None
    assert sp.projet_du_fichier(str(tmp_path / "bati-3d" / "x.png"), tmp_path) is None
    assert sp.projet_du_fichier(str(tmp_path.parent / "ailleurs" / "x.blend"), tmp_path) is None
    assert sp.projet_du_fichier("", tmp_path) is None
