"""La sante de Blender pendant qu'un script tourne.

Un script long occupe le thread principal de Blender. Avant ce lot, il figeait
aussi l'API placee devant lui : la sonde de disponibilite n'obtenait plus de
reponse, Kubernetes retirait le pod du service, et tous les autres agents
recevaient « no available server ».

Ce que ces tests prouvent, sans Blender :

  - pendant un script, /health repond vite, et dit « occupe » ;
  - un script qui depasse le delai laisse Blender « occupe », jamais « tombe »,
    pendant une duree bornee ;
  - un Blender qui ne repond plus sans rien executer est toujours signale.
"""

import asyncio
import importlib.util
import threading
import time
from pathlib import Path

import httpx
import pytest

API = Path(__file__).resolve().parents[1] / "docker" / "blender-canvas" / "api_server.py"


@pytest.fixture
def api(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("api_server_under_test", API)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    prise = tmp_path / "blender.sock"
    prise.touch()
    monkeypatch.setattr(module, "BLENDER_SOCKET", str(prise))
    return module


def _client(api):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://test")


def test_la_sante_repond_pendant_un_script(api, monkeypatch):
    fin = threading.Event()

    def transporter(commande, delai):
        if commande["action"] == "ping":
            raise AssertionError("un ping attendrait derriere le script")
        fin.wait(10)
        return {"success": True, "result": "fait"}

    monkeypatch.setattr(api, "_transporter", transporter)

    async def scenario():
        async with _client(api) as client:
            script = asyncio.create_task(client.post("/api/execute", json={"code": "long"}))
            await asyncio.sleep(0.3)
            debut = time.monotonic()
            sante = await asyncio.wait_for(client.get("/health"), 5)
            duree = time.monotonic() - debut
            fin.set()
            return sante, duree, await script

    sante, duree, script = asyncio.run(scenario())
    assert duree < 1, "la sonde de Kubernetes n'attend qu'une seconde"
    assert sante.status_code == 200
    assert sante.json()["blender"] == "running"
    assert sante.json()["occupe"] is True
    assert script.json()["result"] == "fait"


def test_au_repos_la_sante_interroge_blender(api, monkeypatch):
    vus = []
    monkeypatch.setattr(api, "_transporter", lambda c, d: vus.append((c["action"], d)) or {"success": True})
    corps = asyncio.run(_sante(api))
    assert corps == (200, {"status": "healthy", "blender": "running", "occupe": False})
    assert vus == [("ping", api.DELAI_SANTE)]


def test_un_blender_fige_au_repos_est_signale(api, monkeypatch):
    monkeypatch.setattr(api, "_transporter", lambda c, d: {"success": False, "error": "Timeout"})
    statut, corps = asyncio.run(_sante(api))
    assert statut == 503
    assert corps["blender"] == "not responding"


def test_un_script_trop_long_reste_occupe_puis_est_signale(api, monkeypatch):
    monkeypatch.setattr(api, "_transporter", lambda c, d: {"success": False, "error": "Timeout apres 120s"})
    horloge = [1000.0]
    monkeypatch.setattr(api, "_maintenant", lambda: horloge[0])

    api.send_to_blender({"action": "execute", "code": "tres long"})
    assert asyncio.run(_sante(api))[0] == 200, "le script tourne encore"

    horloge[0] += api.OCCUPATION_MAX_S + 1
    assert asyncio.run(_sante(api))[0] == 503, "au-dela, Blender est tenu pour fige"


def test_une_reponse_efface_le_depassement(api, monkeypatch):
    reponses = {"execute": {"success": False, "error": "Timeout apres 120s"}, "ping": {"success": True}}
    monkeypatch.setattr(api, "_transporter", lambda c, d: reponses[c["action"]])
    api.send_to_blender({"action": "execute", "code": "long"})
    assert asyncio.run(_sante(api))[1]["occupe"] is False
    reponses["ping"] = {"success": False, "error": "Timeout"}
    assert asyncio.run(_sante(api))[0] == 503


def test_une_erreur_du_script_n_est_pas_un_depassement(api, monkeypatch):
    """« Timeout » ecrit par le script lui-meme ne doit pas masquer un arret."""
    monkeypatch.setattr(
        api, "_transporter",
        lambda c, d: {"success": False, "error": "RuntimeError: Timeout du serveur distant"},
    )
    api.send_to_blender({"action": "execute", "code": "x"})
    assert asyncio.run(_sante(api))[0] == 503


async def _sante(api):
    async with _client(api) as client:
        r = await client.get("/health")
        return r.status_code, r.json()
