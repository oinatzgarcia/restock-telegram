# Telegram worker

Cloudflare Worker que recibe mensajes de Telegram y añade, lista y borra
productos de Zara, ASOS y Bershka en `config.json` del repo
`oinatzgarcia/restock-telegram`.

## Flujo

```text
Telegram -> Worker -> GitHub Contents API (config.json)
                  -> workflow_dispatch (check.yml)
```

El usuario envía `/add` o un link de la ficha de Zara, ASOS o Bershka, el Worker
pregunta la talla y guarda el producto. También puede usar `/list` para ver los
productos configurados y `/delete <número>` para borrar uno. Después de cada
cambio intenta lanzar el workflow del checker.

El Worker solo valida y añade la URL a `config.json`; no comprueba el stock. La
comprobación la hace el checker, que renderiza las fichas (ASOS con Playwright).

## URLs admitidas

- Zara: `https://www.zara.com/es/es/vestido-plisado-p01234567.html?v1=123456`
- ASOS: `https://www.asos.com/es/asos-design/vestido-corto-naranja-escotado-y-estructurado-con-estampado-abstracto-de-asos-design/prd/208158185`
- Bershka: `https://www.bershka.com/es/sudadera-capucha-doble-manga-efecto-lavado-c0p233392780.html?colorId=810`
- Bershka: `https://www.bershka.com/es/double-layered-sleeve-washed-effect-hoodie-l03111260810`

En ASOS, la tienda de la URL (`es`, `us`, `uk`...) determina el país, la moneda
y las etiquetas de talla. Usa la talla exacta que muestra ASOS (por ejemplo
`EU 38`, `UK 8`, `US 4`, `M`, `One Size`).

En Bershka, el código moderno de producto tiene la forma
`-c<dígitos>p<id>.html` (por ejemplo `c0p...`, `c1p...` o
`c1010553064p...`), no solo `c0p`; también se aceptan las URLs con código
`-l<id>`. Conserva `colorId` en la URL si quieres vigilar ese color: el Worker
mantiene solo ese parámetro y elimina el resto de tracking. Usa la talla exacta
que muestra Bershka (`XS`, `S`, `M`, `L`, `XL`...).

Solo se aceptan fichas de producto. Las URLs de categorías o búsquedas se
rechazan.

## Comandos

- `/start` o `/help`: ayuda y estado inicial.
- `/add` o envía un link de Zara, ASOS o Bershka: añade un producto; después
  pregunta la talla.
- `/list` o `/products`: lista numerada con nombre, talla, color y código.
- `/delete <número>` o `/remove <número>`: borra el producto indicado.
- `/cancel`: cancela la conversación en curso.

`/delete` borra la entrada completa del producto (todas sus tallas) y hace un
commit en `config.json`.

## Secretos del Worker

Se configuran en Cloudflare, nunca en este repo:

- `TELEGRAM_BOT_TOKEN`: token de BotFather.
- `GITHUB_TOKEN`: fine-grained PAT con `Contents: Read and write` y
  `Actions: Read and write` sobre `restock-telegram`.
- `TELEGRAM_WEBHOOK_SECRET`: cadena aleatoria que también se pasa a
  `setWebhook`.

Variables (en `wrangler.toml`):

- `GITHUB_REPO=oinatzgarcia/restock-telegram`
- `GITHUB_BRANCH=main`
- `GITHUB_WORKFLOW_FILE=check.yml`
- `ALLOWED_CHAT_IDS=123456789,987654321` (tus IDs reales)

## Despliegue con Wrangler

```bash
cd telegram-worker
npm install -g wrangler
wrangler login
wrangler secret put TELEGRAM_BOT_TOKEN
wrangler secret put GITHUB_TOKEN
wrangler secret put TELEGRAM_WEBHOOK_SECRET
wrangler deploy
```

## Configurar el webhook

Con el token del bot:

```bash
curl -X POST "https://api.telegram.org/bot$TELEGRAM_BOT_TOKEN/setWebhook" \
  -H "Content-Type: application/json" \
  -d '{
    "url": "https://zara-restock-bot.oinatz-restock.workers.dev/telegram",
    "secret_token": "EL_MISMO_TELEGRAM_WEBHOOK_SECRET",
    "allowed_updates": ["message"]
  }'
```

## Seguridad

- Solo atiende a los IDs de `ALLOWED_CHAT_IDS`.
- Verifica la cabecera `X-Telegram-Bot-Api-Secret-Token`.
- Valida que la URL sea de `zara.com`, `asos.com` o `bershka.com` y de una ficha
  de producto.
- El token de GitHub solo necesita Contents y Actions sobre este repo.
- El estado temporal de la conversación se guarda en KV con TTL de 10 minutos.
