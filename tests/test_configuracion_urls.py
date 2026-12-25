# ==============================================================================
# backend/tests/test_configuracion_urls.py
# Pruebas unitarias de URLs/orígenes y redirect_uri OAuth, sin BD ni red real.
# Uso: python tests/test_configuracion_urls.py
# ==============================================================================

from __future__ import annotations

import os
import sys
import unittest

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if RAIZ not in sys.path:
    sys.path.insert(0, RAIZ)

from configuracion import (  # noqa: E402
    DIAS_SESION_EMPLEADO_DEFECTO,
    FRONTEND_URL_DEFECTO,
    backend_public_url,
    cookie_secure,
    empleado_sesion_dias,
    frontend_url,
    origenes_cors,
    redirect_uri_registrada_permitida,
    redirect_uri_valida,
    validar_configuracion_inicial,
    webauthn_origin,
    webauthn_rp_id,
)


class TestFrontendUrl(unittest.TestCase):
    def test_default_produccion_sin_env(self):
        self.assertEqual(frontend_url({}), FRONTEND_URL_DEFECTO)

    def test_normaliza_barra_final_y_puerto_por_defecto(self):
        self.assertEqual(
            frontend_url({"FRONTEND_URL": "https://productos.nezzura.digital/"}),
            "https://productos.nezzura.digital",
        )
        self.assertEqual(
            frontend_url({"FRONTEND_URL": "https://productos.nezzura.digital:443/"}),
            "https://productos.nezzura.digital",
        )

    def test_produccion_exige_https(self):
        with self.assertRaises(RuntimeError):
            frontend_url({"RENDER": "1", "FRONTEND_URL": "http://productos.nezzura.digital"})

    def test_rechaza_origenes_invalidos(self):
        invalidos = [
            "https://productos.nezzura.digital/ruta",
            "https://productos.nezzura.digital/?x=1",
            "https://productos.nezzura.digital/#frag",
            "https://user:pass@productos.nezzura.digital",
            "https://*.nezzura.digital",
            "ftp://productos.nezzura.digital",
            "https://productos.nezzura.digital:abc",
            "https://",
        ]
        for valor in invalidos:
            with self.subTest(valor=valor):
                with self.assertRaises(RuntimeError):
                    frontend_url({"FRONTEND_URL": valor})


class TestCors(unittest.TestCase):
    def test_produccion_solo_explicitos(self):
        origenes = origenes_cors({
            "RENDER": "1",
            "FRONTEND_URL": "https://productos.nezzura.digital",
        })
        self.assertEqual(origenes, ["https://productos.nezzura.digital", "https://localhost"])
        self.assertNotIn("http://localhost:3000", origenes)
        self.assertNotIn("https://cualquier.vercel.app", origenes)

    def test_desarrollo_incluye_localhost_y_deduplica(self):
        origenes = origenes_cors({
            "FRONTEND_URL": "http://localhost:3000/",
            "CORS_EXTRA_ORIGINS": "https://preview-1.vercel.app, https://preview-1.vercel.app/",
        })
        self.assertIn("http://localhost:3000", origenes)
        self.assertIn("http://localhost:3001", origenes)
        self.assertIn("http://127.0.0.1:3000", origenes)
        self.assertIn("https://localhost", origenes)
        self.assertEqual(origenes.count("https://preview-1.vercel.app"), 1)

    def test_extras_exactos_en_produccion(self):
        origenes = origenes_cors({
            "ENV": "production",
            "FRONTEND_URL": "https://productos.nezzura.digital",
            "CORS_EXTRA_ORIGINS": "https://preview-1.vercel.app",
        })
        self.assertIn("https://preview-1.vercel.app", origenes)
        self.assertNotIn("https://preview-2.vercel.app", origenes)

    def test_rechaza_extras_invalidos(self):
        invalidos = [
            "https://*.vercel.app",
            "https://preview.vercel.app/ruta",
            "https://user@preview.vercel.app",
            "http://preview.vercel.app",
            "preview.vercel.app",
        ]
        for valor in invalidos:
            with self.subTest(valor=valor):
                with self.assertRaises(RuntimeError):
                    origenes_cors({"RENDER": "1", "CORS_EXTRA_ORIGINS": valor})


class TestBackendPublicUrl(unittest.TestCase):
    def test_orden_de_variables(self):
        env = {
            "BACKEND_PUBLIC_URL": "https://api.nezzura.digital/",
            "PUBLIC_BACKEND_URL": "https://otro.nezzura.digital",
            "RENDER_EXTERNAL_URL": "https://render.nezzura.digital",
        }
        self.assertEqual(backend_public_url("http", "ignorado", env), "https://api.nezzura.digital")
        env.pop("BACKEND_PUBLIC_URL")
        self.assertEqual(backend_public_url("http", "ignorado", env), "https://otro.nezzura.digital")
        env.pop("PUBLIC_BACKEND_URL")
        self.assertEqual(backend_public_url("http", "ignorado", env), "https://render.nezzura.digital")

    def test_produccion_sin_url_falla(self):
        with self.assertRaises(RuntimeError):
            backend_public_url("https", "api.nezzura.digital", {"RENDER": "1"})

    def test_desarrollo_deriva_del_request(self):
        self.assertEqual(
            backend_public_url("http", "127.0.0.1:8000", {}),
            "http://127.0.0.1:8000",
        )

    def test_variable_configurada_invalida_falla(self):
        with self.assertRaises(RuntimeError):
            validar_configuracion_inicial({
                "RENDER": "1",
                "BACKEND_PUBLIC_URL": "https://api.nezzura.digital/ruta",
            })


