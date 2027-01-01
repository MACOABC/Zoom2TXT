"""Entrar a Blackboard: la página del campus en un navegador propio de la app.

La contraseña guardada se escribe solo en el formulario del campus, nunca en un proveedor de
acceso externo, y de ese navegador la app conserva únicamente las cookies del campus."""

from __future__ import annotations

from PySide6.QtCore import QDateTime, QTimer, QUrl
from PySide6.QtNetwork import QNetworkCookie
from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QLineEdit, QProgressBar, QVBoxLayout

from zoom2txt.auth import credentials
from zoom2txt.blackboard.browser_login import native_login_script
from zoom2txt.config import BB_COOKIES_FILE
from zoom2txt.gui import widgets
from zoom2txt.security import read_private_json

CHECK_MS, MAX_CHECKS = 750, 30  # cuánto esperar a que aparezca el formulario del campus
SETTLE_MS = 1200  # al entrar, margen para que lleguen las últimas cookies de la sesión
ASKS_PASSWORD = "!!document.querySelector('input[name=\"password\"]')"


class CampusBrowser(QWebEngineView):
    """Navegador que no deja nada en el disco y junta las cookies del campus."""

    def __init__(self, base_url: str, parent=None):
        super().__init__(parent)
        self.cookies: list[dict] = []
        self._base = QUrl(base_url)
        profile = QWebEngineProfile(self)
        store = profile.cookieStore()
        store.cookieAdded.connect(self._keep)
        for entry in self._saved(base_url):
            store.setCookie(_to_cookie(entry), self._base)
        page = QWebEnginePage(profile, self)
        page.newWindowRequested.connect(lambda request: request.openIn(page))
        self.setPage(page)

    def run(self, script: str, callback) -> None:
        self.page().runJavaScript(script, callback)

    def close_page(self) -> None:
        """La página se borra antes que su perfil: al revés, el navegador puede caerse."""
        self.stop()
        page = self.page()
        profile = page.profile()
        page.deleteLater()
        profile.deleteLater()

    def _from_campus(self, domain: str) -> bool:
        host, domain = self._base.host().lower(), domain.lstrip(".").lower()
        return bool(domain) and (host == domain or host.endswith("." + domain))

    def _saved(self, base_url: str) -> list[dict]:
        """La sesión anterior, si es de este campus: quizá todavía sirva."""
        try:
            saved = read_private_json(BB_COOKIES_FILE)
            if not isinstance(saved, dict) or saved.get("base") != base_url:
                return []
            return [
                entry for entry in saved.get("cookies", []) if self._from_campus(entry["domain"])
            ]
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            return []

    def _keep(self, cookie: QNetworkCookie) -> None:
        if not self._from_campus(cookie.domain()):
            return
        entry = {
            "name": bytes(cookie.name()).decode("utf-8", "replace"),
            "value": bytes(cookie.value()).decode("utf-8", "replace"),
            "domain": cookie.domain(),
            "path": cookie.path() or "/",
            "secure": cookie.isSecure(),
            "httponly": cookie.isHttpOnly(),
            "expires": None
            if cookie.isSessionCookie()
            else cookie.expirationDate().toSecsSinceEpoch(),
        }
        same = ("name", "domain", "path")
        self.cookies = [c for c in self.cookies if any(c[key] != entry[key] for key in same)]
        self.cookies.append(entry)


def _to_cookie(entry: dict) -> QNetworkCookie:
    cookie = QNetworkCookie(entry["name"].encode(), entry["value"].encode())
    cookie.setDomain(entry["domain"])
    cookie.setPath(entry.get("path", "/"))
    cookie.setSecure(entry.get("secure", True))
    cookie.setHttpOnly(entry.get("httponly", True))
    if entry.get("expires"):
        cookie.setExpirationDate(QDateTime.fromSecsSinceEpoch(entry["expires"]))
    return cookie


