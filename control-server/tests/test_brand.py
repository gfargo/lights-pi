"""Per-install branding: the pure _brand_config helper, the swatch icon,
and the routes that expose them."""
import app as app_module
from app import DEFAULT_BRAND_ACCENT, DEFAULT_BRAND_NAME, _brand_config, _brand_with_accent, _swatch_icon_svg


class TestBrandConfig:
    def test_defaults_when_unset(self):
        b = _brand_config({})
        assert b == {"name": DEFAULT_BRAND_NAME, "short_name": DEFAULT_BRAND_NAME,
                     "accent": DEFAULT_BRAND_ACCENT, "on_accent": "#0a0a0a"}

    def test_name_is_trimmed_and_collapsed(self):
        assert _brand_config({"BRAND_NAME": "  North   Studio "})["name"] == "North Studio"

    def test_name_is_capped(self):
        assert len(_brand_config({"BRAND_NAME": "x" * 100})["name"]) == 40

    def test_blank_name_falls_back(self):
        assert _brand_config({"BRAND_NAME": "   "})["name"] == DEFAULT_BRAND_NAME

    def test_short_name_defaults_to_name_when_it_fits(self):
        assert _brand_config({"BRAND_NAME": "Studio B"})["short_name"] == "Studio B"

    def test_short_name_defaults_to_first_word_when_long(self):
        assert _brand_config({"BRAND_NAME": "Harbourside Rehearsal Rooms"})["short_name"] == "Harbourside"

    def test_explicit_short_name(self):
        b = _brand_config({"BRAND_NAME": "Harbourside Rehearsal Rooms", "BRAND_SHORT_NAME": "Harbour"})
        assert b["short_name"] == "Harbour"

    def test_accent_six_digit_lowercased(self):
        assert _brand_config({"BRAND_ACCENT": "#1E50FF"})["accent"] == "#1e50ff"

    def test_accent_three_digit_expanded(self):
        assert _brand_config({"BRAND_ACCENT": "#0af"})["accent"] == "#00aaff"

    def test_bad_accent_falls_back(self):
        for bad in ("orange", "#12345", "ff6a1f", "#ggg", "red;}body{display:none"):
            assert _brand_config({"BRAND_ACCENT": bad})["accent"] == DEFAULT_BRAND_ACCENT


class TestTextOnAccent:
    def test_ink_on_light_accents(self):
        for accent in ("#ff6a1f", "#ffff57", "#00c8b4", "#ffffff"):
            assert _brand_config({"BRAND_ACCENT": accent})["on_accent"] == "#0a0a0a"

    def test_paper_on_dark_accents(self):
        for accent in ("#1e50ff", "#dc1e50", "#000000", "#5a1818"):
            assert _brand_config({"BRAND_ACCENT": accent})["on_accent"] == "#f1f1ee"


class TestSwatchIcon:
    def test_eight_cells_on_ink(self):
        svg = _swatch_icon_svg(192)
        assert svg.count("<rect") == 9
        assert 'viewBox="0 0 192 192"' in svg


class TestRoutes:
    def setup_method(self):
        self.client = app_module.app.test_client()

    def test_manifest_uses_brand(self, monkeypatch):
        monkeypatch.setattr(app_module, "BRAND", _brand_config({"BRAND_NAME": "Studio B"}))
        data = self.client.get("/manifest.json").get_json()
        assert data["name"] == "Studio B"
        assert data["short_name"] == "Studio B"

    def test_icon_is_swatch(self):
        r = self.client.get("/icon.svg")
        assert r.status_code == 200
        assert r.mimetype == "image/svg+xml"
        assert r.get_data(as_text=True).count("<rect") == 9

    def test_png_icons_for_installers(self):
        # Android's installer wants raster icons; iOS only reads apple-touch-icon.
        data = self.client.get("/manifest.json").get_json()
        pngs = {i["sizes"]: i["src"] for i in data["icons"] if i["type"] == "image/png"}
        assert set(pngs) == {"192x192", "512x512"}
        for src in [*pngs.values(), "/static/icons/apple-touch-icon.png"]:
            r = self.client.get(src)
            assert r.status_code == 200, src
            assert r.get_data()[:8] == b"\x89PNG\r\n\x1a\n", src

    def test_index_links_apple_touch_icon(self):
        html = self.client.get("/").get_data(as_text=True)
        assert 'rel="apple-touch-icon" href="/static/icons/apple-touch-icon.png"' in html

    def test_theme_css_absent_is_404(self, monkeypatch, tmp_path):
        monkeypatch.setattr(app_module, "_THEME_CSS", tmp_path / "theme.css")
        assert self.client.get("/theme.css").status_code == 404

    def test_theme_css_served_when_present(self, monkeypatch, tmp_path):
        css = tmp_path / "theme.css"
        css.write_text(":root { --amber-tungsten: #00c8b4; }")
        monkeypatch.setattr(app_module, "_THEME_CSS", css)
        r = self.client.get("/theme.css")
        assert r.status_code == 200
        assert r.mimetype == "text/css"
        assert "#00c8b4" in r.get_data(as_text=True)