class TestPreflightCors(unittest.TestCase):
    def test_origenes_permitidos_y_vercel_rechazado(self):
        from fastapi import FastAPI
        from fastapi.middleware.cors import CORSMiddleware
        from fastapi.testclient import TestClient

        app = FastAPI()
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origenes_cors({"RENDER": "1"}),
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

        @app.get("/ping")
        def ping():
            return {"ok": True}

        cliente = TestClient(app)
        for origen in ("https://productos.nezzura.digital", "https://localhost"):
            with self.subTest(origen=origen):
                r = cliente.options(
                    "/ping",
                    headers={
                        "Origin": origen,
                        "Access-Control-Request-Method": "GET",
                    },
                )
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.headers.get("access-control-allow-origin"), origen)
                self.assertEqual(r.headers.get("access-control-allow-credentials"), "true")

        r = cliente.options(
            "/ping",
            headers={
                "Origin": "https://cualquier.vercel.app",
                "Access-Control-Request-Method": "GET",
            },
        )
        self.assertNotIn("access-control-allow-origin", r.headers)


class TestRedirectUri(unittest.TestCase):
    def test_validas(self):
        validas = [
            "https://chatgpt.com/connector_platform_oauth_redirect",
            "https://claude.ai/api/mcp/auth_callback",
            "https://ejemplo.com/callback?x=1",
            "http://localhost/cb",
            "http://localhost:8080/cb",
            "http://127.0.0.1:5173/cb",
            "http://[::1]:5173/cb",
        ]
        for uri in validas:
            with self.subTest(uri=uri):
                self.assertTrue(redirect_uri_valida(uri))

    def test_invalidas(self):
        invalidas = [
            "",
            "http://localhost.evil.com/cb",
            "http://localhost@evil.com/cb",
            "http://127.0.0.1.evil.com/cb",
            "http://127.0.0.1@evil.com/cb",
            "http://evil.com/cb",
            "https://",
            "https://ejemplo.com:abc/cb",
            "https://ejemplo.com:99999/cb",
            "javascript:alert(1)",
            "data:text/html,hola",
            "https://ejemplo.com/cb#frag",
            "https://ejemplo.com/cb\x00",
            "https://ejemplo.com/cb\n",
            "https://*.ejemplo.com/cb",
            "https://user:pass@ejemplo.com/cb",
            " https://ejemplo.com/cb",
            "https://ejemplo.com/cb ",
            "https://[::1/cb",
        ]
        for uri in invalidas:
            with self.subTest(uri=uri):
                self.assertFalse(redirect_uri_valida(uri))

    def test_coincidencia_exacta_sin_normalizar(self):
        registradas = ["https://ejemplo.com/cb", "http://localhost:8080/cb"]
        self.assertTrue(redirect_uri_registrada_permitida(registradas, "https://ejemplo.com/cb"))
        self.assertTrue(redirect_uri_registrada_permitida(registradas, "http://localhost:8080/cb"))
        self.assertFalse(redirect_uri_registrada_permitida(registradas, "https://ejemplo.com/cb/"))
        self.assertFalse(redirect_uri_registrada_permitida(registradas, "https://ejemplo.com/cb?x=1"))
        self.assertFalse(redirect_uri_registrada_permitida(registradas, " https://ejemplo.com/cb"))

    def test_revalida_registros_viejos_mal_formados(self):
        viejas = ["http://localhost.evil.com/cb", "http://localhost@evil.com/cb"]
        for uri in viejas:
            with self.subTest(uri=uri):
                self.assertFalse(redirect_uri_registrada_permitida(viejas, uri))
                self.assertFalse(redirect_uri_valida(uri))


class TestWebAuthnYEmpleados(unittest.TestCase):
    def test_defaults_produccion(self):
        env = {"ENV": "production"}
        self.assertEqual(webauthn_origin(env), "https://productos.nezzura.digital")
        self.assertEqual(webauthn_rp_id(env), "productos.nezzura.digital")
        self.assertEqual(empleado_sesion_dias(env), DIAS_SESION_EMPLEADO_DEFECTO)
        self.assertTrue(cookie_secure(env))

    def test_permite_dominio_padre_como_rp_id(self):
        env = {
            "FRONTEND_URL": "https://productos.nezzura.digital",
            "WEBAUTHN_RP_ID": "nezzura.digital",
        }
        self.assertEqual(webauthn_rp_id(env), "nezzura.digital")

    def test_rechaza_rp_id_ajeno_o_invalido(self):
        for rp in ("evil.com", "productos.nezzura.digital.evil.com", "*.nezzura.digital", "https://productos.nezzura.digital"):
            with self.subTest(rp=rp):
                with self.assertRaises(RuntimeError):
                    webauthn_rp_id({
                        "FRONTEND_URL": "https://productos.nezzura.digital",
                        "WEBAUTHN_RP_ID": rp,
                    })

    def test_rp_id_vacio_usa_default(self):
        self.assertEqual(
            webauthn_rp_id({"FRONTEND_URL": "https://productos.nezzura.digital", "WEBAUTHN_RP_ID": ""}),
            "productos.nezzura.digital",
        )

    def test_sesion_dias_validada(self):
        self.assertEqual(empleado_sesion_dias({"EMPLEADO_SESION_DIAS": "15"}), 15)
        for valor in ("0", "91", "abc", "-1"):
            with self.subTest(valor=valor):
                with self.assertRaises(RuntimeError):
                    empleado_sesion_dias({"EMPLEADO_SESION_DIAS": valor})

    def test_cookie_secure_false_en_desarrollo_salvo_override(self):
        self.assertFalse(cookie_secure({}))
        self.assertTrue(cookie_secure({"COOKIE_SECURE": "1"}))


if __name__ == "__main__":
    unittest.main()
