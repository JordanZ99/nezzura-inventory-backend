# Nezzura Backend

Backend del sistema de gestion de inventarios y punto de venta Nezzura. Es una API FastAPI sobre PostgreSQL (Supabase) que expone los recursos de inventario, ventas, mesas, gastos, clientes, terminales/turnos, estadisticas y catalogo publico. Cada negocio (tenant) opera sobre su propia base de datos.

## Stack

- FastAPI + Uvicorn
- PostgreSQL via psycopg2 (consultas SQL directas, sin ORM)
- Autenticacion con JWT de Supabase (verificacion via PyJWKClient)
- Cloudinary para el manejo de imagenes de productos
- Openpyxl para exportaciones a Excel
- SDK `mcp` para el conector de agentes de IA (`muse/`)

## Requisitos

- Python 3.11 o superior
- Una base de datos PostgreSQL (Supabase u otro proveedor)
- Credenciales de Supabase para la validacion de tokens

## Configuracion

Crea un archivo `.env` en la raiz con estas variables:

```env
DATABASE_URL=postgresql://usuario:password@host:puerto/base_de_datos
SUPABASE_URL=https://<tu-proyecto>.supabase.co
SUPABASE_ANON_KEY=<clave anon de supabase>
FRONTEND_URL=https://productos.nezzura.digital
BACKEND_PUBLIC_URL=https://<url-publica-del-backend>
CORS_EXTRA_ORIGINS=
# Opcionales de passkeys/sesión de empleados (ver .env.example)
# WEBAUTHN_RP_ID=productos.nezzura.digital
# EMPLEADO_SESION_DIAS=30
```

Acceso de empleados (migración 107): cada empleado tiene su propia identidad (no usa la cuenta Supabase del dueño). Vincula su teléfono con un QR de un solo uso generado por el dueño/gerente y registra una passkey WebAuthn; el login diario verifica la passkey en el backend (`py-webauthn`) y emite una cookie `HttpOnly; Secure; SameSite=Lax` de 30 días deslizantes (`EMPLEADO_SESION_DIAS`) llamada `nezzura_empleado_sesion`. La sesión se guarda hasheada en `sesiones_empleado`; revocar el dispositivo o desactivar al empleado la invalida al instante. El RP ID de WebAuthn se deriva de `FRONTEND_URL` (`productos.nezzura.digital`) salvo que definas `WEBAUTHN_RP_ID=nezzura.digital` (dominio padre).

La migración 108 agrega `auth_rate_minuto`: los endpoints públicos `/auth/empleado/*` se limitan por IP (hash SHA-256, ventana de minuto UTC, `AUTH_PUBLICO_POR_MINUTO=60` por defecto) para evitar que bots llenen retos WebAuthn. Al exceder responden 429 `LIMITE_TRAFICO` con `Retry-After`; si el contador falla, es fail-open. Las peticiones autenticadas con cookie de empleado también consumen el bucket `api` del tenant (migración 093), igual que el JWT del dueño.

- `FRONTEND_URL`: origen público del gestor. En producción debe ser `https://productos.nezzura.digital`; en desarrollo puede ser `http://localhost:3000`. Se normaliza sin barra final y se valida como origen exacto (sin ruta, query, fragmento, credenciales ni comodines).
- `BACKEND_PUBLIC_URL`: URL pública https del backend para metadata OAuth y `WWW-Authenticate` del MCP. En producción es obligatoria (o `PUBLIC_BACKEND_URL` / `RENDER_EXTERNAL_URL`); en desarrollo, si no existe, se deriva del request.
- `CORS_EXTRA_ORIGINS`: orígenes exactos adicionales separados por coma, por ejemplo un preview concreto de Vercel. No se aceptan `*`, comodines ni rutas; no hay regex abierto para `*.vercel.app`.

CORS permite `FRONTEND_URL`, `https://localhost` (Capacitor Android) y, solo fuera de producción, los orígenes locales de desarrollo (`http://localhost:3000`, `http://127.0.0.1:3000`, etc.). Las credenciales nunca se combinan con `*`.

Nota: el backend tambien acepta `NEXT_PUBLIC_SUPABASE_URL` y `NEXT_PUBLIC_SUPABASE_ANON_KEY` como nombres alternativos de las claves de Supabase. Consulta `.env.example` para una plantilla sin secretos.

El Modo Local legado (licencias de dispositivo / `LICENSE_SECRET`) fue retirado:
la publicacion del catalogo y la sincronizacion offline usan el JWT de Supabase.