class TestBrandWithAccent:
    BASE = _brand_config({"BRAND_ACCENT": "#ff6a1f"})

    def test_no_accent_keeps_the_base(self):
        assert _brand_with_accent(self.BASE, None) is self.BASE

    def test_bad_accent_keeps_the_base(self):
        for bad in ("violet", "#12345", 7, "#abc;}", ""):
            assert _brand_with_accent(self.BASE, bad) is self.BASE

    def test_accent_replaces_and_recomputes_text(self):
        b = _brand_with_accent(self.BASE, "#1E50FF")
        assert b["accent"] == "#1e50ff" and b["on_accent"] == "#f1f1ee"
        assert b["name"] == self.BASE["name"]
        assert self.BASE["accent"] == "#ff6a1f"          # base untouched

    def test_short_form_is_expanded(self):
        assert _brand_with_accent(self.BASE, "#0af")["accent"] == "#00aaff"


class TestExtensionAccent:
    """An extension's accent (ctx.add_accent) wins over BRAND_ACCENT."""

    def setup_method(self):
        self.client = app_module.app.test_client()

    def _registry(self, colour):
        class Registry:
            def accent(self, normalise):
                return normalise(colour)
        return Registry()

    def test_api_brand_reports_env_accent(self, monkeypatch):
        monkeypatch.setattr(app_module, "EXTENSIONS", self._registry(None))
        data = self.client.get("/api/brand").get_json()
        assert data["accent"] == app_module.BRAND["accent"]
        assert data["accent_source"] == "env"

    def test_api_brand_reports_extension_accent(self, monkeypatch):
        monkeypatch.setattr(app_module, "BRAND", _brand_config({}))
        monkeypatch.setattr(app_module, "EXTENSIONS", self._registry("#2881FB"))
        data = self.client.get("/api/brand").get_json()
        assert data["accent"] == "#2881fb"
        assert data["default_accent"] == DEFAULT_BRAND_ACCENT
        assert data["accent_source"] == "extension"

    def test_pages_render_the_extension_accent(self, monkeypatch):
        monkeypatch.setattr(app_module, "EXTENSIONS", self._registry("#a862ea"))
        for path in ("/", "/show"):
            html = self.client.get(path).get_data(as_text=True)
            assert "--amber-tungsten: #a862ea" in html, path

    def test_login_page_renders_the_extension_accent(self, monkeypatch):
        monkeypatch.setattr(app_module, "EXTENSIONS", self._registry("#a862ea"))
        monkeypatch.setattr(app_module, "LIGHTS_PASSWORD", "secret")
        html = self.client.get("/login").get_data(as_text=True)
        assert "--amber-tungsten: #a862ea" in html


class TestShowIcon:
    def test_it_is_the_accent_block_with_a_triangle(self):
        from app import _show_icon_svg
        svg = _show_icon_svg(64, "#ff6a1f")
        assert svg.count("<rect") == 1 and svg.count("<path") == 1 and 'fill="#ff6a1f"' in svg

    def test_an_odd_accent_cannot_break_out_of_the_attribute(self):
        from app import _show_icon_svg
        assert '"><script' not in _show_icon_svg(64, '"><script>')

    def test_route_uses_the_brand_accent_and_needs_no_login(self, monkeypatch):
        monkeypatch.setattr(app_module, "BRAND", {**app_module.BRAND, "accent": "#123456"})
        r = app_module.app.test_client().get("/show-icon.svg")
        assert r.status_code == 200 and r.mimetype == "image/svg+xml" and "#123456" in r.get_data(as_text=True)
        assert app_module._is_auth_exempt("/show-icon.svg")

    def test_show_mode_links_it_and_the_main_page_does_not(self):
        client = app_module.app.test_client()
        assert 'href="/show-icon.svg"' in client.get("/show").get_data(as_text=True)
        assert 'href="/show-icon.svg"' not in client.get("/").get_data(as_text=True)
