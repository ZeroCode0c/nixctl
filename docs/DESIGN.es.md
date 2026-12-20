# Diseño del grafo de configuración

Este documento explica **por qué** el grafo de configuración es como es. La SPEC
(§15 y §16) dice qué hace cada comando y cada archivo; aquí está la filosofía que
debe seguir cualquier cambio. Si vas a tocar el compilador, añadir una primitiva,
crear un conjunto o dibujar el atlas, léelo entero primero. Si algo de lo que
quieres hacer contradice este documento, el cambio está mal planteado o este
documento necesita revisarse antes; no lo resuelvas con una excepción callada.

Al final (§10) se dice qué parte está implementada y cuál no.

---

## 1. El problema

Una configuración de NixOS para varias máquinas crece por acumulación. Cada
herramienta nueva se reparte en varios archivos (el paquete aquí, su alias en la
configuración de la shell, su grupo en la del usuario), las diferencias entre
máquinas se escriben como `if host == "…"` dentro de módulos que deberían ser
generales, y la única forma de saber qué tiene una máquina y por qué es recordarlo.

Lo que se quiere es poder **ver** la configuración como un grafo, a la
profundidad que haga falta (máquinas, ecosistemas, herramientas, la configuración
inmediata de una herramienta), y **editarla** desde ahí: conectar un ecosistema a
una máquina, apagar una pieza concreta en una sola máquina, copiar una
configuración entera a otra máquina o agrupar máquinas. Y que un compilador impida
romper las abstracciones, para no depender de la memoria de quien escribe.

Dos ideas sostienen todo lo demás:

1. **El orden visual sale del orden estructural.** Si las piezas del sistema están
   bien clasificadas, la vista sale ordenada sola. No se arregla el desorden
   dibujándolo bonito.
2. **Un ecosistema no es una pieza.** Docker no es una cosa: es un servicio, una
   interfaz de terminal, unos alias y un permiso. Tratar un ecosistema como una
   primitiva es la fuente principal del desorden.

## 2. Dos ejes: qué es una pieza y para qué sirve

Cada pieza de configuración tiene un **tipo**, rígido y único, que dice qué *es*.
Además puede **pertenecer** a cualquier número de conjuntos, que dicen para qué
*sirve*. Son ejes independientes y no se mezclan nunca.

### 2.1 Tipos de primitiva

| Tipo | Qué es | Ejemplos |
|---|---|---|
| **Hecho** | Algo verdadero de la máquina, no una preferencia | discos, GPU, interfaz Wi-Fi, `stateVersion` |
| **Política** | Comportamiento de todo el sistema sin herramienta propia | locale, zram, GC de Nix, firewall |
| **Paquete** | Un binario disponible y nada más | `jq`, `ripgrep` |
| **Programa** | Una herramienta con su configuración | git, yazi, tmux, lazydocker |
| **Servicio** | Un proceso que corre solo, con estado y quizá puertos o secretos | el motor de docker, mpd, jellyfin |
| **Fragmento** | Lo que una primitiva aporta *dentro de otra* | los alias de lazydocker en zsh, un lenguaje en Neovim |
| **Efecto** | Un script que cambia estado fuera del store al activar | crear `~/WS`, sembrar wallust |
| **Ajuste** | Un valor tipado que no es sí/no | perfil gráfico, distribución de teclado, kernel |

**Regla:** una primitiva tiene **un solo tipo**. Si para describir algo necesitas
dos tipos («es un servicio y además trae una TUI»), son dos primitivas y,
probablemente, un conjunto que las agrupa.

Lo que parece un tipo y no lo es, es un **atributo** de una primitiva: su origen
(nixpkgs, overlay, input propio), cómo se configura (Nix, dots, mixta), su ámbito
(sistema, usuario) o su rol en una relación entre máquinas (servidor, cliente).

### 2.2 Fragmentos y efectos cuelgan de su origen

Un fragmento no se pone ni se quita por sí solo: **lo arrastra su origen**. Los
alias de lazydocker existen porque lazydocker está; si lazydocker se apaga, sus
alias desaparecen con él, sin que nadie tenga que acordarse de quitarlos de la
configuración de zsh. Por eso un fragmento se declara **junto a su origen** y no en
el archivo de destino. El destino (zsh) no sabe de quién le llegan las piezas.