`MAX_CUERPO_BYTES` (24 MB por defecto) es el tope de cuerpo por request: corta
un JSON gigante antes de cargarlo en memoria. Los topes finos (fotos de 1 MB,
delta de catalogo de 16 MB) los aplica cada endpoint.

## Ejecucion

```bash
python -m venv .venv
.venv\Scripts\activate        # Windows (Linux/Mac: source .venv/bin/activate)
pip install -r requirements.txt
uvicorn main:app --reload
```

La API queda disponible en `http://127.0.0.1:8000` con la documentacion de endpoints en `/docs`.

## Base de datos y migraciones

- El esquema inicial lo crea `inicializar_db` (database/conexion.py) al arrancar la aplicacion.
- Cambios incrementales del esquema se registran como archivos numerados en `migrations/` (por ejemplo `032_ordenes_de_venta.sql`). Se agrupan por dominio: inventario, ventas, mesas, clientes, puntos, catalogo, terminales/turnos, MCP. La ultima es la de mayor numero en `migrations/`.

## Contratos de entidades

`contracts/` es la fuente de verdad de campos, tipos y obligatoriedad por entidad
(productos, ventas, gastos, cobros, catalogo, ordenes, planes, etc.). Antes de inferir
la estructura de una tabla leyendo SQL, consulta `contracts/README.md` y el
`.contract.json` del dominio. Si cambias un modelo Pydantic, actualiza el contrato.

## Conector MCP (agentes de IA)

`muse/` expone el negocio a un agente por chat con tools acotadas por rol:

- `muse/server.py` — definicion de las tools y sus docstrings.
- `muse/roles.py` — roles funcionales y briefs de comportamiento.
- `muse/auth.py` — autenticacion por API key.
- `database/mcp_*.py` — logica de las tools.
- Migraciones del conector: `080_promesas.sql` en adelante.

Principios: borrador -> confirmar, cuota de escrituras por sesion, HITL obligatorio y
permisos por rol. No se agregan tools ni permisos fuera del plan acordado con el dueño.

OAuth 2.1 (migracion 090): ademas de `X-API-Key`, el MCP acepta
`Authorization: Bearer <access_token>` para clientes como ChatGPT/Claude
(`/.well-known/oauth-authorization-server`, `/oauth/authorize`, `/oauth/token`,
`/oauth/register`, `/oauth/revoke`). El consentimiento vive en el frontend
(`/oauth/consent`). En produccion hay que definir `BACKEND_PUBLIC_URL` (URL
publica https del backend) y `FRONTEND_URL` (`https://productos.nezzura.digital`).
En produccion `BACKEND_PUBLIC_URL` (o `RENDER_EXTERNAL_URL`) es obligatoria: la
metadata no se deriva del `Host` del request. `redirect_uri` se compara
exactamente contra las URIs registradas y solo se admiten HTTPS validas o HTTP
sobre loopback real (`localhost`, `127.0.0.1`, `::1`).

## Pruebas

`tests/e2e/test_mcp_end_to_end.py` prueba el conector de punta a punta contra un
Postgres de Docker (`127.0.0.1:54399`), uvicorn en el puerto `8001` y el harness
`tests/e2e/mcp_harness.sql`. En Windows requiere `PYTHONIOENCODING=utf-8`.

## Estructura

```
main.py            App FastAPI: CORS, middlewares, registro de routers
dependencies.py    Autenticacion: validacion de JWT de Supabase por tenant
database/          Acceso a datos por dominio (productos, lotes, ventas, mesas, gastos, clientes, puntos, stats, MCP, etc.)
routers/           Endpoints por modulo (inventario, ventas, turnos, stats, mesas, clientes, catalogo_gestion, publico, mcp_conexion, etc.)
schemas/           Modelos Pydantic de entrada/salida
muse/              Conector MCP: server.py (tools), roles.py (roles y briefs), auth.py
migrations/        SQL numerado de cambios incrementales (siguiente numero libre)
contracts/         Contratos de entidades (.contract.json) — fuente de verdad de campos
docs/historico/    Registros de fases ya cerradas (no son estado actual)
tests/e2e/         Suite end-to-end del conector MCP
scripts/           Utilidades operativas (auditoria de imagenes en Cloudinary)
```

## Seguridad

- Cada request autenticado valida el JWT contra Supabase y se resuelve el tenant a partir del token.
- Las credenciales viven exclusivamente en variables de entorno; no se commitean.
- El catalogo publico de un negocio se sirve por `business_name`/slug sin exponer credenciales de la sesion.
