# nixctl

[English](README.md) · **Español**

[![CI](https://github.com/ZeroCode0c/nixctl/actions/workflows/ci.yml/badge.svg)](https://github.com/ZeroCode0c/nixctl/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)
![NixOS](https://img.shields.io/badge/NixOS-flakes-5277C3?logo=nixos&logoColor=white)
![dependencies: none](https://img.shields.io/badge/dependencies-none-brightgreen)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

**Un plano de control para los equipos NixOS que configuras desde un único flake en Git: te dice cuánto se aleja cada equipo del repo y lo devuelve a su sitio, con seguridad, desde la barra o la terminal.**

- **Una sola imagen del equipo.** Commit remoto, clon local, generación aplicada (y el commit del que viene), dotfiles, unidades fallidas, discos y almacén de Nix, todo en un documento JSON.
- **Actualizaciones que se corrigen solas.** `update` consulta GitHub, avanza el clon, vuelve a planificar con el código recién recibido, construye y solo entonces activa. Si la construcción falla, la generación anterior sigue activa.
- **Varios equipos, un centro.** `sync` guarda lo que cambió en este equipo, lo pone encima de GitHub y lo envía. Los cambios en líneas distintas se combinan solos; la misma línea editada en dos equipos se detiene limpiamente y te dice dónde.
- **Solo se envía lo que funciona.** Antes de enviar se evalúan todos los equipos con lo que iría. Si un archivo rompe un equipo (o solo el equipo autoridad puede compartirlo), nixctl dice cuál, por qué y dónde, y ofrece enviar el resto; lo que se queda no se toca.
- **Versiones por equipo, como una distribución.** El `flake.lock` del repo es el lock de fábrica; cualquier equipo puede usar inputs más nuevos en un lock propio, fuera del repo y que nunca se envía, y las versiones nuevas de fábrica siguen llegando. Lo que necesita el sistema entero sigue siempre al repo; mantener un input atrás es una excepción explícita, y **rodar** un input (`[lock] rolling`) lo trae de arriba antes de cada build. El rodado es el único sitio donde este esquema deja de ser reproducible, y es a propósito: sin él, la única manera de tener al día unas pocas herramientas que se mueven a diario es actualizarlo todo, nixpkgs incluido.
- **Nada por sorpresa.** Toda acción muestra primero su plan. Publicar, volver atrás, borrar generaciones y actualizar inputs solo ocurren cuando lo pides.
- **Las ejecuciones sobreviven a la interfaz.** Cada una es una unidad de `systemd --user` con un registro de eventos en vivo que puedes seguir desde cualquier parte.
- **Root solo donde hace falta.** Activar, volver atrás, recolectar basura y optimizar el almacén pasan por un helper mínimo que autoriza polkit; todo lo demás se ejecuta como tú.
- **Un plugin de Noctalia** (widget de barra, panel «Estado de Nix» con estado, ejecución en vivo, gráficas de almacenamiento e historial, atajo en el centro de control). El motor no sabe nada de él: cualquier interfaz puede usar el mismo JSON.

## Instalación

nixctl es un flake. Añádelo al flake de tu sistema y activa los dos módulos:

```nix
# flake.nix
inputs.nixctl = {
  url = "github:ZeroCode0c/nixctl";
  inputs.nixpkgs.follows = "nixpkgs";
};

# lista de módulos de NixOS
inputs.nixctl.nixosModules.default
{ programs.nixctl.enable = true; }

# lista de módulos de Home Manager
inputs.nixctl.homeModules.default
{ programs.nixctl.enable = true; }
```

El módulo de NixOS instala `nixctl` y el `nixctl-helper` autorizado por polkit (solo para miembros de `wheel`). El de Home Manager añade el plugin de Noctalia (si está el módulo de Noctalia) y un temporizador diario que mide el almacén.

nixctl gestiona el clon del flake que indiquen `programs.nixctl.repo` (Home Manager), `NIXCTL_REPO` o `repo = "…"` en `~/.config/nixctl/config.toml`; sin ninguno usa `/etc/nixos`.

Si el flake expone además ese nixctl, es el repo quien decide con cuál se construye cada sistema, por viejo que sea el instalado, y un equipo nuevo solo necesita Nix, git y `sudo` ([SPEC §17](docs/SPEC.md)):

```nix
packages.x86_64-linux.nixctl = inputs.nixctl.packages.x86_64-linux.default;
apps.x86_64-linux.default = {   # nix run .
  type = "app";
  program = toString (pkgs.writeShellScript "converge" ''exec ${inputs.nixctl.packages.x86_64-linux.default}/bin/nixctl converge "$@"'');
};
```

## Uso

| Comando | Qué hace |
|---|---|
| `nixctl converge` | Lleva este equipo a lo que declara el repo, sea nuevo, esté atrasado o al día (pregunta; usa `sudo`, no polkit) |
| `nixctl status [--fetch]` | Dónde está este equipo (`--json` para el documento completo) |
| `nixctl sync` | Guarda los cambios locales, los pone sobre GitHub y los envía |
| `nixctl run flake-update` / `lock-reset [--input NOMBRE]` | Actualiza los inputs (el lock de fábrica en el equipo autoridad, el lock de este equipo en los demás) / vuelve a las versiones de fábrica |
| `nixctl run lock-hold --input NOMBRE` / `lock-release` | Mantiene un input en su versión actual en este equipo / lo deja avanzar de nuevo |
| `nixctl plan update` | Muestra lo que haría `update`, con bloqueos y decisiones |
| `nixctl run update --yes` | Recibe, recarga, construye, activa y verifica |
| `nixctl run apply` / `apply-home` | Construye y activa el sistema / Home Manager |
| `nixctl run rollback` | Vuelve a la generación anterior del sistema |
| `nixctl run gc --older-than 14d` / `optimise` | Limpia y deduplica el almacén |
| `nixctl plan clean --keep 5 --collect --boot-entries` | Limpieza a medida: eliges los pasos y ves qué generaciones se van |
| `nixctl watch --current` | Sigue la acción en curso (eventos NDJSON) |
| `nixctl runs`, `stats`, `generations`, `hosts`, `host set NOMBRE` | Historial, almacenamiento, generaciones, perfiles |
| `nixctl graph [EQUIPO [PRIMITIVA]]`, `check`, `explain EQUIPO P.H` | El grafo de configuración, si el flake lo publica (con el compilador de Ariadne; estos comandos llaman a su CLI, SPEC §15): de qué está hecho cada equipo y por qué |
| `nixctl spec set\|add\|attach\|off … --yes` | Edita los archivos de especificación del grafo (`off` corta un nodo a cualquier profundidad); un cambio que rompe la compilación se deshace |
| `nixctl spec batch --yes < ediciones.json` | Varias ediciones con una sola evaluación; si una rompe la compilación, se deshacen todas |

Todos los comandos aceptan `--json`. Códigos de salida: 0 bien, 1 el plan tiene bloqueos, 2 error.

## Variables de entorno

| Variable | Significado |
|---|---|
| `NIXCTL_REPO` (o `NIX_MENU_REPO`) | Ruta del clon del flake |
| `NIXCTL_HOST` | Atributo de `nixosConfigurations` que se usa |
| `NIXCTL_LANG` | Idioma de los mensajes (`en`, `es`) |

## Seguridad

- El helper acepta un conjunto fijo de llamadas (`switch`/`boot <ruta del store>`, `rollback`, `gc <días>`, `generations <retención>`, `collect`, `bootloader`, `optimise`), comprueba que la ruta sea un sistema NixOS del almacén, se ejecuta con un entorno fijo y sale sin hacer nada ante cualquier otra cosa.
- `nixctl converge` ejecuta ese mismo helper con `sudo`. Root nunca evalúa el flake: recibe una derivación ya hecha.
- polkit pide una contraseña de administrador y la recuerda unos minutos (`auth_admin_keep`), como `sudo`. Quien controle tu sesión durante ese tiempo puede activar un sistema que haya construido. Es la misma confianza que `sudo` da a un usuario de `wheel`.
- Informa de vulnerabilidades en privado mediante los avisos de seguridad de GitHub, no en issues.

## Idiomas

Los mensajes siguen `--lang`, `NIXCTL_LANG`, `lang` en `config.toml` (`nixctl lang es`) y después el idioma del sistema. Los campos `code` del JSON siempre están en inglés.

**Añadir un idioma:** copia `nixctl_lib/i18n/en/` a `nixctl_lib/i18n/<código>/` y `plugin/nixctl/translations/en.json` a `<código>.json`, traduce los valores y ejecuta los tests (comprueban que todos los catálogos tengan las mismas claves y variables).

## Desarrollo

```sh
nix shell nixpkgs#python3Packages.pytest -c pytest
nix build                      # ejecuta los tests en el sandbox
```

El contrato entre el motor y sus interfaces es [docs/SPEC.md](docs/SPEC.md); `tests/fixtures/` tiene un ejemplo de cada documento y `tools/fake-nixctl` los sirve para desarrollar el plugin de Noctalia sin tocar el sistema.

## Licencia

[MIT](LICENSE)