Lo mismo vale para los efectos: pertenecen a su dueño.

En el grafo, un fragmento es un nodo hijo de su origen, con una arista hacia su
destino. Se puede apagar por separado (lazydocker sí, sus alias no), pero nunca se
puede encender sin su origen.

### 2.3 Conjuntos

Un **conjunto** es un nodo con nombre que contiene primitivas y otros conjuntos.
No tiene tipo, porque es heterogéneo por naturaleza. Hay dos usos, que son el mismo
mecanismo:

- **Ecosistema:** lo que sirve a un propósito (docker, python, música).
- **Rol de máquina:** lo que se asigna a varias máquinas («dev», «escritorio
  completo»). Es la forma de agrupar máquinas: un rol es un conjunto puesto en
  todas ellas.

Un conjunto es independiente de las máquinas y de los usuarios: lo pone quien lo
quiera. El caso que motivó esto es `bob`, el conjunto de lo que necesita una
persona, que no es ni una máquina ni un usuario del sistema: lo pone la máquina
donde trabaje.

## 3. Lo general y lo específico

Toda primitiva se parte en dos lados que no se tocan:

- **Lo general** vive en el directorio de la primitiva: su interfaz (los *huecos*,
  campos que la primitiva no decide) y su implementación, escrita solo en función
  de esos huecos.
- **Lo específico** vive fuera, como datos: qué máquina o qué usuario la usa y con
  qué valores.

**Un módulo general nunca sabe para quién se construye.** No recibe el nombre de la
máquina ni el del usuario, y no puede preguntar por ellos. Lo que dependa de quién
lo usa es un hueco, y el valor lo pone el lado específico. Esto no es una
recomendación de estilo: el compilador quita esos argumentos y rechaza el módulo
que los pide (§8).

### 3.1 Quién decide qué: los alcances

Cada hueco declara quién lo decide:

| Alcance | Lo decide | Dónde se escribe | Ejemplo |
|---|---|---|---|
| `host` | la máquina | `hosts/<H>/host.toml` | que el motor de docker corra |
| `user` | el usuario, en cualquier máquina | `users/<U>/user.toml` | su identidad de git |
| `user@host` | el usuario, en una máquina concreta | `users/<U>/on/<H>.toml` | su carpeta de música en desktop |

**El usuario es una abstracción propia, no un detalle de la máquina.** Lo suyo
viaja con él a cualquier máquina que lo aloje. La máquina dice a quién aloja y nada
más sobre él.

## 4. El grafo

```
máquina ──usa──▶ conjunto ──contiene──▶ conjunto ──contiene──▶ primitiva ──▶ fragmento
   │                                                              │
   └──usa──▶ primitiva                                    huecos con valores
usuario ──usa──▶ …   (lo mismo, con sus propias aristas)
```

- Los **nodos** son conjuntos, primitivas y fragmentos. Cada uno tiene un nombre
  único en todo el grafo: un conjunto y una primitiva no pueden llamarse igual.
  Por eso el ecosistema se llama `docker` y su servicio `docker-engine`.
- Las **aristas de uso** salen de quien pone algo (una máquina, un usuario, un
  conjunto) hacia lo que pone.
- **Un nodo es uno solo, compartido.** Dos máquinas que usan `docker` están
  conectadas al mismo nodo, no a dos copias. Copiar una configuración a otra
  máquina es conectar esa máquina al mismo conjunto, nunca duplicar valores.

### 4.1 Encendido es alcanzable

**Una primitiva está encendida para quien la usa si y solo si es alcanzable desde
sus aristas de uso.** No hay un interruptor aparte que haya que mantener en
sincronía con el grafo: estar conectado *es* estar encendido.

Para una máquina, lo alcanzable se calcula desde lo que pone su `host.toml`. Para
un usuario en esa máquina, desde lo que pone la máquina más lo que pone él. Un
conjunto que llega por dos caminos (un rombo) cuenta una sola vez.

### 4.2 Apagar es cortar un nodo, a cualquier profundidad

Quien usa un conjunto puede apagar **cualquier nodo de su árbol, por profundo que
esté**, sin tocar el conjunto:

