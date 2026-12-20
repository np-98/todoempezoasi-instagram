"""Publica en Instagram el vídeo de la cola al que le toca. Lo ejecuta GitHub Actions.

Variables de entorno: IG_TOKEN, IG_USER_ID, GITHUB_REPOSITORY.
Por defecto usa la API con inicio de sesión unificado (graph.facebook.com) y un token de
usuario del sistema que no caduca. Con IG_HOST=instagram usaría graph.instagram.com y
renovaría el token cada 7 días (escribe `nuevo_token.txt`; el workflow lo guarda como secreto).
Publica como mucho un vídeo por ejecución; los atrasados salen en las siguientes.
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

HOST_IG = os.environ.get("IG_HOST", "").strip().lower() == "instagram"
API = "https://graph.instagram.com/v24.0" if HOST_IG else "https://graph.facebook.com/v24.0"
COLA = Path("cola.json")
REPO = os.environ["GITHUB_REPOSITORY"]
TOKEN = os.environ.get("IG_TOKEN", "").strip()
IG_USER = os.environ.get("IG_USER_ID", "").strip()
MAX_INTENTOS = 3
RENOVAR_CADA = timedelta(days=7)


# El repositorio es público y sus registros de Actions también: ningún token puede
# aparecer en un print, en una excepción ni en cola.json. Todo texto pasa por `limpio`.
_SECRETOS = [TOKEN]


def limpio(s) -> str:
    s = str(s)
    for t in _SECRETOS:
        if t:
            s = s.replace(t, "***")
    return s


def log(*a):
    print(datetime.now(timezone.utc).strftime("%H:%M:%S"), *(limpio(x) for x in a), flush=True)


def api(metodo: str, ruta: str, **params) -> dict:
    # Las excepciones de requests citan la URL con sus parámetros: por eso todo pasa por `limpio`.
    params["access_token"] = TOKEN
    try:
        r = requests.request(metodo, f"{API}/{ruta}", timeout=120,
                             data=params if metodo == "POST" else None,
                             params=params if metodo == "GET" else None)
        datos = r.json() if r.content else {}
    except Exception as e:
        raise RuntimeError(limpio(f"{metodo} {ruta}: {type(e).__name__}: {e}")) from None
    if r.status_code >= 400 or "error" in datos:
        err = datos.get("error", datos)
        if isinstance(err, dict):
            err = {k: err.get(k) for k in ("message", "type", "code", "error_subcode", "error_user_msg") if k in err}
        raise RuntimeError(limpio(f"{metodo} {ruta}: {r.status_code} {json.dumps(err, ensure_ascii=False)}"))
    return datos


def url_directa(url: str) -> str:
    """Las descargas de Releases redirigen a un almacenamiento firmado: se le pasa a Meta la URL final."""
    r = requests.head(url, allow_redirects=True, timeout=60)
    r.raise_for_status()
    return r.url


def publicar(v: dict) -> str:
    video = url_directa(f"https://github.com/{REPO}/releases/download/videos/{v['id']}.mp4")
    params = dict(media_type="REELS", video_url=video, caption=v["caption"], share_to_feed="true")
    if v.get("portada"):
        params["cover_url"] = f"https://raw.githubusercontent.com/{REPO}/main/{v['portada']}"
    if v.get("ia", True):
        params["is_ai_generated"] = "true"
    cont = api("POST", f"{IG_USER}/media", **params)["id"]
    log("contenedor", cont)
    for _ in range(40):                                   # hasta ~20 min de procesado
        time.sleep(30)
        st = api("GET", cont, fields="status_code,status")
        log("estado", st.get("status_code"), st.get("status", ""))
        if st.get("status_code") == "FINISHED":
            break
        if st.get("status_code") in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"procesado: {st}")
    else:
        raise RuntimeError("el procesado no terminó a tiempo")
    media = api("POST", f"{IG_USER}/media_publish", creation_id=cont)["id"]
    try:
        link = api("GET", media, fields="permalink").get("permalink", "")
    except Exception:
        link = ""
    log("publicado", media, link)
    return media, link


def renovar_token(cola: dict) -> None:
    if not HOST_IG:                    # token de usuario del sistema: no caduca
        return
    ult = cola.get("token_renovado")
    if ult and datetime.fromisoformat(ult) > datetime.now(timezone.utc) - RENOVAR_CADA:
        return
    try:
        r = requests.get("https://graph.instagram.com/refresh_access_token",
                         params={"grant_type": "ig_refresh_token", "access_token": TOKEN}, timeout=60)
        datos = r.json()
    except Exception as e:
        log("AVISO: no se pudo renovar el token:", type(e).__name__)
        return
    nuevo = datos.get("access_token")
    if nuevo:
        _SECRETOS.append(nuevo)
        print(f"::add-mask::{nuevo}", flush=True)          # GitHub lo tapa en el registro
        Path("nuevo_token.txt").write_text(nuevo)            # en .gitignore; el workflow lo borra
        cola["token_renovado"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        log("token renovado; caduca en", int(datos.get("expires_in", 0)) // 86400, "días")
    else:
        log("AVISO: no se pudo renovar el token:", (datos.get("error") or {}).get("message", "sin detalle"))


def main() -> int:
    cola = json.loads(COLA.read_text(encoding="utf-8"))
    if not TOKEN or not IG_USER:
        pendientes = [v for v in cola["videos"] if v["estado"] == "pendiente"
                      and datetime.fromisoformat(v["fecha"]) <= datetime.now(timezone.utc)]
        log("Faltan los secretos IG_TOKEN / IG_USER_ID: no se publica nada.")
        return 1 if pendientes else 0      # solo da error (y avisa) si ya había algo que publicar
    _SECRETOS[:] = [TOKEN]
    if os.environ.get("COMPROBAR") == "1":            # prueba manual: no publica nada
        yo = api("GET", IG_USER, fields="id,username")
        lim = api("GET", f"{IG_USER}/content_publishing_limit", fields="quota_usage,config")
        log("Conectado como @", yo.get("username"), "| id coincide:", str(yo.get("id")) == IG_USER,
            "| cupo:", json.dumps(lim.get("data", lim)))
        return 0
    renovar_token(cola)
    ahora = datetime.now(timezone.utc)
    toca = [v for v in cola["videos"]
            if v["estado"] in ("pendiente", "error") and v.get("intentos", 0) < MAX_INTENTOS
            and datetime.fromisoformat(v["fecha"]) <= ahora]
    fallo = False
    if toca:
        v = toca[0]
        log("publicando", v["nombre"], "programado para", v["fecha"])
        try:
            v["media_id"], v["permalink"] = publicar(v)
            v["estado"] = "publicado"
            v["publicado"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            v.pop("error", None)
        except Exception as e:
            v["estado"] = "error"
            v["intentos"] = v.get("intentos", 0) + 1
            v["error"] = str(e)[:500]
            log("ERROR", e)
            fallo = True
    else:
        log("nada que publicar ahora")
    atascados = [v["nombre"] for v in cola["videos"] if v["estado"] == "error" and v.get("intentos", 0) >= MAX_INTENTOS]
    COLA.write_text(json.dumps(cola, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if atascados:
        log("Vídeos que necesitan revisión:", ", ".join(atascados))
    return 1 if fallo or atascados else 0       # un fallo marca la ejecución en rojo: GitHub avisa por correo


if __name__ == "__main__":
    sys.exit(main())
