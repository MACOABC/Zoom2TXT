"""Escribe usuario y contraseña solo en el formulario del propio campus, nunca en un proveedor de
acceso externo."""

import json
from urllib.parse import urlparse


def native_login_script(base_url, user, password, attempt=1):
    origin = urlparse(base_url)
    if origin.scheme != "https" or not origin.netloc or origin.username or origin.password:
        raise ValueError("Se requiere el origen HTTPS de Blackboard.")
    campus = f"{origin.scheme}://{origin.netloc}"
    values = json.dumps(
        {"origin": campus, "user": user, "password": password, "attempt": attempt}
    )
    return """(() => {
        const saved = VALUES;
        if (location.protocol === 'about:') return 'missing';  // todavía no carga
        if (location.origin !== saved.origin) return 'external';
        const user = document.querySelector('input#user_id, input[name="user_id"]');
        const pass = document.querySelector('input#password, input[name="password"]');
        if (!user || !pass || !user.form || user.form !== pass.form) return 'missing';
        const form = user.form;
        if (new URL(form.action || location.href, location.href).origin !== saved.origin)
            return 'external';
        if (form.method.toLowerCase() !== 'post') return 'external';
        if (window.__zoom2txtAttempt === saved.attempt) return 'submitted';
        window.__zoom2txtAttempt = saved.attempt;
        for (const [input, value] of [[user, saved.user], [pass, saved.password]]) {
            input.value = value;
            input.dispatchEvent(new Event('input', {bubbles:true}));
            input.dispatchEvent(new Event('change', {bubbles:true}));
        }
        // Pulsar su propio botón conserva lo que el campus haga con él.
        const submit = form.querySelector('input[type="submit"], button[type="submit"]');
        if (submit) submit.click();
        else form.requestSubmit();
        return 'submitted';
    })()""".replace("VALUES", values)