```toml
# hosts/laptop/host.toml
use = ["dev"]              # dev contiene docker, que contiene lazydocker
off = ["lazydocker"]       # en laptop, lazydocker no; el resto de dev, sí
```

La regla es de alcanzabilidad: **se quita el nodo cortado, y queda apagado todo lo
que solo se alcanzaba a través de él.** Lo que también llega por otro camino que no
pasa por un corte sigue encendido. Cortar `docker` apaga el motor, lazydocker y sus
alias; cortar `lazydocker` apaga lazydocker y sus alias y deja el motor; cortar el
fragmento `lazydocker/aliases` deja lazydocker sin alias.

Como cada nodo aparece una sola vez en el árbol de quien lo usa, **el nombre basta
para señalarlo**: no hacen falta rutas. Si `lazydocker` llega por `dev` y por
`ops`, cortarlo lo apaga en esa máquina, venga de donde venga. Es lo que se espera
de «en esta máquina no quiero lazydocker».

Un corte vive **en el archivo de quien usa**, nunca en el conjunto. El conjunto
sigue igual para todos los demás. En el dibujo, la máquina sigue conectada al
ecosistema; lo que cambia es su arista: lleva marcado qué partes apagó.

Un conjunto también puede cortar dentro de lo que incluye (`dev` incluye `docker`
pero sin `lazydocker`). Eso cambia el conjunto para todos los que lo usan, y es la
forma de decir «este rol nunca lleva esa pieza».

Desconectar y apagar son operaciones distintas:

- **Desconectar** es quitar la arista (`use`): la máquina deja de tener el
  ecosistema entero, y nada de él aparece en su vista.
- **Apagar** es cortar un nodo (`off`): la máquina sigue en el ecosistema y se ve
  qué parte rechazó.

### 4.3 Cortar sin romper

Apagar un nodo nunca rompe la compilación en silencio. Si otro nodo que sigue
encendido lo necesita (un fragmento sin su origen, una primitiva que requiere
otra), es un error que dice quién lo necesita y qué opciones hay: cortar también
al que lo necesita, o no cortar.

El alcance también limita los cortes. Un usuario puede apagar lo de alcance
usuario que le llega de la máquina (su TUI, sus alias), pero no un servicio de la
máquina: eso lo decide la máquina.

La regla exacta va por **mitades**: la máquina enciende y apaga las mitades de
sistema; cada usuario, las de usuario. Una primitiva con las dos (por ejemplo
`packages`) la puede traer o cortar un usuario, y eso solo afecta a su mitad de
usuario; su mitad de sistema la sigue decidiendo la máquina. Lo que no tiene
mitad de usuario (un servicio) no lo puede tocar el usuario.

Al revés, la máquina sí manda sobre lo de sus usuarios: un `off` en el archivo de
la máquina corta también lo que traen sus usuarios («en esta máquina no hay
ncmpcpp, lo traiga quien lo traiga»).

### 4.4 Lo que un conjunto pide fuera del alcance de quien lo pone

Un usuario puede poner un conjunto que contiene un servicio de la máquina (algo
sin mitad de usuario). El usuario no decide la máquina, así que eso no enciende
nada: es un **requisito**.
Si la máquina no tiene ese servicio, la compilación falla diciendo «tu conjunto
necesita docker-engine y esta máquina no lo tiene; ponlo en la máquina o pon el
conjunto en la máquina». Nunca se enciende un servicio de sistema porque un
usuario lo pidió.

## 5. Valores: el más cercano decide

Los huecos toman su valor por capas. **La regla es que decide el más cercano a
quien usa:**

1. El valor por defecto de la primitiva es el más lejano.
2. Un conjunto decide sobre lo que incluye: si `dev` fija un valor que `docker`
   también fija, gana `dev`.
3. El archivo propio de quien usa decide sobre todos sus conjuntos.
4. Para un usuario, su archivo en una máquina concreta decide sobre su archivo
   general.

Si dos conjuntos que no se contienen entre sí dan valores distintos al mismo hueco,
es un **conflicto**. No gana ninguno por orden de lista: es un error, y lo resuelve
cualquiera que esté más cerca de los dos (un conjunto que incluya a ambos, o el
archivo propio).

