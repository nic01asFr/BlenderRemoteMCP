#!/usr/bin/env python3
"""
HTTP API Server for Blender Container
Provides REST endpoints to control Blender instance
"""

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from typing import Optional, List, Dict, Any
import uvicorn
import subprocess
import json
import os
import base64
import socket
import struct
import threading
import time

app = FastAPI(title="Blender Container API")

# Socket path for communication with Blender addon
BLENDER_SOCKET = "/tmp/blender_api.sock"

# Cadrage du protocole du pont : 4 octets big-endian de longueur, puis JSON.
# Doit rester aligne avec blender_addon.py.
HEADER_FORMAT = ">I"
HEADER_SIZE = 4
MAX_MESSAGE_BYTES = 64 * 1024 * 1024
SOCKET_TIMEOUT = 180.0

# Les sondes de Kubernetes n'attendent qu'une seconde par defaut.
DELAI_SANTE = 0.8
# Un script qui a depasse son delai tourne encore dans Blender. Au-dela de
# cette duree sans reponse, Blender est tenu pour fige.
OCCUPATION_MAX_S = 900.0

# Ce que Blender est en train de faire, vu d'ici. Il n'execute qu'une commande
# a la fois : l'interroger pendant un script ferait attendre la question
# derriere le script, et une sonde muette retire le pod a tous les agents.
_verrou = threading.Lock()
_en_cours = 0
_depasse_depuis = None


def _maintenant() -> float:
    return time.monotonic()


class ExecuteRequest(BaseModel):
    code: str


class ObjectRequest(BaseModel):
    type: str = "CUBE"
    name: Optional[str] = None
    location: List[float] = [0, 0, 0]
    rotation: List[float] = [0, 0, 0]
    scale: List[float] = [1, 1, 1]


class ModifyRequest(BaseModel):
    location: Optional[List[float]] = None
    rotation: Optional[List[float]] = None
    scale: Optional[List[float]] = None
    visible: Optional[bool] = None


class MaterialRequest(BaseModel):
    color: List[float]  # RGBA


class SaveRequest(BaseModel):
    filepath: Optional[str] = None


class LoadRequest(BaseModel):
    filepath: Optional[str] = None
    blend_data: Optional[str] = None  # Base64 encoded


def _recv_exactly(sock, n: int):
    """Lit exactement n octets, ou None si la connexion se ferme avant."""
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return buf


def send_to_blender(command: dict) -> dict:
    """Envoie une commande a Blender et retient qu'il est occupe."""
    global _en_cours, _depasse_depuis
    with _verrou:
        _en_cours += 1
    try:
        result = _transporter(command, SOCKET_TIMEOUT)
    finally:
        with _verrou:
            _en_cours -= 1
    if str(result.get("error", "")).startswith("Timeout apres "):
        with _verrou:
            _depasse_depuis = _maintenant()
    return result


def _transporter(command: dict, delai: float) -> dict:
    """Porte une commande jusqu'a l'addon Blender par le socket Unix.

    Cadrage en longueur prefixee : l'ancien delimiteur newline dependait de
    l'echappement JSON pour ne pas couper une charge utile au mauvais endroit,
    et ne survivait pas a une reponse volumineuse (capture d'ecran base64).
    """
    sock = None
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(delai)
        sock.connect(BLENDER_SOCKET)

        payload = json.dumps(command).encode("utf-8")
        sock.sendall(struct.pack(HEADER_FORMAT, len(payload)) + payload)

        header = _recv_exactly(sock, HEADER_SIZE)
        if header is None:
            return {"success": False, "error": "Connexion fermee par Blender avant reponse"}
        (length,) = struct.unpack(HEADER_FORMAT, header)
        if length <= 0 or length > MAX_MESSAGE_BYTES:
            return {"success": False, "error": f"Taille de reponse invalide : {length}"}

        body = _recv_exactly(sock, length)
        if body is None:
            return {"success": False, "error": "Reponse tronquee"}
        return json.loads(body.decode("utf-8"))
    except socket.timeout:
        return {"success": False, "error": f"Timeout apres {delai}s"}
    except Exception as e:
        return {"success": False, "error": f"{type(e).__name__}: {e}"}
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass


@app.get("/health")
def health():
    """Blender repond-il ? Un Blender occupe est en service, pas en panne."""
    global _depasse_depuis
    if os.path.exists(BLENDER_SOCKET):
        with _verrou:
            occupe = _en_cours > 0
        if occupe:
            return {"status": "healthy", "blender": "running", "occupe": True}
        if _transporter({"action": "ping"}, DELAI_SANTE).get("success"):
            with _verrou:
                _depasse_depuis = None
            return {"status": "healthy", "blender": "running", "occupe": False}
        with _verrou:
            depuis = _depasse_depuis
        if depuis is not None and _maintenant() - depuis <= OCCUPATION_MAX_S:
            return {"status": "healthy", "blender": "running", "occupe": True}
    return JSONResponse(
        status_code=503,
        content={"status": "unhealthy", "blender": "not responding"}
    )


