# restock-telegram

Avisos de reposición de tallas de Zara, ASOS y Bershka por Telegram, ejecutados desde GitHub Actions.

Este proyecto **no es oficial de Zara, ASOS ni Bershka**. Consulta páginas públicas de producto y envía mensajes mediante tu propio bot de Telegram. Úsalo de forma personal y razonable.

---

## Limitación importante (léela antes de nada)

**No hay garantía de que las comprobaciones funcionen, ni desde GitHub Actions ni en local.**

- Los runners de GitHub comparten rangos de IP conocidos. Akamai (la protección de Zara y Bershka) puede responder con un desafío `bm-verify`, un `403` o una página intermedia en lugar de la ficha del producto.
- **Prueba real (2026-12-09):** desde un Mac con IP doméstica, una petición con `requests` a una ficha de Zara devolvió **HTTP 200, 2.505 bytes**, con `bm-verify` en el cuerpo y **sin `viewPayload`**. Un `200` no significa que se haya leído el producto: puede ser una página de desafío.
- Las estrategias A/B/C usan `requests` y pueden recibir ese bloqueo. La **estrategia D** abre un **Chromium headless con Playwright + playwright-stealth**, deja que el navegador ejecute el JavaScript de Akamai y vuelve a leer el payload de la página ya cargada (`window.zara.viewPayload` en Zara; estado Nuxt/Pinia en Bershka).
- **ASOS no funciona con `requests`**: las peticiones HTTP directas reciben `403` o timeout. Sus fichas se comprueban con el navegador (Playwright/Chromium), así que `playwright_enabled` debe seguir en `true`.
- **Bershka tampoco funciona con `requests`**: las peticiones directas reciben `403`/Akamai. La ficha se carga con Playwright/Chromium y se lee del estado Nuxt/Pinia (`window.__NUXT__.pinia.productDetail.currentProduct`), no del HTML plano. `playwright_enabled` debe seguir en `true`.
- La estrategia D es **best-effort**: puede superar desafíos JavaScript básicos, pero **no resuelve un CAPTCHA real ni detección avanzada de bots**. Si una tienda pide una verificación interactiva, la comprobación queda bloqueada y se avisa por Telegram.
- El script detecta el bloqueo, guarda `last_check_status="blocked"` y envía un diagnóstico al primer chat configurado. El estado de stock ya confirmado se conserva; no se inventa ni se pierde. El proceso sale con 0 para que un error de producto no marque el workflow como fallido.
- **Ejecutar en local no garantiza nada:** la prueba anterior era precisamente desde una IP doméstica. Playwright amplía las opciones, pero un **self-hosted runner** o una IP distinta tampoco eliminan el riesgo de CAPTCHA o bloqueo.

En resumen: esto es un aviso best-effort, no un monitor garantizado en tiempo real.

---

## Qué hace

1. Lee `config.json`.
2. Comprueba cada producto y talla habilitados en la ficha pública de Zara, ASOS o Bershka, con un intervalo mínimo entre peticiones. En Zara intenta primero `requests` (A/B/C); si no consigue una ficha válida (por ejemplo, por un bloqueo de Akamai) y `playwright_enabled` es `true`, prueba la estrategia D con un Chromium headless. En ASOS las peticiones directas reciben `403` o timeout, y en Bershka `403`/Akamai, así que se usa el navegador; en Bershka la ficha se lee del estado Nuxt/Pinia, no del HTML plano.
3. Exige varias comprobaciones consecutivas con stock (`required_confirmations`, por defecto 2) antes de avisar.
4. Envía un mensaje de Telegram a cada `chat_id`, de forma idempotente: el cooldown es por producto/talla (watch item) y los envíos pendientes se guardan por chat.
5. Guarda el estado en `state.json`. En GitHub Actions ese archivo se conserva mediante la caché, nunca se commitea.
6. Si hay un error controlado (por ejemplo, una talla que ya no existe o un bloqueo), avisa al primer chat con un diagnóstico y limita esos avisos con `error_notify_cooldown_minutes`.

## Arquitectura

```text
                     ┌──────────────────────┐
  config.json ──────►│    check_stock.py    │──────► Telegram Bot API ───► tus chats
  (productos, chats, │  orquesta el chequeo │
   tiempos)          └──────┬────────┬──────┘
                            │        │
                   ┌────────▼───┐  ┌─▼───────────┐
                   │ zara.py /  │  │  state.py   │
                   │ asos.py /  │  │ state.json  │
                   │bershka.py  │  └──┬──────────┘
                   └──┬──────┬──┘     │
                      │      │        ▼
        A/B/C (Zara): │      │   state.json local /
        requests ─────┘      │   caché de GitHub Actions
        (www.zara.com)       │ D: Zara si A/B/C fallan;
                             │    ASOS y Bershka siempre
                    ┌────────▼─────────────┐
                    │ playwright_browser.py│
                    │ Chromium headless +  │
                    │ playwright-stealth   │
                    └──────────┬───────────┘
                               ▼
      www.zara.com / www.asos.com / www.bershka.com
```

