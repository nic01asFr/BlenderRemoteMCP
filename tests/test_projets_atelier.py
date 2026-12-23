"""Le contrat de l'Atelier pour les applications de bureau, cote Blender.

Contrat : `docs/vision/apps-bureau-contrat.md` du depot atelier-sspcloud.

  - `GET  /v1/projets/{slug}/fichiers`           liste {chemin, taille, sha256}
  - `GET  /v1/projets/{slug}/fichiers/{chemin}`  le contenu, en flux, avec X-Sha256
  - `PUT  /v1/projets/{slug}/fichiers/{chemin}`  ecrit en flux ; X-Sha256 verifie
  - `X-Atelier-Projet: <slug>` sur une requete MCP : le service travaille dans
    le dossier de ce projet.

Ces tests tournent sans Blender : les appels a l'instance sont interceptes.
"""

import hashlib
import json
import os
import tempfile
import uuid
from pathlib import Path

import pytest

os.environ.setdefault("AUTH_DATA_FILE", str(Path(tempfile.mkdtemp()) / "auth_test.json"))

from fastapi import FastAPI, Request  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from src import projets_atelier as pa  # noqa: E402


def _sha(donnees: bytes) -> str:
    return hashlib.sha256(donnees).hexdigest()


# ── Le dossier d'un projet ───────────────────────────────────────────────────

@pytest.mark.parametrize("slug", ["bati-3d", "a", "projet2", "x" * 100])
def test_slug_valide(slug):
    assert pa.slug_valide(slug)


@pytest.mark.parametrize("slug", ["", "-a", "A", "a_b", "a/b", "..", "a.b", "x" * 101, None, 3])
def test_slug_refuse(slug):
    assert not pa.slug_valide(slug)


def test_dossier_du_projet_sous_la_racine(tmp_path):
    assert pa.dossier_du_projet("bati-3d", tmp_path) == tmp_path / "bati-3d"


def test_dossier_du_projet_refuse_un_slug_invalide(tmp_path):
    with pytest.raises(ValueError):
        pa.dossier_du_projet("../etc", tmp_path)


@pytest.mark.parametrize("chemin", ["", "/abs", "C:/x", "a/../b", "./a", "a//b", "a\\b", "a\x00b", "..", "a/."])
def test_chemin_refuse(chemin):
    with pytest.raises(pa.CheminRefuse):
        pa.chemin_sur(chemin)


def test_chemin_accepte():
    assert pa.chemin_sur("rendus/vue 1.png") == "rendus/vue 1.png"


# ── L'echange de fichiers, sur une application minimale ──────────────────────

JETON = "jeton-de-test"


@pytest.fixture
def racine(tmp_path):
    return tmp_path / "atelier"


@pytest.fixture
def client(racine):
    async def authentifier(request: Request) -> bool:
        return request.headers.get("Authorization") == f"Bearer {JETON}"

    app = FastAPI()
    app.include_router(pa.routeur(authentifier, lambda: racine))
    return TestClient(app)


AUTH = {"Authorization": f"Bearer {JETON}"}


def test_echange_exige_le_jeton(client):
    assert client.get("/v1/projets/p1/fichiers").status_code == 401
    assert client.get("/v1/projets/p1/fichiers", headers={"Authorization": "Bearer faux"}).status_code == 401
    assert client.put("/v1/projets/p1/fichiers/a.txt", content=b"x").status_code == 401


def test_liste_vide_sans_creer_le_dossier(client, racine):
    r = client.get("/v1/projets/p1/fichiers", headers=AUTH)
    assert r.status_code == 200
    assert r.json() == {"fichiers": []}
    assert not (racine / "p1").exists()


def test_slug_invalide_refuse(client):
    assert client.get("/v1/projets/A_B/fichiers", headers=AUTH).status_code == 404


def test_depot_puis_liste_puis_lecture(client, racine):
    donnees = b"import bpy\nresult = 1\n"
    r = client.put(
        "/v1/projets/p1/fichiers/scripts/batir.py",
        headers={**AUTH, "X-Sha256": _sha(donnees)},
        content=donnees,
    )
    assert r.status_code == 201, r.text
    assert (racine / "p1" / "scripts" / "batir.py").read_bytes() == donnees

    liste = client.get("/v1/projets/p1/fichiers", headers=AUTH).json()["fichiers"]
    assert liste == [{"chemin": "scripts/batir.py", "taille": len(donnees), "sha256": _sha(donnees)}]

    lu = client.get("/v1/projets/p1/fichiers/scripts/batir.py", headers=AUTH)
    assert lu.status_code == 200
    assert lu.content == donnees
    assert lu.headers["x-sha256"] == _sha(donnees)