class BlackboardLoginDialog(QDialog):
    """``exec()`` devuelve Accepted si se entró; la sesión queda en ``cookies``."""

    def __init__(self, base_url: str, parent=None, user: str = "", browser=None):
        super().__init__(parent)
        self._base_url = base_url.rstrip("/")
        self._user = user
        self._password = credentials.get_blackboard_password(self._base_url, user) or ""
        self._checks = 0
        self._attempt = 1
        self._sent = self._entered = False
        self.setWindowTitle("Entrar a Blackboard")
        widgets.fit_screen(self, 980, 740)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 14)
        lay.setSpacing(10)
        self.banner = widgets.Banner()
        self.banner.action.clicked.connect(self._on_action)
        lay.addWidget(self.banner)
        lay.addWidget(self._build_password_card())
        self.progress = QProgressBar()
        self.progress.setProperty("thin", "true")
        self.progress.setTextVisible(False)
        policy = self.progress.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        self.progress.setSizePolicy(policy)
        lay.addWidget(self.progress)
        self.browser = browser or CampusBrowser(self._base_url, self)
        lay.addWidget(self.browser, 1)
        lay.addLayout(self._build_footer())

        self._timer = QTimer(self)
        self._timer.setInterval(CHECK_MS)
        self._timer.timeout.connect(self._fill)
        self.browser.loadStarted.connect(self._on_started)
        self.browser.loadProgress.connect(self.progress.setValue)
        self.browser.loadFinished.connect(self._on_finished)
        self.browser.urlChanged.connect(self._on_url)
        self._start()
        self.browser.load(QUrl(self._base_url))
        self.browser.setFocus()

    @property
    def cookies(self) -> list[dict]:
        return self.browser.cookies

    def _build_password_card(self) -> widgets.Card:
        self.card = widgets.Card(
            "Entrar sin escribirla cada vez",
            "Tu contraseña queda en el almacén seguro del sistema y la app solo la escribe en la "
            "página de tu campus.",
        )
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        self.password.setPlaceholderText("Tu contraseña de Blackboard")
        self.password.returnPressed.connect(lambda: self._save(self.password.text()))
        form = widgets.Form()
        form.add("Usuario", QLabel(self._user))
        form.add("Contraseña", self.password)
        self.card.body.addLayout(form)
        row = QHBoxLayout()
        row.addStretch()
        self.legacy_btn = widgets.button("Usar la de la versión anterior", None, "ghost")
        self.legacy_btn.clicked.connect(
            lambda: self._save(credentials.get_zoom_password(self._user) or "")
        )
        self.legacy_btn.setVisible(bool(credentials.get_zoom_password(self._user)))
        row.addWidget(self.legacy_btn)
        self.save_btn = widgets.button("Guardar y entrar", "log-in", "primary")
        self.save_btn.clicked.connect(lambda: self._save(self.password.text()))
        row.addWidget(self.save_btn)
        self.card.body.addLayout(row)
        self.card.hide()
        return self.card

    def _build_footer(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(widgets.icon_label("globe", "MUTED", 15))
        self.place = QLabel(QUrl(self._base_url).host())
        self.place.setObjectName("muted")
        self.place.setToolTip("La página que estás viendo")
        row.addWidget(self.place, 1)
        reload = widgets.button("Recargar", "refresh-cw", "ghost")
        reload.clicked.connect(self._reload)
        row.addWidget(reload)
        cancel = widgets.button("Cancelar", None, "secondary")
        cancel.clicked.connect(self.reject)
        row.addWidget(cancel)
        for button in (self.save_btn, self.legacy_btn, reload, cancel, self.banner.action):
            button.setAutoDefault(False)  # Enter es de la página y de la contraseña
        return row

    # ── Mensajes ──────────────────────────────────────────────────
    def _say(self, text: str, tone: str = "info", action: str = "") -> None:
        self.banner.show_message(text, tone)
        self.banner.action.setText(action)
        self.banner.action.setVisible(bool(action))

    def _offer(self) -> str:
        """El botón para guardar la contraseña, si tiene sentido."""
        return "Guardar mi contraseña" if self._user and self.card.isHidden() else ""

    def _start(self) -> None:
        if self._password:
            self._say("Entrando con tu contraseña guardada…")
            self._timer.start()
        else:
            self._ask_to_sign_in()

    def _ask_to_sign_in(self) -> None:
        self._say(
            "Inicia sesión en la página de tu campus. Al entrar, esta ventana se cierra sola.",
            action=self._offer(),
        )

    def _on_action(self) -> None:
        if self.banner.tone() == "error":
            self._reload()
        else:
            self.card.show()
            self.password.setFocus()
            self._ask_to_sign_in()

    # ── La página ─────────────────────────────────────────────────
    def _reload(self) -> None:
        self.browser.load(self.browser.url() if self.browser.url().isValid() else QUrl(self._base_url))

    def _on_started(self) -> None:
        self.progress.setValue(0)
        self.progress.show()
        if self.banner.tone() == "error":
            self._start()

    def _on_finished(self, loaded: bool) -> None:
        self.progress.hide()
        if self._entered:
            return
        if not loaded:
            self._say(
                "No se pudo abrir la página de tu campus. Revisa tu conexión a internet.",
                "error",
                "Reintentar",
            )
        elif self._sent:
            self.browser.run(ASKS_PASSWORD, self._on_checked)
        else:
            self._fill()

    def _is_campus(self, url: QUrl) -> bool:
        campus = QUrl(self._base_url)
        place = url.scheme(), url.host(), url.port(443)
        return place == ("https", campus.host(), campus.port(443))

    def _on_url(self, url: QUrl) -> None:
        self.place.setText(url.host())
        if self._entered or not self._is_campus(url) or not url.path().startswith("/ultra"):
            return
        self._entered = True  # Blackboard Ultra siempre abre ahí después de entrar
        self._say("Listo, ya entraste.", "success")
        QTimer.singleShot(SETTLE_MS, self, self.accept)

    # ── Contraseña guardada ───────────────────────────────────────
    def _fill(self) -> None:
        """Escribe la contraseña en el formulario del campus. Se envía una sola vez."""
        if self._entered or self._sent or not self._password or self._checks >= MAX_CHECKS:
            self._timer.stop()
            return
        self._checks += 1
        place = self.browser.url()
        if not self._is_campus(place):  # la contraseña ni siquiera llega a esa página
            self._on_filled("external" if place.scheme().startswith("http") else "missing")
            return
        script = native_login_script(self._base_url, self._user, self._password, self._attempt)
        self.browser.run(script, self._on_filled)

    def _on_filled(self, result: str) -> None:
        if result == "submitted":
            self._sent = True
            self._password = ""
            self._timer.stop()
            self._say("Contraseña enviada. Si tu campus pide otra verificación, complétala aquí.")
        elif result == "external":
            self._say(
                "Tu universidad usa otra página para entrar. Inicia sesión aquí: la app no envía "
                "tu contraseña a ese sitio."
            )
        elif self._checks >= MAX_CHECKS:
            self._ask_to_sign_in()

    def _on_checked(self, asks_again: bool) -> None:
        if asks_again and not self._entered:
            self._say(
                "Tu campus no aceptó la contraseña guardada. Escríbela en la página o guárdala de "
                "nuevo.",
                "warning",
                self._offer(),
            )

    def _save(self, password: str) -> None:
        if not password:
            self.password.setFocus()
            return
        try:
            credentials.set_blackboard_password(self._base_url, self._user, password)
        except Exception:  # noqa: BLE001 — cada llavero falla a su manera
            self._say(
                "El almacén seguro del sistema no está disponible y la app no guarda contraseñas en "
                "texto plano. Entra en la página de tu campus.",
                "warning",
            )
            return
        self.password.clear()
        self.card.hide()
        self._password = password
        self._checks = 0
        self._attempt += 1
        self._sent = False
        self._start()
        self._fill()

    def done(self, result: int) -> None:
        self._timer.stop()
        self._password = ""
        self.browser.close_page()
        super().done(result)