- `zara.py`: descarga y parsea fichas de Zara. Las estrategias A/B/C usan `requests`; la D delega en el navegador cuando A/B/C no consiguen una ficha válida.
- `asos.py`: descarga y parsea fichas de ASOS. Las peticiones directas reciben `403` o timeout, así que usa el navegador (estrategia D).
- `bershka.py`: descarga y parsea fichas de Bershka. También requiere el navegador (`403`/Akamai con peticiones directas) y lee el estado Nuxt/Pinia (`window.__NUXT__.pinia.productDetail.currentProduct`).
- `playwright_browser.py`: abre Chromium headless con `playwright-stealth`, espera a que cargue la ficha y devuelve el HTML renderizado para que el cliente de cada tienda lo parsee (`viewPayload` en Zara, estado Nuxt/Pinia en Bershka).
- `state.py`: lee y escribe el estado (confirmaciones, cooldowns, pendientes y `last_check_status`).
- `check_stock.py`: CLI principal y ciclo de vida del navegador; `playwright_enabled` controla si se intenta la estrategia D.
- `list_products.py`: muestra la configuración y el estado, sin red.

---

## Requisitos

- Python 3.11 o superior (GitHub Actions usa 3.11; en local sirve cualquier versión 3.11+).
- Dependencias de `requirements.txt`: `requests`, `playwright` y `playwright-stealth`.
- El navegador Chromium de Playwright:
  - **macOS / Windows (local):** `python -m playwright install chromium`.
  - **Ubuntu / GitHub Actions:** `python -m playwright install --with-deps chromium` (instala también las librerías del sistema).
- Una cuenta de GitHub.
- Telegram instalado.
- Una o más URLs de producto de Zara, ASOS o Bershka y la etiqueta exacta de la talla.

La primera instalación del navegador descarga Chromium (alrededor de 170 MB comprimidos; más en disco) y puede tardar uno o dos minutos según la conexión. Tiempo estimado de puesta en marcha: unos 10-15 minutos.

---

## 1. Crear el bot de Telegram con @BotFather

1. Abre Telegram y busca `@BotFather` (aparece con verificación azul).
2. Pulsa **Start** o envía `/start`.
3. Envía `/newbot`.
4. Escribe un nombre visible, por ejemplo `Restock Zara`.
5. Escribe un usuario único que termine en `bot`, por ejemplo `restock_zara_oi_bot`.
6. BotFather responderá con una cadena larga (el token, con dos partes separadas por `:`). **Cópiala ahora**: no se vuelve a mostrar completa.
7. No lo pegues en `config.json`, ni en el README, ni en un commit. En GitHub irá como secreto (paso 4).

Captura (transcripción de ejemplo; los textos de BotFather pueden cambiar ligeramente):

```text
Tú:      /newbot
BotFather: Alright, a new bot. How are we going to call it?
           Please choose a name for your bot.
Tú:      Restock Zara
BotFather: Good. Now let's choose a username for your bot.
           It must end in `bot`. Like this, for example: TetrisBot or tetris_bot.
Tú:      restock_zara_oi_bot
BotFather: Done! Congratulations on your new bot. You will find it at
           t.me/restock_zara_oi_bot.
           ...
           Use this token to access the HTTP API:
           <TOKEN_QUE_MUESTRA_BOTFATHER>
           ...
           Keep your token secure and store it safely.
```

El bloque no contiene ningún token real: `<TOKEN_QUE_MUESTRA_BOTFATHER>` es un marcador; BotFather mostrará ahí una cadena larga. Si alguna vez expones el token real, abre BotFather, envía `/revoke` y genera uno nuevo.

---

## 2. Obtener los chat_id con @userinfobot

Cada persona que quiera recibir avisos en privado debe hacer dos cosas:

1. Abrir **tu** bot (por ejemplo `@restock_zara_oi_bot`) y pulsar **Start** o enviar `/start`. Si no lo hace, Telegram responderá `chat not found` cuando el bot intente escribirle.
2. Obtener su ID con `@userinfobot`.

Pasos para el ID:

1. Busca `@userinfobot` en Telegram.
2. Pulsa **Start** o envía `/start`.
3. Copia el número que aparece junto a `Id:`.

Captura (transcripción de ejemplo):

```text
Tú:          /start
@userinfobot: Id: 123456789
              First: Oi...
              Username: @ejemplo
              Language: es
```

- Para un **grupo**, añade tu bot al grupo y añade también `@userinfobot`; envía `/start@userinfobot` dentro del grupo o reenvía un mensaje del grupo a `@userinfobot` en privado. El ID de un grupo es **negativo**, por ejemplo `-1001234567890`.
- En el secreto `TELEGRAM_CHAT_IDS` puedes usar `[123456789, 987654321]` o `123456789,987654321`.
- El ID de `@userinfobot` es tu ID de usuario; sirve para que tu bot te escriba en privado **solo si antes has enviado `/start` a tu bot**.

---

## 3. Crear el repositorio en GitHub y subir los archivos