def test_depot_remplace_un_fichier_existant(client, racine):
    for contenu in (b"v1", b"version 2"):
        r = client.put(
            "/v1/projets/p1/fichiers/a.txt", headers={**AUTH, "X-Sha256": _sha(contenu)}, content=contenu
        )
        assert r.status_code == 201
    assert (racine / "p1" / "a.txt").read_bytes() == b"version 2"


def test_depot_avec_un_sha_faux_ne_laisse_rien(client, racine):
    r = client.put(
        "/v1/projets/p1/fichiers/a.txt", headers={**AUTH, "X-Sha256": "0" * 64}, content=b"contenu"
    )
    assert r.status_code == 422
    assert not (racine / "p1" / "a.txt").exists()
    restes = [p.name for p in (racine / "p1").rglob("*")] if (racine / "p1").exists() else []
    assert restes == []


def test_depot_sans_sha_refuse(client, racine):
    r = client.put("/v1/projets/p1/fichiers/a.txt", headers=AUTH, content=b"contenu")
    assert r.status_code == 400
    assert not (racine / "p1" / "a.txt").exists()


def test_depot_ne_garde_pas_l_ancien_contenu_si_le_sha_est_faux(client, racine):
    client.put("/v1/projets/p1/fichiers/a.txt", headers={**AUTH, "X-Sha256": _sha(b"bon")}, content=b"bon")
    r = client.put("/v1/projets/p1/fichiers/a.txt", headers={**AUTH, "X-Sha256": "1" * 64}, content=b"mauvais")
    assert r.status_code == 422
    assert (racine / "p1" / "a.txt").read_bytes() == b"bon"


@pytest.mark.parametrize("chemin", ["..%2Fsecret", "a/..%2F..%2Fx", "%2Fetc%2Fpasswd", "a%5Cb"])
def test_chemins_hors_du_projet_refuses(client, racine, chemin):
    r = client.put(f"/v1/projets/p1/fichiers/{chemin}", headers={**AUTH, "X-Sha256": _sha(b"x")}, content=b"x")
    assert r.status_code in (400, 404)
    assert not any(p.is_file() for p in racine.parent.rglob("*") if racine not in p.parents)


def test_lecture_d_un_fichier_absent(client):
    assert client.get("/v1/projets/p1/fichiers/absent.txt", headers=AUTH).status_code == 404


def test_lecture_d_un_dossier_refusee(client, racine):
    (racine / "p1" / "sous").mkdir(parents=True)
    assert client.get("/v1/projets/p1/fichiers/sous", headers=AUTH).status_code == 404


def _lien_possible(tmp_path) -> bool:
    try:
        (tmp_path / "_essai_lien").symlink_to(tmp_path)
        (tmp_path / "_essai_lien").unlink()
        return True
    except OSError:
        return False


def test_un_lien_vers_l_exterieur_n_est_ni_liste_ni_lu(client, racine, tmp_path):
    if not _lien_possible(tmp_path):
        pytest.skip("liens symboliques non permis ici")
    dehors = tmp_path / "dehors.txt"
    dehors.write_text("secret")
    (racine / "p1").mkdir(parents=True)
    (racine / "p1" / "lien.txt").symlink_to(dehors)
    (racine / "p1" / "dossier_lien").symlink_to(tmp_path)
    liste = client.get("/v1/projets/p1/fichiers", headers=AUTH).json()["fichiers"]
    assert liste == []
    for chemin in ("lien.txt", "dossier_lien/dehors.txt"):
        r = client.get(f"/v1/projets/p1/fichiers/{chemin}", headers=AUTH)
        assert r.status_code in (400, 404)
        assert b"secret" not in r.content


def test_un_depot_par_un_lien_vers_l_exterieur_est_refuse(client, racine, tmp_path):
    if not _lien_possible(tmp_path):
        pytest.skip("liens symboliques non permis ici")
    dehors = tmp_path / "dehors"
    dehors.mkdir()
    (racine / "p1").mkdir(parents=True)
    (racine / "p1" / "sortie").symlink_to(dehors)
    r = client.put(
        "/v1/projets/p1/fichiers/sortie/x.txt", headers={**AUTH, "X-Sha256": _sha(b"x")}, content=b"x"
    )
    assert r.status_code in (400, 404)
    assert not (dehors / "x.txt").exists()


def test_les_fichiers_provisoires_ne_sont_pas_listes(client, racine):
    (racine / "p1").mkdir(parents=True)
    (racine / "p1" / f"{pa.PREFIXE_PROVISOIRE}abc").write_bytes(b"en cours")
    assert client.get("/v1/projets/p1/fichiers", headers=AUTH).json() == {"fichiers": []}