@app.get("/api/scene")
def get_scene():
    """Get current scene information"""
    result = send_to_blender({"action": "get_scene"})
    if not result.get("success"):
        raise HTTPException(status_code=500, detail=result.get("error"))
    return result


@app.get("/api/objects")
def list_objects():
    """List all objects in the scene"""
    result = send_to_blender({"action": "list_objects"})
    if not result.get("success"):
        raise HTTPException(status_code=500, detail=result.get("error"))
    return result.get("objects", [])


@app.get("/api/object/{name}")
def get_object(name: str):
    """Get details of a specific object"""
    result = send_to_blender({"action": "get_object", "name": name})
    if not result.get("success"):
        raise HTTPException(status_code=404, detail=result.get("error"))
    return result


@app.post("/api/object")
def create_object(request: ObjectRequest):
    """Create a new object"""
    result = send_to_blender({
        "action": "create_object",
        "type": request.type,
        "name": request.name,
        "location": request.location,
        "rotation": request.rotation,
        "scale": request.scale
    })
    if not result.get("success"):
        raise HTTPException(status_code=500, detail=result.get("error"))
    return result


@app.delete("/api/object/{name}")
def delete_object(name: str):
    """Delete an object"""
    result = send_to_blender({"action": "delete_object", "name": name})
    if not result.get("success"):
        raise HTTPException(status_code=500, detail=result.get("error"))
    return result


@app.put("/api/object/{name}")
def modify_object(name: str, request: ModifyRequest):
    """Modify an object's properties"""
    result = send_to_blender({
        "action": "modify_object",
        "name": name,
        "location": request.location,
        "rotation": request.rotation,
        "scale": request.scale,
        "visible": request.visible
    })
    if not result.get("success"):
        raise HTTPException(status_code=500, detail=result.get("error"))
    return result


@app.post("/api/object/{name}/material")
def set_material(name: str, request: MaterialRequest):
    """Set object material/color"""
    result = send_to_blender({
        "action": "set_material",
        "name": name,
        "color": request.color
    })
    if not result.get("success"):
        raise HTTPException(status_code=500, detail=result.get("error"))
    return result


@app.post("/api/execute")
def execute_code(request: ExecuteRequest):
    """Execute arbitrary Python code in Blender"""
    result = send_to_blender({
        "action": "execute",
        "code": request.code
    })
    if not result.get("success"):
        raise HTTPException(status_code=500, detail=result.get("error"))
    return result


@app.post("/api/save")
def save_project(request: SaveRequest):
    """Save current project"""
    filepath = request.filepath or "/projects/current.blend"
    result = send_to_blender({
        "action": "save",
        "filepath": filepath
    })
    if not result.get("success"):
        raise HTTPException(status_code=500, detail=result.get("error"))

    # Return file as base64 if needed
    if os.path.exists(filepath):
        with open(filepath, 'rb') as f:
            blend_data = base64.b64encode(f.read()).decode()
        return {"success": True, "filepath": filepath, "blend_data": blend_data}
    return result


@app.post("/api/load")
def load_project(request: LoadRequest):
    """Load a project"""
    filepath = request.filepath

    # If blend_data provided, write to temp file first
    if request.blend_data:
        filepath = "/tmp/loaded_project.blend"
        with open(filepath, 'wb') as f:
            f.write(base64.b64decode(request.blend_data))

    if not filepath:
        raise HTTPException(status_code=400, detail="No filepath or blend_data provided")

    result = send_to_blender({
        "action": "load",
        "filepath": filepath
    })
    if not result.get("success"):
        raise HTTPException(status_code=500, detail=result.get("error"))
    return result


