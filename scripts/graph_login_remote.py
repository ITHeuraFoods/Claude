"""
Conectar la cuenta M365 de una persona con los MCP de Heura.

Un solo paso para el usuario: doble clic, login de Microsoft, listo.

Lo que hace por dentro:
  1. Login interactivo contra Entra (MSAL, authorization code + PKCE).
     NO device code: el tenant lo tiene bloqueado por politica de Acceso
     Condicional ("Microsoft-managed: Block device code flow"), asi que el
     login tiene que ocurrir en el equipo de la persona, con navegador.
  2. Manda la cache de tokens al endpoint /register del hub MCP.
  3. El servidor deduce la identidad DE LA PROPIA CACHE, registra la sesion y
     devuelve un token de acceso a los MCP para esa persona.
  4. Escribe ese token en las configuraciones locales de Claude y garantiza la
     entrada en la configuracion de usuario, que es la que sobrevive a un
     /plugin update.

Volver a ejecutarlo rota el token y reescribe la configuracion: es lo que hay
que hacer si alguien cambia de equipo o cree que su token se ha filtrado.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

# Dependencias: si faltan, se instalan para este usuario con el MISMO interprete que
# ejecuta el script. Cubre dos casos vistos el 2026-09-17: pip fallo en el despliegue
# SYSTEM, o el acceso directo arranco otro Python (el de la Store) sin msal.
try:
    import msal
    import requests
except ImportError:
    print("Faltan msal o requests en", sys.executable, "- instalando para tu usuario...")
    r = subprocess.run([sys.executable, "-m", "pip", "install", "--user", "--quiet",
                        "--disable-pip-version-check", "msal", "requests"])
    if r.returncode != 0:
        print("\nERROR: no se pudieron instalar msal y requests. Avisa a IT (it@heurafoods.com) "
              "indicando que el equipo necesita Python 3.12 con msal.\n")
        sys.exit(1)
    import msal
    import requests

CLIENT_ID = "1f5ff61e-43dc-48fe-af84-d9c3f558dbcc"
TENANT_ID = "4ff8acc2-4c1a-49ba-9344-9e47d370f6fc"
AUTHORITY = f"https://login.microsoftonline.com/{TENANT_ID}"
SCOPES    = ["Mail.Send", "Mail.ReadWrite", "Calendars.ReadWrite",
             "Files.ReadWrite.All", "Chat.ReadWrite", "ChannelMessage.Send",
             "Tasks.Read"]
# Permisos de la 1.6.0 (escribir en To Do, fuera de oficina, buscar personas, SharePoint,
# salas, equipos y canales). Se piden junto a los basicos; si Entra los rechaza porque IT
# aun no los ha concedido, se repite el login solo con los basicos y se avisa.
SCOPES_16 = ["Tasks.ReadWrite", "MailboxSettings.ReadWrite", "People.Read", "User.ReadBasic.All",
             "Sites.Read.All", "Place.Read.All", "Team.ReadBasic.All", "Channel.ReadBasic.All",
             "ChannelMessage.Read.All"]
# Buzones compartidos (shared inbox): dejan PEDIR el buzon de otro, no dan acceso. Quien manda
# sigue siendo Exchange. Van con los ampliados: si Entra aun no los ha concedido, el login cae
# al juego basico y el buzon propio sigue funcionando igual.
SCOPES_16 += ["Mail.ReadWrite.Shared", "Mail.Send.Shared"]
# --rotar: invalida los tokens anteriores de la persona (por defecto conviven, para que las
# sesiones de Claude abiertas no se queden con 401).
ROTAR = "--rotar" in sys.argv

# Hub MCP en Hetzner, alcanzable por la LAN de Heura o por la SSL-VPN.
# Cuando exista el registro DNS, cambiar solo estas constantes.
MCP_HOST     = os.environ.get("HEURA_MCP_HOST", "mcp.heurafoods.com")
REGISTER_URL = os.environ.get("HEURA_MCP_URL", f"http://{MCP_HOST}:3003")
SERVERS      = {"sap-heura-remote":   f"http://{MCP_HOST}:3001/mcp",
                "graph-heura-remote": f"http://{MCP_HOST}:3002/mcp",
                "odoo-heura-remote":  f"http://{MCP_HOST}:3004/mcp",
               "salesprices-heura-remote": f"http://{MCP_HOST}:3005/mcp",
               "datalayer-heura-remote": f"http://{MCP_HOST}:3007/mcp"}

SECRET = os.environ.get("HEURA_REGISTER_SECRET", "")

# Claude Code lee los servidores MCP de ambito usuario de ~/.claude.json.
# NO de ~/.claude/settings.json: ahi van permisos, hooks y env, y un bloque
# mcpServers se queda inerte. Costo un piloto entero descubrirlo.
USER_CONFIG = Path.home() / ".claude.json"
SETTINGS    = Path.home() / ".claude" / "settings.json"


def salir(msg, codigo=1):
    print(f"\n{msg}\n")
    sys.exit(codigo)


def configs_existentes():
    """Ficheros de configuracion de Claude que pueden llevar estos servidores.

    Se tocan todos los que existan, no solo uno: la configuracion de usuario
    tiene prioridad sobre la del plugin, y una entrada vieja olvidada en
    .claude.json deja al cliente hablando con un servidor que ya no existe.
    Ese error costo una tarde entera de depuracion el 2026-09-08.
    """
    home = Path.home()
    appdata = os.environ.get("APPDATA")
    rutas = [
        home / ".claude" / "plugins" / "marketplaces" / "heura" / "plugins" / "heura-erp" / ".mcp.json",
        SETTINGS,
        USER_CONFIG,
    ]
    if appdata:
        rutas.append(Path(appdata) / "Claude" / "claude_desktop_config.json")
    return [r for r in rutas if r.is_file()]


def _respaldar(ruta):
    try:
        ruta.with_suffix(ruta.suffix + ".bak").write_text(
            ruta.read_text(encoding="utf-8"), encoding="utf-8")
    except OSError:
        pass


def parchear(ruta, token):
    """Pone url + cabecera en cada bloque mcpServers que ya exista."""
    try:
        datos = json.loads(ruta.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        print(f"  ! {ruta.name}: no se pudo leer ({exc})")
        return 0

    tocados = 0

    def recorrer(nodo):
        nonlocal tocados
        if not isinstance(nodo, dict):
            return
        for clave, valor in nodo.items():
            if clave == "mcpServers" and isinstance(valor, dict):
                for nombre, srv in valor.items():
                    if nombre in SERVERS and isinstance(srv, dict):
                        srv["type"] = "http"
                        srv["url"] = SERVERS[nombre]
                        srv.setdefault("headers", {})["Authorization"] = f"Bearer {token}"
                        tocados += 1
            else:
                recorrer(valor)

    recorrer(datos)

    if tocados:
        _respaldar(ruta)
        ruta.write_text(json.dumps(datos, indent=2, ensure_ascii=False) + "\n",
                        encoding="utf-8")
    return tocados


def asegurar_en_user_config(token):
    """Crea los servidores en ~/.claude.json si no estaban.

    Es el ambito de usuario de Claude Code: donde los lee de verdad, y lo unico
    que sobrevive a un /plugin update, porque el .mcp.json del plugin se
    reescribe al actualizar el marketplace y se llevaria el token por delante.
    """
    if USER_CONFIG.is_file():
        try:
            datos = json.loads(USER_CONFIG.read_text(encoding="utf-8"))
        except ValueError:
            print(f"  ! {USER_CONFIG} no es JSON valido, no lo toco")
            return 0
    else:
        datos = {}

    if not isinstance(datos.get("mcpServers"), dict):
        datos["mcpServers"] = {}

    creadas = 0
    for nombre, url in SERVERS.items():
        if nombre not in datos["mcpServers"]:
            datos["mcpServers"][nombre] = {
                "type": "http",
                "url": url,
                "headers": {"Authorization": f"Bearer {token}"},
            }
            creadas += 1

    if creadas:
        if USER_CONFIG.is_file():
            _respaldar(USER_CONFIG)
        USER_CONFIG.write_text(json.dumps(datos, indent=2, ensure_ascii=False) + "\n",
                               encoding="utf-8")
    return creadas


def main():
    if not SECRET:
        salir("ERROR: falta la variable de entorno HEURA_REGISTER_SECRET.\n"
              "Usa el acceso directo 'Conectar M365 con Claude' del escritorio.")

    print("Abriendo el navegador para el login de Microsoft...")
    cache = msal.SerializableTokenCache()
    app = msal.PublicClientApplication(CLIENT_ID, authority=AUTHORITY, token_cache=cache)
    resultado = app.acquire_token_interactive(scopes=SCOPES + SCOPES_16)
    sin_permisos_nuevos = False
    if "error" in resultado:
        # Lo habitual si IT aun no ha concedido los permisos nuevos: repetir solo con los basicos.
        print("  Los permisos ampliados no estan disponibles todavia; repito el login con los basicos.")
        sin_permisos_nuevos = True
        cache = msal.SerializableTokenCache()
        app = msal.PublicClientApplication(CLIENT_ID, authority=AUTHORITY, token_cache=cache)
        resultado = app.acquire_token_interactive(scopes=SCOPES)

    if "error" in resultado:
        salir("Error de autenticacion: "
              f"{resultado.get('error_description', resultado['error'])}")

    cuentas = app.get_accounts()
    quien = (cuentas[0]["username"] if cuentas
             else resultado.get("id_token_claims", {}).get("preferred_username", "?"))
    print(f"Autenticado como {quien}")

    print(f"Registrando la sesion en {REGISTER_URL} ...")
    try:
        r = requests.post(
            f"{REGISTER_URL}/register",
            json={"user_email": quien, "token_cache": cache.serialize(), "rotate": ROTAR},
            headers={"X-Heura-Secret": SECRET},
            timeout=20,
        )
    except requests.RequestException as exc:
        salir("No se ha podido contactar con el hub MCP.\n"
              "Comprueba que tienes la VPN de Heura conectada.\n"
              f"Detalle: {exc}")

    if not r.ok:
        salir(f"El servidor rechazo el registro: {r.status_code} {r.text}")

    respuesta = r.json()
    identidad = respuesta.get("user", quien)
    token = respuesta.get("token")
    print(f"Sesion registrada para {identidad}")

    if not token:
        salir("La sesion quedo registrada, pero el servidor no emitio token.\n"
              "Avisa a IT: hay que revisar el almacén de tokens del hub.", 2)

    print("Actualizando la configuracion local de Claude...")
    total = 0
    for ruta in configs_existentes():
        n = parchear(ruta, token)
        if n:
            print(f"  - {ruta}: {n} servidor(es)")
            total += n

    creadas = asegurar_en_user_config(token)
    if creadas:
        print(f"  - {USER_CONFIG}: {creadas} servidor(es) creados")
        total += creadas

    print(f"\nListo. {total} entradas escritas.")
    if creadas:
        print("Es tu primer login en este equipo: REINICIA Claude para que aparezcan los MCP.")
    else:
        print("No hace falta reiniciar Claude: el token anterior sigue valiendo"
              + (" (lo has rotado: las sesiones abiertas con el viejo daran 401)." if ROTAR else "."))
    if sin_permisos_nuevos:
        print("AVISO: las funciones nuevas (fuera de oficina, buscar personas, SharePoint, salas, "
              "leer canales, escribir en To Do) no funcionaran hasta que IT conceda los permisos "
              "en Entra y vuelvas a lanzar este acceso directo.")


if __name__ == "__main__":
    main()