Las listas que se declaran como suma (`merge = "union"`) no tienen conflictos:
cada capa añade sus elementos. Así varios conjuntos pueden colgar paquetes en la
misma lista sin pisarse.

Que el archivo propio cambie un valor de un conjunto no es un error ni un aviso: es
una decisión legítima de esa máquina, y se registra como **desvío** (§6) para que
se vea.

## 6. Lo uniforme no se ve, lo distinto sí

El grafo tiene que ser legible con muchas máquinas. Por eso la diferencia es lo
único que se dibuja:

- Si todas las máquinas que usan `docker` lo usan igual, el atlas muestra solo las
  aristas: no hay nada que mirar.
- Si una máquina corta un nodo o cambia un valor, su arista lleva la marca, y el
  nodo afectado aparece apagado o distinto **solo en la vista de esa máquina**.

El compilador calcula esos **desvíos** (por conjunto: quién lo usa y, por nodo,
quién lo corta o le cambia valores), y de ellos salen **sugerencias**:

- Si **todas** las máquinas que usan un conjunto cortan el mismo nodo, ese nodo
  sobra en el conjunto: se sugiere quitarlo del conjunto.
- Si todas las que usan un conjunto le dan el mismo valor a un hueco, ese valor
  pertenece al conjunto: se sugiere moverlo.
- Si un conjunto no lo usa nadie, se dice.

Son sugerencias, no errores: el usuario decide si refactoriza. Pero el sistema
tiende a ordenarse solo, porque cada redundancia se hace visible.

## 7. Niveles de colapso

Se ve a la profundidad que haga falta, y cada nivel se puede plegar:

```
máquinas → conjuntos → conjuntos incluidos → primitivas → fragmentos y huecos → opciones de NixOS / archivos de dots
```

A veces se quiere ver un ecosistema entero, a veces una herramienta del
ecosistema, a veces la configuración inmediata de esa herramienta. Es el mismo
grafo a distintas profundidades. El atlas solo dibuja: lee el grafo que publica el
compilador (`nixctl graph --json`) y edita mediante `nixctl spec`, que vuelve a
compilar y deshace el cambio si rompe algo. Nunca escribe archivos por su cuenta ni
decide valores.

Operaciones del atlas y lo que hacen en los archivos:

| En el atlas | En los archivos |
|---|---|
| Conectar una máquina a un ecosistema | añade el conjunto a `use` en `host.toml` |
| Desconectarla | lo quita de `use` |
| Apagar un nodo en una máquina | añade el nodo a `off` en `host.toml` |
| Apagar un nodo para un usuario | añade el nodo a `off` en `user.toml` o `on/<H>.toml` |
| Quitar un nodo del ecosistema para todos | lo quita del conjunto (o lo corta dentro del conjunto) |
| Cambiar un valor en una máquina | escribe el hueco en `host.toml` (queda como desvío) |
| Agrupar máquinas | crea un conjunto de rol y lo conecta a cada una |

## 8. El compilador: que la memoria no haga falta

Cada regla de este documento la comprueba el compilador; ninguna depende de que
alguien se acuerde. Las comprobaciones están en tres capas, de la más fuerte a la
más débil:

1. **Por construcción.** Lo que un módulo no recibe, no lo puede usar: las mitades
   de una primitiva reciben solo los argumentos propios del sistema de módulos
   (`config`, `options`, `lib`, `pkgs`, `modulesPath`, `utils`) y los `inputs`
   que la instancia elige darles; nunca la máquina, el usuario, `osConfig` ni
   ningún otro `specialArg`. El nombre de la máquina existe como dato
   (`<ns>.host.name`, para mostrarlo o nombrar algo), y el análisis impide que el
   código lo compare con un nombre concreto. Los valores de los huecos son opciones de solo lectura con un
   único escritor, el compilador; cualquier otro módulo que los escriba no compila,
   ni siquiera con `mkForce`.
2. **Por tipos.** Cada archivo de especificación se valida contra los huecos
   declarados: primitiva o nodo desconocido, tipo equivocado, alcance equivocado
   (diciendo en qué archivo va), conflicto, ciclo, requisito incumplido, corte que
   rompe una dependencia. **Todos los errores se informan juntos**, cada uno con el
   archivo y la forma de arreglarlo.
