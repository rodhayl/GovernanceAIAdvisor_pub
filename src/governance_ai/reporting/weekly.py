#!/usr/bin/env python3
"""Informe semanal HTML autocontenido, renderizado desde snapshots.

Escribe `reports/informe-AAAA-Wss.html` con coste por ticket, por usuario y por
modelo (7 días), la serie diaria del piloto y la proyección. Sin CSS ni JS
externos: un fichero que se puede adjuntar o archivar.

Dos cosas que antes hacía y ya no:

* **No escribe ficheros temporales ni toca `os.environ`.** La configuración del
  Server llega como valor y se compone una sola vez; exponer `GOVAI_BUDGETS`
  durante la llamada cambiaba, por un instante, lo que veía cualquier otro hilo.
* **No lee su propia prosa.** La serie diaria salía de aplicar una expresión
  regular a `Total: … USD` dentro del log del piloto; ahora sale del snapshot
  serializado, y los registros antiguos se siguen leyendo por compatibilidad.

Cada panel se renderiza aislado: un backend caído deja ese bloque en "no
comprobable" en vez de abortar el informe entero.
"""
import datetime
import html
import sys

from governance_ai.core.i18n import detect, t
from governance_ai.core.platform import reconfigure_utf8, state_dir
from governance_ai.governance.models import Dimension
from governance_ai.reporting import pilot as pilot_module
from governance_ai.reporting import governance_views as views

reconfigure_utf8()

STATE = state_dir()
LANG = detect("")
DAYS = 7


def _(key, lang=None):
    return t(key, lang or LANG)


def capture(argv, *, lang=None, identities_toml=None, teams_toml=None,
            budgets_toml=None):
    """Informe textual con la configuración central, pasada como valor.

    Sigue existiendo porque el Server sirve varias vistas de coste con el mismo
    contrato de texto que la CLI; lo que desapareció es el rodeo por disco y por
    entorno para hacer llegar los presupuestos.
    """
    from governance_ai.reporting import costs
    return costs.capture(argv, lang=lang, identities_toml=identities_toml,
                         teams_toml=teams_toml, budgets_toml=budgets_toml)


def panel(render, *args, **kwargs) -> str:
    """Un panel que falla no puede llevarse por delante el informe entero."""
    lang = kwargs.get("lang")
    if not lang:
        for a in reversed(args):
            if isinstance(a, str) and a in ("es", "en"):
                lang = a
                break
    resolved_lang = detect(lang) if lang else LANG
    try:
        output = render(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001
        unverifiable = t("rep.unverifiable", resolved_lang)
        output = f"{unverifiable}: {exc}"
    no_data = t("rep.no_data", resolved_lang)
    return html.escape(output or no_data)


def daily_series():
    """Gasto diario del piloto: del snapshot archivado, o del registro legacy."""
    series = []
    for entry in pilot_module.entries(STATE / "pilot-log.jsonl"):
        total = pilot_module._total_cost(entry)
        if total is not None:
            series.append((entry["date"], total))
    return series[-14:]


def sparkline(series, lang=None):
    if len(series) < 2:
        return f"<p>{_('rep.pending', lang)}</p>"
    vals = [v for _, v in series]
    top = max(vals) or 1.0
    w, h, step = 560, 80, 560 / (len(vals) - 1)
    pts = " ".join(f"{i*step:.0f},{h - (v/top)*(h-8) - 4:.0f}" for i, v in enumerate(vals))
    labels = f"{series[0][0]} … {series[-1][0]} · {_('rep.max', lang)} {top:.2f} USD"
    return (f'<svg width="{w}" height="{h}" role="img" aria-label="daily spend">'
            f'<polyline points="{pts}" fill="none" stroke="#e67e22" stroke-width="2"/></svg>'
            f'<br><small>{labels}</small>')


def _table(service, dimension: Dimension, lang: str) -> str:
    snapshot = service.snapshot(views.query(days=DAYS, dimension=dimension))
    lines = (views.model_table_lines(snapshot, lang=lang, days=DAYS)
             if dimension is Dimension.MODEL
             else views.table_lines(snapshot, dimension=dimension, lang=lang,
                                    days=DAYS))
    return "\n".join(lines)


def render(lang: str | None = None, *, identities_toml=None, teams_toml=None,
           budgets_toml=None, service=None) -> str:
    """Informe completo. Una sola composición del servicio para los cinco paneles.

    Nada de estado global mutable: el idioma es un parámetro y el servicio se
    puede inyectar, que es lo que permite probar el informe sin red.
    """
    lang = detect(lang) if lang else LANG
    if service is None:
        service = views.service(
            identities_toml=identities_toml, teams_toml=teams_toml,
            budgets_toml=budgets_toml,
            central=budgets_toml is not None)
    week = datetime.date.today().strftime("%Y-W%W")
    return f"""<meta charset="utf-8"><title>{_('rep.title', lang)} {week}</title>
<style>body{{font-family:system-ui;max-width:720px;margin:2rem auto;padding:0 1rem}}
pre{{background:#f4f4f4;padding:1rem;border-radius:8px;overflow-x:auto}}
h1{{font-size:1.3rem}} h2{{font-size:1.05rem;margin-top:1.6rem}}</style>
<h1>{_('rep.title', lang)} {week}</h1>
<h2>{_('rep.daily', lang)}</h2>{sparkline(daily_series(), lang)}
<h2>{_('rep.by_ticket', lang)}</h2><pre>{panel(_table, service, Dimension.TICKET, lang)}</pre>
<h2>{_('rep.by_user', lang)}</h2><pre>{panel(_table, service, Dimension.USER, lang)}</pre>
<h2>{_('rep.by_model', lang)}</h2><pre>{panel(_table, service, Dimension.MODEL, lang)}</pre>
<h2>{_('rep.forecast', lang)}</h2><pre>{panel(views.forecast_text, service, days=DAYS, lang=lang)}</pre>
<h2>{_('rep.cache', lang)}</h2><pre>{panel(views.cache_text, service, days=DAYS, lang=lang)}</pre>
<p><small>{_('rep.generated', lang)} {datetime.datetime.now():%Y-%m-%d %H:%M} — weekly-report.py.
{_('rep.archive', lang)} {STATE / 'archive'}/.</small></p>"""


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    lang = detect(argv[argv.index("--lang") + 1]) if "--lang" in argv else LANG
    body = render(lang)
    week = datetime.date.today().strftime("%Y-W%W")

    if "--stdout" in argv:
        print(body)
        return 0
    outdir = STATE / "reports"
    outdir.mkdir(parents=True, exist_ok=True)
    out = outdir / f"informe-{week}.html"
    out.write_text(body, encoding="utf-8")
    print(f"informe escrito: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