def test_depot_trop_gros_refuse(client, racine, monkeypatch):
    monkeypatch.setattr(pa, "DEPOT_MAX_OCTETS", 10)
    donnees = b"x" * 11
    r = client.put("/v1/projets/p1/fichiers/a.bin", headers={**AUTH, "X-Sha256": _sha(donnees)}, content=donnees)
    assert r.status_code == 413
    assert not (racine / "p1" / "a.bin").exists()


def test_empreinte_recalculee_quand_le_fichier_change(client, racine):
    (racine / "p1").mkdir(parents=True)
    f = racine / "p1" / "a.txt"
    f.write_bytes(b"un")
    premier = client.get("/v1/projets/p1/fichiers", headers=AUTH).json()["fichiers"][0]["sha256"]
    f.write_bytes(b"deux, plus long")
    second = client.get("/v1/projets/p1/fichiers", headers=AUTH).json()["fichiers"][0]["sha256"]
    assert premier == _sha(b"un")
    assert second == _sha(b"deux, plus long")


# ── Le projet porte par l'en-tete, dans le serveur MCP ───────────────────────

@pytest.fixture(scope="module")
def serveur():
    import main_mcp

    return main_mcp


@pytest.fixture(scope="module")
def client_mcp(serveur):
    return TestClient(serveur.app)


@pytest.fixture(scope="module")
def cle(client_mcp):
    r = client_mcp.post(
        "/api/auth/register",
        json={"email": f"projets-{uuid.uuid4().hex[:8]}@example.com", "password": "motdepasse"},
    )
    assert r.status_code == 200, r.text
    return r.json()["api_key"]


@pytest.fixture
def appels(serveur, monkeypatch, tmp_path):
    vus = []

    async def faux_call_blender(user_id, endpoint, method="GET", data=None):
        vus.append((endpoint, method, data))
        if endpoint == "/api/objects":
            return []
        return {"success": True, "result": "ok"}

    monkeypatch.setattr(serveur, "_call_blender", faux_call_blender)
    monkeypatch.setattr(pa, "RACINE_PAR_DEFAUT", str(tmp_path / "atelier"))
    monkeypatch.delenv("ATELIER_PROJETS_RACINE", raising=False)
    return vus


def _outil(client_mcp, cle, nom, arguments, projet=None):
    h = {"Authorization": f"Bearer {cle}", "Content-Type": "application/json", "Accept": "application/json"}
    if projet is not None:
        h[pa.ENTETE_PROJET] = projet
    return client_mcp.post(
        "/mcp",
        headers=h,
        json={"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": nom, "arguments": arguments}},
    )


def test_sans_en_tete_le_comportement_reste_celui_d_avant(client_mcp, cle, appels):
    r = _outil(client_mcp, cle, "save_project", {"name": "scene"})
    assert r.status_code == 200, r.text
    assert appels[-1] == ("/api/save", "POST", {"filepath": "/projects/scene.blend"})
    _outil(client_mcp, cle, "execute_python", {"code": "result = 2"})
    assert appels[-1][2] == {"code": "result = 2"}


def test_avec_en_tete_la_sauvegarde_va_dans_le_dossier_du_projet(client_mcp, cle, appels, tmp_path):
    r = _outil(client_mcp, cle, "save_project", {"name": "scene"}, projet="bati-3d")
    assert r.status_code == 200, r.text
    attendu = str(tmp_path / "atelier" / "bati-3d" / "scene.blend")
    assert appels[-1] == ("/api/save", "POST", {"filepath": attendu})
    assert (tmp_path / "atelier" / "bati-3d").is_dir()


def test_avec_en_tete_le_chargement_lit_le_dossier_du_projet(client_mcp, cle, appels, tmp_path):
    _outil(client_mcp, cle, "load_project", {"name": "scene"}, projet="bati-3d")
    assert ("/api/load", "POST", {"filepath": str(tmp_path / "atelier" / "bati-3d" / "scene.blend")}) in appels


def test_avec_en_tete_le_code_python_part_du_dossier_du_projet(client_mcp, cle, appels, tmp_path):
    _outil(client_mcp, cle, "execute_python", {"code": "result = 2"}, projet="bati-3d")
    code = appels[-1][2]["code"]
    dossier = str(tmp_path / "atelier" / "bati-3d")
    # Une seule ligne ajoutee devant le code : les numeros de ligne des erreurs
    # ne decalent que d'une.
    premiere, reste = code.split("\n", 1)
    assert reste == "result = 2"
    assert "PROJET_DIR" in premiere and repr(dossier) in premiere
    # Blender est partage : son repertoire courant ne doit pas suivre le
    # dernier projet, sinon un appel sans projet ecrirait chez lui.
    assert "chdir" not in premiere
    ns = {}
    ancien = os.getcwd()
    exec(premiere, ns)
    assert ns["PROJET_DIR"] == dossier
    assert os.getcwd() == ancien
    assert Path(dossier).is_dir()