@app.get("/api/screenshot")
def screenshot(width: int = 1920, height: int = 1080):
    """Capture de l'ecran X11 par ffmpeg, avec repli sur un rendu Blender.

    Une capture d'ecran doit montrer ce que l'utilisateur voit dans le canvas :
    l'interface, le mode courant, la selection. L'ancienne implementation
    lancait un rendu complet (bpy.ops.render.render) avec le moteur de la
    scene — lent, et Eevee ou Cycles echouent sous Xvfb sans GPU reel.

    ffmpeg est deja present dans l'image : stream_server.py s'en sert pour le
    flux MJPEG.
    """
    import tempfile

    max_pixels = 1920 * 1080
    if width * height > max_pixels:
        scale = (max_pixels / (width * height)) ** 0.5
        width = int(width * scale)
        height = int(height * scale)

    display = os.environ.get("DISPLAY", ":99")
    tmp_png = tempfile.mktemp(suffix=".png")
    try:
        subprocess.run(
            [
                "ffmpeg", "-y",
                "-video_size", f"{width}x{height}",
                # 30 et non 1 : avec -framerate 1, ffmpeg attend l'intervalle
                # d'une image avant de rendre la main, soit une seconde perdue
                # sur une capture unique.
                "-framerate", "30",
                "-f", "x11grab",
                "-i", display,
                "-frames:v", "1",
                tmp_png,
            ],
            env={**os.environ, "DISPLAY": display},
            check=True, timeout=20,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        with open(tmp_png, "rb") as f:
            data = base64.b64encode(f.read()).decode()
        return {
            "success": True, "format": "png", "method": "x11",
            "width": width, "height": height, "data": data,
        }
    except Exception as capture_error:
        # Repli : rendu par Blender. Plus lent, mais reste utile si la capture
        # X11 echoue (display absent, ffmpeg indisponible).
        result = send_to_blender({
            "action": "screenshot", "width": width, "height": height,
        })
        if not result.get("success"):
            raise HTTPException(
                status_code=500,
                detail=(
                    f"Capture X11 echouee ({capture_error}) "
                    f"et rendu de repli echoue ({result.get('error')})"
                ),
            )
        result["method"] = "render"
        return result
    finally:
        try:
            os.remove(tmp_png)
        except Exception:
            pass


@app.get("/api/gpu")
def detect_gpu():
    """Detect available GPU devices for rendering"""
    result = send_to_blender({"action": "detect_gpu"})
    if not result.get("success"):
        raise HTTPException(status_code=500, detail=result.get("error", "GPU detection failed"))
    return result


class RenderConfigRequest(BaseModel):
    engine: str = "CYCLES"  # CYCLES, BLENDER_EEVEE, BLENDER_WORKBENCH
    device: str = "GPU"  # GPU or CPU
    device_type: str = "CUDA"  # CUDA, OPTIX, HIP
    samples: int = 128
    use_denoising: bool = True


@app.post("/api/render/configure")
def configure_render(request: RenderConfigRequest):
    """Configure render engine and device (GPU/CPU)"""
    result = send_to_blender({
        "action": "configure_render",
        "engine": request.engine,
        "device": request.device,
        "device_type": request.device_type,
        "samples": request.samples,
        "use_denoising": request.use_denoising
    })
    if not result.get("success"):
        raise HTTPException(status_code=500, detail=result.get("error", "Render configuration failed"))
    return result


class KeypressRequest(BaseModel):
    key: str  # Key name (e.g., "Escape", "Return", "a", "ctrl+z")


@app.post("/api/keypress")
def send_keypress(request: KeypressRequest):
    """Send keypress to Blender window using xdotool"""
    try:
        # Map common key names to xdotool format
        key_map = {
            "escape": "Escape",
            "enter": "Return",
            "return": "Return",
            "space": "space",
            "tab": "Tab",
            "delete": "Delete",
            "backspace": "BackSpace",
        }
        key = key_map.get(request.key.lower(), request.key)

        # Use xdotool to send keypress
        result = subprocess.run(
            ["xdotool", "key", "--window", "$(xdotool search --name 'Blender' | head -1)", key],
            shell=True,
            capture_output=True,
            text=True,
            env={**os.environ, "DISPLAY": ":99"}
        )

        if result.returncode != 0:
            # Try alternative approach
            result = subprocess.run(
                f"DISPLAY=:99 xdotool search --name 'Blender' | head -1 | xargs -I{{}} xdotool key --window {{}} {key}",
                shell=True,
                capture_output=True,
                text=True
            )

        return {"success": True, "key": key}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/restart")
def restart_blender():
    """Restart the Blender process via supervisorctl"""
    try:
        result = subprocess.run(
            ["supervisorctl", "restart", "blender"],
            capture_output=True,
            text=True
        )
        if result.returncode == 0:
            return {"success": True, "message": "Blender restarting"}
        else:
            raise HTTPException(status_code=500, detail=result.stderr)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


class MouseClickRequest(BaseModel):
    x: int
    y: int
    button: int = 1  # 1=left, 2=middle, 3=right


@app.post("/api/click")
def send_click(request: MouseClickRequest):
    """Send mouse click to specific coordinates"""
    try:
        result = subprocess.run(
            f"DISPLAY=:99 xdotool mousemove {request.x} {request.y} click {request.button}",
            shell=True,
            capture_output=True,
            text=True
        )
        return {"success": True, "x": request.x, "y": request.y, "button": request.button}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8080)
