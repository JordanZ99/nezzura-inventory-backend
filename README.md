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
FRONTEND_URL=https://<url del frontend>   # para CORS; por defecto https://nezzura-digital.vercel.app
LICENSE_SECRET=<secreto de 32+ caracteres>  # OBLIGATORIO en produccion; ver abajo
```

Nota: el backend tambien acepta `NEXT_PUBLIC_SUPABASE_URL` y `NEXT_PUBLIC_SUPABASE_ANON_KEY` como nombres alternativos de las claves de Supabase.

### Licencias del Modo Local

`LICENSE_SECRET` firma los JWT de licencia de dispositivo (HS256). En
produccion (`RENDER` o `ENV=production`) el arranque **falla** si falta o si
tiene menos de 32 caracteres: sin el secreto cada proceso firma con uno
aleatorio en memoria. En desarrollo se avisa por consola y se usa uno aleatorio.

```bash
python -c "import secrets;print(secrets.token_urlsafe(48))"
```

Rotacion sin re-activar dispositivos: el secreto nuevo en `LICENSE_SECRET` y el
viejo en `LICENSE_SECRET_ANTERIOR` (el anterior solo verifica, nunca firma).
Tras `LICENCIA_DIAS` (14 por defecto) los tokens viejos caducan y la variable
anterior se puede eliminar.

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
- Cambios incrementales del esquema se registran como archivos numerados en `migrations/` (por ejemplo `032_ordenes_de_venta.sql`). Se agrupan por dominio: inventario, ventas, mesas, clientes, puntos, catalogo, terminales/turnos, MCP. La ultima migracion es la `082`.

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
- Migraciones `080_promesas.sql`, `081_mcp_roles.sql` y `082_mcp_estilos_foto.sql`.

Principios: borrador -> confirmar, cuota de escrituras por sesion, HITL obligatorio y
permisos por rol. No se agregan tools ni permisos nuevos sin pedirlo.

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
migrations/        SQL numerado de cambios incrementales (hoy 082)
contracts/         Contratos de entidades (.contract.json) — fuente de verdad de campos
docs/historico/    Registros de fases ya cerradas (no son estado actual)
tests/e2e/         Suite end-to-end del conector MCP
scripts/           Utilidades operativas (auditoria de imagenes en Cloudinary)
```

## Seguridad

- Cada request autenticado valida el JWT contra Supabase y se resuelve el tenant a partir del token.
- Las credenciales viven exclusivamente en variables de entorno; no se commitean.
- El catalogo publico de un negocio se sirve por `business_name`/slug sin exponer credenciales de la sesion.