def test_avec_en_tete_la_liste_des_sauvegardes_lit_le_dossier_du_projet(client_mcp, cle, appels, tmp_path):
    _outil(client_mcp, cle, "list_projects", {}, projet="bati-3d")
    code = appels[-1][2]["code"]
    assert repr(str(tmp_path / "atelier" / "bati-3d")) in code
    assert "'/projects'" not in code


def test_un_en_tete_projet_invalide_est_refuse(client_mcp, cle, appels):
    r = _outil(client_mcp, cle, "save_project", {"name": "scene"}, projet="../etc")
    assert r.status_code == 400
    assert appels == []


def test_le_projet_ne_fuit_pas_d_une_requete_a_l_autre(client_mcp, cle, appels):
    _outil(client_mcp, cle, "save_project", {"name": "a"}, projet="bati-3d")
    _outil(client_mcp, cle, "save_project", {"name": "b"})
    assert appels[-1] == ("/api/save", "POST", {"filepath": "/projects/b.blend"})


def test_le_nom_de_sauvegarde_ne_sort_pas_du_dossier_du_projet(client_mcp, cle, appels):
    r = _outil(client_mcp, cle, "save_project", {"name": "../../evasion"}, projet="bati-3d")
    corps = json.dumps(r.json())
    assert "Error" in corps or "error" in corps
    assert not any(e == "/api/save" for e, _, _ in appels)


# ── Une scene par projet dans le Blender partage (mode mono) ─────────────────

@pytest.fixture
def blender_mono(serveur, appels, monkeypatch, tmp_path):
    """Le serveur en mode mono : la garde travaille sur un faux Blender qui ecrit de vrais fichiers."""
    from src import scene_projet
    from test_scene_projet import FauxBlender

    ancien = tmp_path / "ancien.blend"
    ancien.write_text("ancienne scene", encoding="utf-8")
    faux = FauxBlender(fichier=str(ancien), contenu="ancienne scene")
    monkeypatch.setenv("ATELIER_SCENES_SANS_PROJET", str(tmp_path / "scenes"))
    monkeypatch.setattr(serveur, "_garde_scene", scene_projet.GardeScene(faux.executer))
    return faux


def test_un_outil_du_projet_ouvre_la_scene_du_projet(client_mcp, cle, appels, blender_mono, tmp_path):
    r = _outil(client_mcp, cle, "list_objects", {}, projet="bati-3d")
    assert r.status_code == 200, r.text
    assert blender_mono.fichier == str(tmp_path / "atelier" / "bati-3d" / "bati-3d.blend")
    assert ("/api/objects", "GET", None) in appels


def test_un_projet_actif_n_est_pas_ecrase_par_un_autre(client_mcp, cle, appels, blender_mono, tmp_path):
    _outil(client_mcp, cle, "list_objects", {}, projet="projet-a")
    blender_mono.travailler("travail de A")
    appels.clear()
    r = _outil(client_mcp, cle, "save_project", {"name": "b"}, projet="projet-b")
    assert r.status_code == 200
    resultat = r.json()["result"]
    assert resultat["isError"] is True
    assert "projet-a" in resultat["content"][0]["text"]
    # L'outil n'a pas tourne, la scene de A est intacte et toujours ouverte.
    assert appels == []
    assert blender_mono.fichier == str(tmp_path / "atelier" / "projet-a" / "projet-a.blend")
    assert blender_mono.contenu == "travail de A" and blender_mono.modifie


def test_sans_en_tete_la_garde_ne_bascule_pas(client_mcp, cle, appels, blender_mono, tmp_path):
    _outil(client_mcp, cle, "list_objects", {})
    assert blender_mono.fichier == str(tmp_path / "ancien.blend")


def test_la_liste_du_dossier_enregistre_d_abord_la_scene(client_mcp, cle, appels, blender_mono, tmp_path):
    _outil(client_mcp, cle, "list_objects", {}, projet="bati-3d")
    blender_mono.travailler("toits drapes")
    r = client_mcp.get("/v1/projets/bati-3d/fichiers", headers={"Authorization": f"Bearer {cle}"})
    assert r.status_code == 200
    scene = tmp_path / "atelier" / "bati-3d" / "bati-3d.blend"
    assert scene.read_text(encoding="utf-8") == "toits drapes"
    assert {"chemin": "bati-3d.blend", "taille": len(b"toits drapes"), "sha256": _sha(b"toits drapes")} in r.json()[
        "fichiers"
    ]