3. **Por análisis.** Lo que Nix no puede impedir se busca en el código: ningún
   archivo de una primitiva nombra una máquina o un usuario en su código (los
   comentarios no cuentan), ni lleva rutas absolutas bajo `/home/` (una ruta del
   repo como `modules/home/…` no lo es).

Y una comprobación de **conformidad** sobre todo el repositorio, no solo sobre lo
ya migrado: cada módulo es parte de una primitiva o figura en una lista explícita
de pendientes con su tipo previsto. Los módulos que todavía ramifican por máquina
son deuda conocida y anotada; la deuda se muestra y **solo puede bajar**. Un módulo
nuevo que no está clasificado, o que ramifica por máquina, es un error.

Un solo vocabulario: los archivos y las declaraciones usan siempre los mismos
nombres en inglés (`use`, `off`, `slots`, `scope`…). Traducir archivos de
configuración solo duplica lo que el compilador tiene que entender. Lo único
traducido son los mensajes.

## 9. Cómo decidir dónde va algo

Ante una pieza nueva, en este orden:

1. **¿Es verdad de la máquina, no una preferencia?** Es un hecho, en el
   `host.toml` de esa máquina.
2. **¿Es un binario sin configuración?** Un paquete: una entrada en una lista de
   paquetes (de la máquina, del usuario o de un conjunto).
3. **¿Es una herramienta que se configura?** Un programa. **¿Corre sola, con
   estado?** Un servicio. **¿Es un valor elegible?** Un ajuste. **¿Es
   comportamiento general sin herramienta?** Una política. Cada uno es una
   primitiva propia.
4. **¿Es algo que una herramienta mete en otra** (un alias en zsh, un lenguaje en
   Neovim, un grupo de usuario)? Un fragmento, declarado junto a su origen.
5. **¿Es un script que toca estado fuera del store?** Un efecto, de su dueño.
6. **¿Son varias piezas que van juntas para un propósito o un rol?** Un conjunto.
   Nunca una primitiva más grande.
7. **¿Depende de quién lo usa?** Es un hueco de la primitiva, con el alcance de
   quien lo decide. Nunca un `if` dentro del módulo.

Errores que este diseño existe para evitar:

- Una primitiva que mezcla tipos. La primera primitiva docker metía el servicio,
  lazydocker y los alias en una sola, y por eso no se podía apagar solo la TUI.
- Un `if host == "…"` dentro de un módulo general.
- Copiar valores entre máquinas en lugar de poner el mismo conjunto.
- Declarar un fragmento en el archivo de destino (el alias en `zsh.nix`) en lugar
  de junto a su origen.
- Poner en la máquina lo que es del usuario, o al revés.
- Resolver un caso raro con una excepción en el compilador en lugar de revisar
  este documento.

## 10. Estado

Implementado (SPEC §16): todo lo de §2 a §8, salvo lo que se lista abajo.
Primitivas con huecos y alcances; nodos propios (fragmentos y efectos) que
cuelgan de su origen; `use` y `off` en máquinas, usuarios y conjuntos, con
encendido por alcanzabilidad y cortes a cualquier profundidad; dependencias
(`needs`); requisitos; «el más cercano decide», con desvíos en lugar de avisos;
sugerencias (nodo que todos cortan, conjunto sin usar); mitades que no ven la
máquina ni el usuario; opciones de solo lectura; la comprobación de nombres; la
conformidad de todo el repositorio con la deuda anotada; el grafo publicado y
`nixctl graph|check|explain|spec`, con `spec off|on` para cortar y deshacer.

Pendiente:

1. **El atlas** (§7): un modal que lee el grafo y edita con `nixctl spec`.
2. La sugerencia de mover un valor que todos repiten al conjunto (§6).
3. **Migrar** lo que queda en la lista de pendientes, empezando por la deuda
   más alta.

Fuera de este diseño por ahora: los roles entre máquinas (servidor y cliente de
syncplay, NFS), que son aristas entre máquinas y no de uso; y las primitivas
locales de una sola máquina.