1. Entra en [github.com](https://github.com) y pulsa **+** (arriba a la derecha) > **New repository**.
2. Nombre: `restock-telegram`.
3. Visibilidad: **Private** (recomendado; el repo contendrá IDs de chat y URLs).
4. Pulsa **Create repository**.
5. Sube el proyecto:
   - **Opción web:** **Add file** > **Upload files**, arrastra todos los archivos y carpetas del proyecto (incluida `.github/`, que es una carpeta oculta; en macOS puedes mostrarla con `Cmd + Shift + .`). Después pulsa **Commit changes**.
   - **Opción git:**

     ```bash
     git init
     git add .
     git commit -m "Initial restock-telegram setup"
     git branch -M main
     git remote add origin https://github.com/TU_USUARIO/restock-telegram.git
     git push -u origin main
     ```

6. **No subas** `.venv/`, `state.json` ni `.env`. El `.gitignore` ya los excluye.

La estructura mínima que debe quedar en GitHub es la del apartado [Estructura de archivos](#15-estructura-de-archivos). El workflow vive en `.github/workflows/check.yml`; si esa ruta no existe, la pestaña Actions no mostrará el workflow.

---

## 4. Configurar el secreto TELEGRAM_BOT_TOKEN

Ruta exacta en GitHub:

1. Abre tu repositorio.
2. Pestaña **Settings**.
3. Menú izquierdo: **Secrets and variables** > **Actions**.
4. Botón **New repository secret**.
5. Rellena:

   | Campo | Valor |
   |---|---|
   | **Name** | `TELEGRAM_BOT_TOKEN` |
   | **Secret** | el token que te dio BotFather |

6. Pulsa **Add secret**.

El nombre debe ser exactamente `TELEGRAM_BOT_TOKEN`. El workflow lo inyecta como variable de entorno; el script le da prioridad sobre el campo `telegram_bot_token` de `config.json`. GitHub oculta el valor en los logs, pero aun así no lo imprimas nunca.

### Secreto TELEGRAM_CHAT_IDS

Crea un segundo secreto en el mismo sitio:

| Campo | Valor |
|---|---|
| **Name** | `TELEGRAM_CHAT_IDS` |
| **Secret** | `[123456789, 987654321]` o `123456789,987654321` |

El script acepta una lista JSON o IDs separados por comas. Si el secreto existe, tiene prioridad sobre `config.json`. Así los IDs no aparecen en el código público.

---

## 5. Editar `config.json`

En GitHub, abre `config.json` > icono del lápiz (**Edit this file**) y cambia como mínimo:

- `chat_ids`: déjalo como `[]`; los IDs van en el secreto `TELEGRAM_CHAT_IDS`.
- `products`: tus productos y tallas (Zara, ASOS y Bershka en la misma lista).
- `playwright_enabled`: déjalo en `true`. Es necesario para ASOS y Bershka (que no funcionan con `requests`) y para que Zara intente la estrategia D cuando `requests` falla. Si lo pones en `false`, solo se usarán `requests` y los productos ASOS y Bershka fallarán.

Deja `telegram_bot_token` como `""`. El token llega por el secreto.

Después pulsa **Commit changes**. En local puedes validar el JSON antes de subirlo:

```bash
python3 -m json.tool config.json
```

### Referencia de claves

| Clave | Tipo | Por defecto | Para qué |
|---|---|---|---|
| `telegram_bot_token` | string | `""` | Token del bot. En GitHub debe quedarse vacío; se usa el secreto. |
| `chat_ids` | array | `[]` | Déjalo vacío en GitHub; los IDs van en el secreto `TELEGRAM_CHAT_IDS`. Privados positivos; grupos negativos. |
| `request_timeout_seconds` | int | `20` | Timeout de cada petición HTTP. |
| `min_interval_seconds` | number | `2` | Pausa mínima entre peticiones a Zara, ASOS y Bershka. |
| `required_confirmations` | int | `2` | Comprobaciones consecutivas con stock antes de avisar. |
| `cooldown_minutes` | int | `30` | Minutos mínimos entre avisos del mismo producto/talla (watch item). No es por chat. |
| `error_notify_cooldown_minutes` | int | `360` | Minutos entre diagnósticos de error. |
| `notify_when_first_seen_in_stock` | bool | `false` | Permite que la primera observación de stock (producto ya disponible al añadirlo) pueda avisar. **No salta las confirmaciones.** |
| `playwright_enabled` | bool | `true` | Activa la estrategia D: si `requests` (A/B/C) no consigue una ficha válida de Zara (por ejemplo, por `bm-verify`), intenta cargarla con Chromium headless + stealth. ASOS y Bershka requieren esta estrategia porque sus peticiones directas reciben `403`/Akamai o timeout. No resuelve CAPTCHAs reales; es best-effort. |
| `products` | array | `[]` | Lista de productos a vigilar. |

Las claves que empiezan por `_` (por ejemplo `_help` o `_comment`) se ignoran: son comentarios, porque JSON no admite comentarios reales.

---

## 6. Añadir productos y tallas

Cada producto es un objeto dentro de `products`. Puedes mezclar productos de Zara, ASOS y Bershka en la misma lista; el checker elige el cliente según la URL:

```json
{
  "name": "Cazadora relaxed fit efecto piel",
  "url": "https://www.zara.com/es/es/cazadora-relaxed-fit-efecto-piel-p08281401.html?v1=547126797&v2=2436823",
  "size": "M",
  "enabled": true
}
```

### URL (Zara)

Copia la URL **tal cual** desde la barra del navegador, en la ficha del producto. Formatos de ficha aceptados:

- **Referencia actual `pT`:** `https://www.zara.com/es/es/<nombre>-pT<referencia>.html?v1=<v1>&v2=<v2>`, por ejemplo `...-pT9946345539.html?v1=...&v2=...`.
- **Referencia legacy `p<dígitos>`:** `https://www.zara.com/es/es/<nombre>-p<referencia>.html`, con query (`?v1=<v1>&v2=<v2>`) o sin ella. Es el formato de las fichas más antiguas, como las de los ejemplos.

La referencia puede ser `p` + dígitos (por ejemplo `p08281401`) o `pT` + dígitos (por ejemplo `pT9946345539`). **Las URLs de categoría o listado se rechazan**, por ejemplo `https://www.zara.com/es/es/mujer-cazadoras-l1119.html`: no son una ficha y no permiten saber la talla.

### Talla

`size` debe coincidir **exactamente** con la etiqueta visible del selector de tallas de la tienda. En Zara: `XS`, `S`, `M`, `L`, `XL`, `36`, `38`, `EU 38`, `Única`, etc. En ASOS: `EU 38`, `UK 8`, `US 4`, `M`, `One Size`, etc. (la tienda de la URL manda; ver [Productos de ASOS](#productos-de-asos)). En Bershka: `XS`, `S`, `M`, `L`, `XL`, `XXS`, etc., tal y como los muestra la ficha (ver [Productos de Bershka](#productos-de-bershka)). Si no coincide, el log mostrará `size_not_found`.

Puedes vigilar varias tallas del mismo producto con `sizes` en lugar de `size`:

```json
{
  "name": "Cazadora relaxed fit efecto piel",
  "url": "https://www.zara.com/es/es/cazadora-relaxed-fit-efecto-piel-p08281401.html?v1=547126797&v2=2436823",
  "sizes": ["S", "M", "L"],
  "enabled": true
}
```

Usa `size` **o** `sizes`, no ambos.

### Color (opcional)

Si la ficha tiene varios colores y la URL no basta para distinguirlos, añade la etiqueta exacta (nombre o ID visible en la ficha):

```json
{
  "name": "Cazadora relaxed fit efecto piel",
  "url": "https://www.zara.com/es/es/cazadora-relaxed-fit-efecto-piel-p08281401.html?v1=547126797&v2=2436823",
  "size": "M",
  "color": "Negro"
}
```

En Zara, si lo omites, se intenta usar el `v1` de la URL (el color de la ficha); si no hay `v1` y la ficha tiene varios colores, fallará con `ambiguous_color`. En ASOS, si hay varios colores y no indicas `color`, también fallará con `ambiguous_color` y te dirá los colores disponibles. En Bershka, el color se elige con `colorId` numérico en la query de la URL (por ejemplo, `?colorId=...`) y ese parámetro se conserva; también puedes usar `color` con el nombre o ID visible. Si no indicas ninguno, se usa el color seleccionado por la ficha y, si hay varios sin selección, fallará con `ambiguous_color`. En Zara y ASOS, añade `color` para resolver la ambigüedad.

### Productos de ASOS

ASOS se comprueba con Playwright/Chromium: las peticiones HTTP directas reciben `403` o timeout. Deja `playwright_enabled` en `true`; en GitHub Actions el workflow ya instala Chromium.

La URL debe ser una ficha de producto con este formato:

```text
https://www.asos.com/es/<marca>/<slug>/prd/<id>
```

También valen otras tiendas (`us`, `uk`, etc.). **La tienda de la URL manda**: determina el país, la moneda y las etiquetas de talla que muestra la ficha. Por eso `size` debe ser exactamente la etiqueta que muestra ASOS para esa tienda: `EU 38`, `UK 8`, `US 4`, `M`, `One Size`, etc.

Ejemplo mínimo:

```json
{
  "name": "Vestido corto naranja ASOS DESIGN",
  "url": "https://www.asos.com/es/asos-design/vestido-corto-naranja-escotado-y-estructurado-con-estampado-abstracto-de-asos-design/prd/208158185",
  "size": "EU 38",
  "enabled": true
}
```

### Productos de Bershka

Bershka se comprueba con Playwright/Chromium: las peticiones HTTP directas reciben `403`/Akamai. Deja `playwright_enabled` en `true`; en GitHub Actions el workflow ya instala Chromium. La ficha no se parsea como HTML plano: se lee del estado Nuxt/Pinia (`window.__NUXT__.pinia.productDetail.currentProduct`) una vez que el navegador ha cargado la página.

Formatos de URL aceptados:

- **Moderna (`c<dígitos>p`):** `https://www.bershka.com/es/<slug>-c<dígitos>p<id>.html`. El segmento de variante puede ser `c0p`, `c1p`, `c1010553064p`, etc.; por ejemplo `https://www.bershka.com/es/sudadera-capucha-doble-manga-efecto-lavado-c0p233392780.html`.
- **Legacy/look (`l`):** `https://www.bershka.com/es/<slug>-l<id>`. El checker sigue el `301` y resuelve la URL moderna (`c<dígitos>p`) equivalente; el `colorId` de la query se conserva.

Para elegir un color, añade `colorId` numérico a la query de la URL (por ejemplo, `...c0p233392780.html?colorId=...`). El Worker de Telegram conserva la URL con `colorId`. También puedes usar `color` con el nombre o ID visible. Si no indicas ninguno, se usa el color seleccionado por la ficha; si hay varios y ninguno queda seleccionado, fallará con `ambiguous_color`.

La talla debe ser exactamente la etiqueta que muestra Bershka: `XS`, `S`, `M`, `L`, `XL`, `XXS`, etc. No la traduzcas ni la conviertas.

Ejemplo mínimo:

```json
{
  "name": "Sudadera capucha doble manga efecto lavado",
  "url": "https://www.bershka.com/es/sudadera-capucha-doble-manga-efecto-lavado-c0p233392780.html",
  "size": "M",
  "enabled": true
}
```

Puedes mezclar Zara, ASOS y Bershka en `products`; para vigilar varias tallas usa `sizes` igual que en Zara.

### Varios productos y pausas

Añade más objetos separados por comas dentro del array. Para pausar uno sin borrarlo:

```json
"enabled": false
```

`enabled` es opcional; si no se indica, se considera habilitado.

---

## 7. Primera ejecución manual en GitHub Actions

No esperes al cron para probar:

1. Abre el repositorio en GitHub.
2. Pestaña **Actions**.
3. En la barra izquierda, selecciona **Check Zara stock**.
4. Botón **Run workflow** (a la derecha).
5. Rama: `main`. Pulsa el botón verde **Run workflow**.
6. Recarga la página, entra en la ejecución y abre el job **Check stock**.
7. Despliega el paso **Install Playwright Chromium** para comprobar que el navegador se instaló.
8. Despliega el paso **Run stock checker** para ver los logs.

Notas:

- El workflow instala las dependencias, restaura la caché de `~/.cache/ms-playwright` (si existe) y ejecuta `python -m playwright install --with-deps chromium`. La primera ejecución descarga Chromium y tarda algo más; las siguientes reutilizan la caché. Aun así, `--with-deps` vuelve a instalar las dependencias del sistema con `apt`, porque no forman parte de esa caché.
- El workflow tiene `timeout-minutes: 10` y `concurrency` para no solapar ejecuciones. La instalación del navegador añade tiempo, pero el límite sigue siendo suficiente en condiciones normales.
- Con `required_confirmations: 2`, la primera ejecución con stock solo registra la primera confirmación; el aviso puede llegar en la siguiente ejecución. `notify_when_first_seen_in_stock: true` **no salta las confirmaciones**: solo permite que la primera observación de stock (por ejemplo, un producto que ya estaba disponible al añadirlo) pueda generar aviso una vez cumplidas las 2 confirmaciones. Para probar de inmediato un producto que ya está en stock, pon temporalmente `notify_when_first_seen_in_stock` en `true` y `required_confirmations` en `1`; después vuelve a `false` y `2`.
- Si el producto está agotado, es normal que no llegue ningún mensaje.
- Si el producto ya estaba en stock la primera vez que se comprobó y `notify_when_first_seen_in_stock` es `false`, no se envía aviso por esa primera observación; es el comportamiento esperado. Activa el flag (y espera las confirmaciones) si quieres recibirlo.
- Si hay un bloqueo de Akamai en Zara (también después de intentar la estrategia D), el primer chat recibirá el diagnóstico `⚠️ Zara ha bloqueado la comprobación (CAPTCHA). Reintentando en el próximo ciclo.` y el job terminará igualmente con éxito.

---

## 8. Ejecución programada

Este repositorio **no usa `schedule` directamente**: el scheduler de GitHub no
está entregando ejecuciones en esta cuenta, ni siquiera en repos públicos. El
workflow de este repo es solo `workflow_dispatch` (manual o cron externo).

La automatización real se hace con un cron externo (**cron-job.org**) cada 5
minutos entre las **08:00 y las 23:59 de Europe/Madrid**. El cron hace un
`POST` a `workflow_dispatch` de este repositorio con un PAT fine-grained.

El relay público antiguo (`restock-telegram-trigger`) ya no se usa; puedes
ignorarlo o borrarlo. cron-job.org llama directamente al workflow de este repo.

- El cron externo usa la zona horaria de Madrid; GitHub puede retrasar unos minutos.
- El botón **Run workflow** de este repo sigue disponible para lanzarlo a mano.
- En un repositorio **público**, los runners estándar de GitHub Actions son
  gratuitos; el límite de 2.000 minutos/mes aplica solo a repos privados.
- Cada ejecución instala Chromium y las dependencias del sistema; no reduzcas
  el intervalo sin motivo.
- Que el workflow esté en verde no significa que Zara, ASOS o Bershka hayan respondido:
  los bloqueos controlados también terminan con éxito.

---

## 9. Cómo leer los logs

Abre **Actions** > ejecución > job **Check stock** > paso **Run stock checker**. Verás líneas del estilo (las marcas de tiempo se omiten; el formato exacto puede variar):

```text
INFO Ficha leída | https://www.zara.com/... | estrategia d
INFO [STOCK] Cazadora relaxed fit efecto piel | talla M | color — | in_stock (pendiente 1/2)
INFO Restock confirmado | Cazadora relaxed fit efecto piel | talla M | preparando aviso
INFO Aviso de restock entregado | Cazadora relaxed fit efecto piel | talla M | chat …6789
INFO [STOCK] Cazadora relaxed fit efecto piel | talla M | color — | out_of_stock (sin cambios)
INFO [STOCK] Cazadora relaxed fit efecto piel | talla M | color — | in_stock (sin cambios)
ERROR [ERROR] Cazadora ... | talla M | color — | size_not_found: ...
ERROR [ERROR] No se pudo leer la ficha | https://www.zara.com/... | blocked: ...
WARNING No se pudo enviar el aviso de restock | ... | chat …6789 | chat not found
INFO Resumen | objetivos=2 | comprobados=2 | errores=0 | avisos_completos=1 | avisos_pendientes=0
```

Qué significan:

- `INFO Ficha leída ... estrategia d`: la ficha se obtuvo con Chromium (estrategia D); `a`, `b` o `c` indican que bastó `requests`. En Bershka siempre se usa el navegador y la ficha se lee del estado Nuxt/Pinia (`window.__NUXT__.pinia.productDetail.currentProduct`).
- `INFO [STOCK]`: observación normal de una talla. `pendiente 1/2` indica que falta otra comprobación con el mismo estado; `sin cambios` indica que ya estaba confirmado y no hay aviso nuevo.
- `INFO Aviso de restock entregado`: el mensaje llegó a ese chat.
- `INFO Resumen`: recuento final de la ejecución (objetivos, comprobaciones, errores y avisos).
- `WARNING`: algo no bloqueante, por ejemplo un envío de Telegram fallido, un estado de stock desconocido o un aviso pendiente.
- `ERROR [ERROR]`: error controlado de un producto (URL, talla, color, parseo o bloqueo). Se registra y, si corresponde, se envía un diagnóstico al primer chat con límite de frecuencia.
- En Zara, `blocked` o `bm-verify` en el texto: Akamai no dejó leer la ficha con las estrategias intentadas (`requests` y, si estaba disponible, la D). Revisa el diagnóstico; probar en local puede seguir bloqueado (ver la limitación al principio).
- Cuando la comprobación de Zara queda bloqueada, el primer chat recibe este diagnóstico exacto: `⚠️ Zara ha bloqueado la comprobación (CAPTCHA). Reintentando en el próximo ciclo.` Es un aviso de bloqueo, no una confirmación de stock.

Un workflow en verde no significa necesariamente que haya stock: los errores controlados se consideran manejados y el proceso sale con 0 para no generar fallos falsos en cada ciclo.

---

## 10. Ejecución local

Requisitos: Python 3.11+.

```bash
git clone https://github.com/TU_USUARIO/restock-telegram.git
cd restock-telegram

python3 --version                  # debe ser 3.11 o superior
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt

# Descarga Chromium para la estrategia D (una sola vez por entorno).
# En Linux, si faltan librerías del sistema: añade --with-deps.
python -m playwright install chromium

export TELEGRAM_BOT_TOKEN="pega_aqui_tu_token"   # Windows: $env:TELEGRAM_BOT_TOKEN = "pega_aqui_tu_token"
```

Si `python3 --version` es anterior a 3.11, instala Python 3.11 o superior y usa el binario correspondiente.

Comandos:

```bash
# Ensayo con red real: hace peticiones a Zara, ASOS o Bershka (requests y, si hace falta,
# Chromium headless), pero NO envía a Telegram ni escribe state.json.
python check_stock.py --dry-run --verbose

# Comprobación real (escribe state.json en el directorio actual)
python check_stock.py

# Ver configuración y estado sin hacer red
python list_products.py

# Opciones disponibles
python check_stock.py --help
python check_stock.py --version
```

`--dry-run` **sí hace peticiones reales a Zara, ASOS o Bershka**: sirve para comprobar si las estrategias A/B/C y la D leen la ficha en tu red. Lo que no hace es enviar mensajes a Telegram ni escribir `state.json`; los avisos que se enviarían se muestran por stdout. Por eso puedes ejecutarlo sin token y sin `chat_ids`. Si no quieres tocar la red, usa `list_products.py`.

También puedes elegir otros archivos:

```bash
python check_stock.py --config config.json --state state.json --verbose
python list_products.py --config config.json --state state.json
```

El `state.json` local está ignorado por git. Si quieres empezar de cero y no hay ninguna ejecución en marcha, borra ese archivo (perderás confirmaciones y cooldowns). Para desactivar la estrategia D en local, pon `"playwright_enabled": false` en `config.json`; así solo se usan las estrategias `requests` y los productos ASOS y Bershka fallarán, porque necesitan navegador.

---

## 11. Estado, caché e idempotencia

- **Local:** `state.json` se crea junto al proyecto y está en `.gitignore`.
- **GitHub Actions:** el workflow usa `actions/cache` con `path: state.json`.
  - Clave de cada ejecución: `restock-state-${{ github.run_id }}-${{ github.run_attempt }}`.
  - `restore-keys: restock-state-` recupera la caché más reciente.
  - Se usa una clave única porque las cachés de Actions son inmutables: con una clave fija, la primera ejecución guardaría el estado y las siguientes no podrían actualizarlo.
  - Se incluye `run_attempt` además de `run_id` porque al relanzar (**Re-run jobs**) se reutiliza el mismo `run_id`; sin `run_attempt`, la clave colisionaría con la del primer intento y el estado actualizado no se guardaría.
  - `state.json` **no se commitea** y no aparece en el repo.
- La caché puede desalojarse (por ejemplo, tras 7 días sin acceso o si el repo supera el límite de 10 GB). Si se pierde, el estado vuelve a empezar: como mucho podrías recibir un aviso repetido o tardar una confirmación más. No es un fallo grave.
- Cada item guarda también `last_check_status`. Si la comprobación termina bloqueada (por ejemplo, por `bm-verify` o un CAPTCHA, con `requests` y/o Playwright), se pone en `"blocked"` y el primer chat recibe el diagnóstico de bloqueo; en Zara el texto es `⚠️ Zara ha bloqueado la comprobación (CAPTCHA). Reintentando en el próximo ciclo.` El `status` confirmado anterior (`in_stock`/`out_of_stock`) **no se modifica**: un bloqueo no se interpreta como “sin stock” ni borra una confirmación previa.
- `required_confirmations: 2` evita avisos por un falso positivo puntual.
- `cooldown_minutes: 30` evita repetir el mismo aviso del mismo producto/talla (watch item); no es un cooldown por chat.
- Los avisos pendientes se guardan **por chat**: si Telegram falla para un chat, se reintenta en la siguiente ejecución sin duplicar los ya enviados.

---

## 12. Solución de problemas

| Síntoma | Causa probable | Solución |
|---|---|---|
| El log dice que falta el token | No existe el secreto o el nombre no coincide | Settings > Secrets and variables > Actions > New repository secret, nombre `TELEGRAM_BOT_TOKEN` |
| El log dice que no hay `chat_ids` | Falta el secreto `TELEGRAM_CHAT_IDS` y `config.json` tiene `"chat_ids": []` | Crea el secreto `TELEGRAM_CHAT_IDS` con los IDs del paso 2 |
| `chat not found` | Esa persona no envió `/start` a tu bot, el ID es incorrecto o el bot no está en el grupo | Abre tu bot y pulsa Start; copia el ID con `@userinfobot`; añade el bot al grupo |
| `size_not_found` | La etiqueta de talla no coincide exactamente (en ASOS debe ser la de la tienda de la URL: `EU 38`, `UK 8`, `US 4`...; en Bershka, `XS`, `S`, `M`, `L`, `XL`...), o el color filtra de más | Copia la etiqueta exacta de la ficha; si hay varios colores, añade o corrige `color` (o `colorId` en Bershka); prueba sin `color` |
| `bm-verify`, `403`, `blocked` o página de challenge en Zara | Akamai bloquea también la estrategia D, o Playwright no llegó a cargar la ficha | No hay fix garantizado: la prueba del 2026-12-09 recibió `bm-verify` incluso desde una IP doméstica. Comprueba que el navegador está instalado y que `playwright_enabled` es `true`; si aun así hay CAPTCHA real, espera al siguiente ciclo o baja la frecuencia. Un self-hosted runner no lo garantiza |
| ASOS da `403`, timeout o no carga la ficha | ASOS necesita Playwright/Chromium y no funciona solo con `requests` | Deja `playwright_enabled: true` e instala Chromium (`python -m playwright install chromium`; en Actions lo hace el workflow); revisa que el paso **Install Playwright Chromium** haya funcionado |
| Bershka da `403`, `blocked` o no carga la ficha | Bershka necesita Playwright/Chromium: las peticiones directas reciben `403`/Akamai | Deja `playwright_enabled: true` e instala Chromium; revisa el paso **Install Playwright Chromium**. Si la página carga pero no aparece `window.__NUXT__.pinia.productDetail.currentProduct`, el estado Nuxt/Pinia puede haber cambiado y el parser necesita actualizarse |
| Playwright dice que falta el navegador (`Executable doesn't exist`) | Chromium no está instalado en ese entorno | En local: `python -m playwright install chromium`. En Ubuntu: `python -m playwright install --with-deps chromium`. En Actions, revisa el paso **Install Playwright Chromium** |
| Error de Playwright por timeout al cargar la ficha | La página tarda más de lo normal, el runner está cargado o Akamai mantiene el desafío | El navegador usa un timeout propio (45 s); `request_timeout_seconds` solo afecta a `requests`. Revisa los logs con `--verbose` y vuelve a probar; la primera ejecución tras instalar Chromium es más lenta |
| El runner de GitHub es detectado o bloqueado aunque D esté activo | Akamai detecta IP de centro de datos, automatización o pide CAPTCHA real | Es el límite del proyecto: D es best-effort y no resuelve CAPTCHAs. No hay una configuración que lo garantice; valora ejecución local o un runner propio, sabiendo que tampoco es infalible |
| `libnss3`, `libatk` u otra librería ausente en Linux | Faltan dependencias del sistema para Chromium | Ejecuta `python -m playwright install --with-deps chromium` (en Actions ya se hace) |
| Error de parseo o “schema” | Zara, ASOS o Bershka cambiaron el HTML/JSON (en Bershka, el estado Nuxt/Pinia) | Revisa el log con `--verbose`, actualiza el parser; puede dejar de funcionar sin aviso |
| Avisos duplicados | Se perdió la caché/el estado | Es poco frecuente; revisa el estado y el cooldown |
| No avisa aunque hay stock | Faltan confirmaciones (hacen falta 2 ejecuciones), está en cooldown, el producto tiene `enabled: false`, la talla/color no coincide, o el producto ya estaba en stock al añadirlo y `notify_when_first_seen_in_stock` es `false` | Espera otra ejecución, revisa `config.json` y los logs; activa el flag si quieres que la primera observación también avise (tras las confirmaciones) |
| El workflow no se ejecuta a la hora exacta | Los crons de GitHub se retrasan | Es normal; espera o lanza **Run workflow** |
| No se ejecuta automáticamente, pero **Run workflow** funciona | El job de cron-job.org está deshabilitado, sin PAT o con error | Revisa el job 9057322 en cron-job.org y su historial; debe devolver `204` |
| El workflow está desactivado | 60 días sin actividad | Actions > Check Zara stock > **Enable workflow** |
| `401 Unauthorized` | Token inválido o revocado | Genera uno nuevo con BotFather y actualiza el secreto |
| `429 Too Many Requests` | Demasiadas peticiones o mensajes | Sube `min_interval_seconds`, reduce productos o espera |

---

## 13. Seguridad y privacidad

- El repositorio puede ser **público**: el código y las URLs de producto son públicos, pero los secretos no. Los IDs de chat viven en `TELEGRAM_CHAT_IDS`, no en `config.json`.
- El token vive solo en el secreto `TELEGRAM_BOT_TOKEN`. No lo escribas en `config.json`, README, issues ni logs.
- GitHub enmascara los secretos en los logs, pero no confíes solo en eso: no imprimas el token.
- Si el token se filtra, BotFather > `/revoke` > genera uno nuevo y actualiza el secreto.
- El proyecto no reutiliza cookies de tu navegador, no inicia sesión en Zara, ASOS ni Bershka, no accede a datos privados y no envía telemetría. La estrategia D usa un Chromium headless con un perfil efímero, separado de tu navegador personal.
- Solo se cargan páginas/endpoints públicos de producto de Zara, ASOS y Bershka y se llama a la API de Telegram con tu token. La primera instalación descarga el navegador Chromium desde el CDN de Playwright; no se ejecuta ningún binario que no venga de esas dependencias.
- Los logs de Actions de un repo público son visibles. El bot enmascara los chat IDs en los logs (`…6789`) y nunca imprime tokens.
- Respeta los términos de uso de Zara, ASOS y Bershka y no satures sus servidores. El intervalo por defecto es de 2 segundos; la estrategia D añade una carga de página completa, así que no reduzcas ese intervalo sin motivo.

---

## 14. Tests

Los tests usan fixtures y dobles: no deberían hacer red ni abrir un navegador real. Además de la suite de `requests`/parseo de Zara, hay tests para ASOS (URLs, parseo de la ficha, tallas/colores y errores del navegador), para Bershka (URLs `c<dígitos>p`/`l`, resolución del `301`, estado Nuxt/Pinia y tallas), para el bloqueo (`blocked`, `bm-verify`) y para la estrategia D/Playwright, incluido el diagnóstico de Telegram.

```bash
python -m unittest discover -s tests -t . -v
```

---

## 15. Estructura de archivos

```text
restock-telegram/
├── .github/
│   └── workflows/
│       └── check.yml          # workflow_dispatch (manual o cron externo)
├── tests/
│   ├── __init__.py
│   ├── fixtures/
│   └── test_*.py              # tests con fixtures/dobles, sin red
├── zara.py                    # cliente de Zara: A/B/C (requests) + D
├── asos.py                    # cliente de ASOS: Playwright/Chromium
├── bershka.py                 # cliente de Bershka: Playwright/Chromium + Nuxt/Pinia
├── playwright_browser.py      # estrategia D: Chromium headless + stealth
├── check_stock.py             # CLI principal y ciclo de vida del navegador
├── state.py                   # estado persistente
├── list_products.py           # inspección sin red
├── config.json                # configuración real (se commitea)
├── config.example.json        # plantilla comentada
├── requirements.txt           # requests + playwright + playwright-stealth
├── .gitignore
├── README.md
└── state.json                 # local; ignorado por git, en Actions va por caché
```

---

## 16. Capturas

Este README no incluye imágenes inventadas ni enlaces rotos. Los pasos usan las etiquetas exactas de la interfaz y bloques de transcripción.

Si más adelante añades capturas reales, guárdalas en `docs/images/` y enlázalas con rutas relativas, por ejemplo `docs/images/botfather.png`. No uses capturas de ejemplo que no hayas hecho tú.

---

## 17. De dónde viene este proyecto (hallazgos F1)

La implementación se apoya en lo aprendido en la investigación F1 sobre la web de Zara:

- La ficha incluye un payload JSON en `window.zara.viewPayload`; de ahí se extraen productos, colores y disponibilidad de tallas.
- Hay datos señuelo o inconsistentes (decoy detection): no basta con buscar la primera aparición de “in stock”; el cliente valida la estructura y el contexto.
- El manejo de Akamai es explícito: se detectan desafíos/bloqueos y se emite un diagnóstico en lugar de interpretar la página como “sin stock”.
- La estrategia D se añadió tras verificar que un navegador real (Playwright + stealth) podía cargar una ficha y leer `viewPayload` donde `requests` recibía `bm-verify`. Sigue siendo best-effort: no resuelve CAPTCHAs reales ni detección avanzada.
- **No existe un endpoint público de disponibilidad**: la disponibilidad se deduce de la ficha. Por eso el proyecto es frágil ante cambios de Zara, ASOS o Bershka y no puede prometer comprobaciones perfectas.
- El soporte de ASOS es posterior y reutiliza el mismo ciclo de confirmaciones, cooldown y estado. ASOS se lee con Playwright/Chromium porque las peticiones directas reciben `403` o timeout; la tienda de la URL (`es`, `us`, `uk`...) determina país, moneda y etiquetas de talla.
- El soporte de Bershka es posterior y reutiliza el mismo ciclo. También necesita Playwright/Chromium por el `403`/Akamai de las peticiones directas, pero no se parsea HTML plano: se lee el estado Nuxt/Pinia (`window.__NUXT__.pinia.productDetail.currentProduct`). Las URLs `l` se resuelven por el `301` a la URL moderna (`c<dígitos>p`) y `colorId` selecciona el color.

---

## Aviso final

Este software se ofrece tal cual, sin garantías. Zara, ASOS o Bershka pueden cambiar su web, Akamai puede bloquear las peticiones a Zara o Bershka (también en local y también con Playwright), ASOS y Bershka pueden fallar si el navegador no carga la ficha y Telegram puede limitar el envío de mensajes. La estrategia D mejora las probabilidades, pero no garantiza las comprobaciones ni resuelve un CAPTCHA real. **Bershka depende del navegador**: sin Playwright/Chromium (o con `playwright_enabled: false`) no se puede comprobar. Úsalo bajo tu responsabilidad y solo para fines personales.