def test_le_travail_d_un_script_est_enregistre_avant_la_liste(client_mcp, cle, appels, blender_mono, tmp_path):
    # Blender ne se dit pas modifie apres un script : la garde s'en souvient pour lui.
    _outil(client_mcp, cle, "execute_python", {"code": "result = 1"}, projet="bati-3d")
    blender_mono.scripter("colonnade")
    client_mcp.get("/v1/projets/bati-3d/fichiers", headers={"Authorization": f"Bearer {cle}"})
    scene = tmp_path / "atelier" / "bati-3d" / "bati-3d.blend"
    assert scene.read_text(encoding="utf-8") == "colonnade"


def test_la_liste_sans_enregistrer_ne_derange_pas_blender(client_mcp, cle, appels, blender_mono, tmp_path):
    _outil(client_mcp, cle, "execute_python", {"code": "result = 1"}, projet="bati-3d")
    blender_mono.scripter("colonnade")
    blender_mono.codes.clear()
    r = client_mcp.get(
        "/v1/projets/bati-3d/fichiers", params={"enregistrer": "non"}, headers={"Authorization": f"Bearer {cle}"}
    )
    assert r.status_code == 200 and [f["chemin"] for f in r.json()["fichiers"]] == ["bati-3d.blend"]
    assert blender_mono.codes == []
    scene = tmp_path / "atelier" / "bati-3d" / "bati-3d.blend"
    assert scene.read_text(encoding="utf-8") == "scene vide"


def test_un_script_sans_projet_n_est_pas_perdu(client_mcp, cle, appels, blender_mono, tmp_path):
    _outil(client_mcp, cle, "execute_python", {"code": "result = 1"})
    blender_mono.scripter("essai sans projet")
    _outil(client_mcp, cle, "list_objects", {}, projet="bati-3d")
    copies = list((tmp_path / "scenes").glob("ancien-avant-bati-3d-*.blend"))
    assert [c.read_text(encoding="utf-8") for c in copies] == ["essai sans projet"]


def test_deposer_sur_la_scene_ouverte_est_refuse(client_mcp, cle, appels, blender_mono, tmp_path):
    _outil(client_mcp, cle, "list_objects", {}, projet="bati-3d")
    blender_mono.travailler("travail en cours")
    donnees = b"une autre version"
    r = client_mcp.put(
        "/v1/projets/bati-3d/fichiers/bati-3d.blend",
        headers={"Authorization": f"Bearer {cle}", "X-Sha256": _sha(donnees)},
        content=donnees,
    )
    assert r.status_code == 409
    assert blender_mono.contenu == "travail en cours"
    assert (tmp_path / "atelier" / "bati-3d" / "bati-3d.blend").read_text(encoding="utf-8") == "scene vide"


def test_ouvrir_un_projet_par_la_route(client_mcp, cle, appels, blender_mono, tmp_path):
    assert client_mcp.post("/v1/projets/bati-3d/ouvrir").status_code == 401
    r = client_mcp.post("/v1/projets/bati-3d/ouvrir", headers={"Authorization": f"Bearer {cle}"})
    assert r.status_code == 200, r.text
    assert r.json()["fichier"] == str(tmp_path / "atelier" / "bati-3d" / "bati-3d.blend")
    blender_mono.travailler("travail de bati-3d")
    r = client_mcp.post("/v1/projets/autre/ouvrir", headers={"Authorization": f"Bearer {cle}"})
    assert r.status_code == 409
    assert r.json()["occupe_par"] == "bati-3d"


def test_l_echange_est_branche_sur_le_serveur_avec_sa_cle(client_mcp, cle, appels, tmp_path):
    assert client_mcp.get("/v1/projets/bati-3d/fichiers").status_code == 401
    donnees = b"hello"
    r = client_mcp.put(
        "/v1/projets/bati-3d/fichiers/entree.txt",
        headers={"Authorization": f"Bearer {cle}", "X-Sha256": _sha(donnees)},
        content=donnees,
    )
    assert r.status_code == 201, r.text
    assert (tmp_path / "atelier" / "bati-3d" / "entree.txt").read_bytes() == donnees
    liste = client_mcp.get("/v1/projets/bati-3d/fichiers", headers={"Authorization": f"Bearer {cle}"})
    assert liste.json()["fichiers"][0]["chemin"] == "entree.txt"
