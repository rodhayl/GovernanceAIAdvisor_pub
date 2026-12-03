#!/usr/bin/env python3
"""Guided configuration plus native per-user installation.

This file lives with the installers so it is available both in a checkout and
in an extracted release bundle. It deliberately writes user config securely
(with backups and transactional updates) and delegates lifecycle work to the
platform front door.
"""
from __future__ import annotations

import getpass
import copy
import json
import math
import os
import pathlib
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib


ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from governance_ai.core.i18n import detect, t_default  # noqa: E402
from governance_ai.core.platform import (  # noqa: E402
    atomic_write_text, config_dir, ensure_private_directory, is_windows,
    langfuse_host, load_env, read_toml, reconfigure_utf8,
    set_private_permissions, timestamp_tag,
)
from governance_ai.core.validation import parse_boolean  # noqa: E402
from governance_ai.providers.dispatcher import parse_providers  # noqa: E402
from governance_ai.core.governance_config import parse as parse_governance_config  # noqa: E402

CONF = config_dir()
if is_windows():
    reconfigure_utf8()


def ask(prompt: str, default: str = "", *, secret: bool = False) -> str:
    if secret:
        # El valor guardado nunca se pinta: sugerirlo en claro convertiría el wizard
        # en la forma más cómoda de leer el token de otro usuario de la máquina.
        tag = " [Enter para conservar el actual]" if default else ""
    else:
        tag = f" [{default}]" if default else " [Enter para saltar]"
    full = f"  {prompt}{tag}: "
    try:
        value = getpass.getpass(full) if secret and sys.stdin.isatty() else input(full)
    except EOFError:
        value = ""
    cleaned = value.replace("\r", "").replace("\n", "").strip()
    return cleaned or default


def yesno(prompt: str, default_yes: bool = True) -> bool:
    answer = ask(f"{prompt} ({'S/n' if default_yes else 's/N'})").lower()
    return default_yes if not answer else answer in ("s", "si", "sí", "y", "yes")


def section(number: int, title: str) -> None:
    print(f"\n── {number}. {title} " + "─" * max(0, 50 - len(title)))


def load_existing_env(env_file: pathlib.Path) -> dict[str, str]:
    if not env_file.is_file():
        return {}
    return load_env(env_file, strict=True)


def load_existing_toml(path: pathlib.Path) -> dict:
    if not path.is_file():
        return {}
    res = read_toml(path, default=None)
    if res is None:
        raise ValueError(f"{path.name}: configuración TOML existente inválida")
    return res if isinstance(res, dict) else {}


def sanitize_prefix(raw: str) -> str:
    """Sanitize provider prefix keys to clean alphanumeric identifiers."""
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "", raw.strip().upper())
    return cleaned


MAX_BACKUPS = 5


def assign_prefix(providers: dict[str, str], prefix: str, provider: str) -> None:
    """Asigna un prefijo avisando en voz alta si se lo quita a otro proveedor."""
    previous = providers.get(prefix)
    if previous and previous != provider:
        print(f"  ⚠️  El prefijo '{prefix}' ya estaba asignado a '{previous}'. Se reasigna a '{provider}'.")
    providers[prefix] = provider


def report_result(doctor_code: int) -> None:
    """El mensaje final refleja lo que dijo el doctor, no lo que gustaría oír."""
    if doctor_code == 0:
        print("\n✅ Todo en verde. Crea una rama feature/PROJ-123-… y lanza Codex o Claude.")
    else:
        print("\n⚠️  La instalación terminó; el doctor muestra arriba los pasos manuales pendientes.")


def render_providers(providers: dict[str, str]) -> str:
    """Construye el TOML de proveedores y falla si no parsea, antes de tocar el disco."""
    return render_configuration({"providers": dict(sorted(providers.items()))})


def render_configuration(document: dict) -> str:
    """Serializa los tipos nativos de configuración sin omitir campos existentes."""
    def key(value):
        return value if re.fullmatch(r"[A-Za-z0-9_-]+", value) else json.dumps(value, ensure_ascii=False)

    def value(item):
        if isinstance(item, str):
            return json.dumps(item, ensure_ascii=False)
        if isinstance(item, bool):
            return "true" if item else "false"
        if isinstance(item, (int, float)):
            return str(item)
        if isinstance(item, list):
            return "[" + ", ".join(value(entry) for entry in item) + "]"
        if isinstance(item, dict):
            return "{ " + ", ".join(f"{key(k)} = {value(v)}" for k, v in item.items()) + " }"
        raise ValueError(t_default("wizard.invalid_configuration_value"))

    lines = [f"{key(k)} = {value(v)}" for k, v in document.items() if not isinstance(v, dict)]
    for name, table in document.items():
        if isinstance(table, dict):
            lines.append(f"[{key(name)}]")
            lines.extend(f"{key(k)} = {value(v)}" for k, v in table.items())
    content = "\n".join(lines) + "\n"
    tomllib.loads(content)
    return content


def backup_config(destination: pathlib.Path, files: list[pathlib.Path]) -> pathlib.Path | None:
    existing_files = [f for f in files if f.is_file()]
    if not existing_files:
        return None
    backups_dir = ensure_private_directory(destination / "backups")
    stamp = timestamp_tag(micro=True)
    backup_path = ensure_private_directory(backups_dir / f"{stamp}-pre-wizard")
    for src in existing_files:
        target = backup_path / src.name
        shutil.copy2(src, target)
        set_private_permissions(target)
    # Cada ejecución deja otra copia de las credenciales en disco; se conservan las
    # cinco últimas, igual que `govai config pull`. `existing[-1]` es la recién creada.
    existing = sorted(p for p in backups_dir.glob("*-pre-wizard") if p.is_dir())
    for old in existing[:-MAX_BACKUPS]:
        shutil.rmtree(old, ignore_errors=True)
    return backup_path


def write_text(path: pathlib.Path, value: str) -> None:
    atomic_write_text(path, value)


def protect_env(path: pathlib.Path) -> None:
    if is_windows():
        identity = os.environ.get("USERDOMAIN", "") + "\\" + os.environ.get("USERNAME", "")
        result = subprocess.run(
            ["icacls.exe", str(path), "/inheritance:r", "/grant:r", f"{identity}:(F)", "/c"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
        )
        if result.returncode:
            raise RuntimeError(f"no se pudo proteger {path} con ACL de usuario")
        print(f"  ✓ {path} (ACL usuario actual)")
    else:
        path.chmod(0o600)
        print(f"  ✓ {path} (600)")


def write_configuration(destination: pathlib.Path,
                        files: dict[pathlib.Path, str]) -> None:
    """Replace generated files as one recoverable configuration transaction."""
    if not files:
        return
    destination = destination.resolve()
    ensure_private_directory(destination)
    staging = pathlib.Path(tempfile.mkdtemp(
        prefix=".govai-staging-", dir=destination))
    originals = staging / "originals"
    originals.mkdir()
    replaced: list[pathlib.Path] = []
    recovery_failed = False
    try:
        for target, content in files.items():
            target = pathlib.Path(target)
            if target.parent.resolve() != destination:
                raise ValueError("fichero de configuración fuera del directorio del wizard")
            if target.exists() and not target.is_file():
                raise OSError(f"{target.name}: no es un fichero regular")
            if target.is_file():
                shutil.copy2(target, originals / target.name)
            write_text(staging / target.name, content)

        for target in files:
            target = pathlib.Path(target)
            os.replace(staging / target.name, target)
            replaced.append(target)

        for target in replaced:
            protect_env(target)
    except Exception as exc:
        for target in reversed(replaced):
            original = originals / target.name
            try:
                if original.is_file():
                    os.replace(original, target)
                else:
                    target.unlink(missing_ok=True)
            except OSError:
                recovery_failed = True
        if recovery_failed:
            raise RuntimeError(t_default("wizard.recovery_failed").format(path=staging)) from exc
        raise
    finally:
        if not recovery_failed:
            shutil.rmtree(staging, ignore_errors=True)


def run_installer(components: list[str]) -> int:
    no_native_service = parse_boolean(os.environ.get("GOVAI_NO_SYSTEMCTL")) or parse_boolean(os.environ.get("GOVAI_NO_TASK"))
    no_start = parse_boolean(os.environ.get("GOVAI_NO_START")) or no_native_service
    if is_windows():
        shell = shutil.which("pwsh") or shutil.which("powershell")
        if not shell:
            print("  ✗ PowerShell no está disponible")
            return 127
        installer = ROOT / "installers/windows/install.ps1"
        quote = lambda value: str(value).replace("'", "''")  # noqa: E731
        values = ",".join(f"'{quote(item)}'" for item in components)
        command = (f"& '{quote(installer)}' -Action install -Component @({values}) "
                   f"-Source '{quote(ROOT)}'")
        if no_native_service:
            command += " -NoService"
        if no_start:
            command += " -NoStart"
        return subprocess.run(
            [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
            check=False,
        ).returncode

    folder = "macos" if platform.system() == "Darwin" else "linux"
    command = ["bash", str(ROOT / f"installers/{folder}/install.sh"), "install",
               "--source", str(ROOT)]
    for component in components:
        command += ["--component", component]
    if no_native_service:
        command.append("--no-service")
    if no_start:
        command.append("--no-start")
    return subprocess.run(command, check=False).returncode


def installed_shim() -> str:
    result = subprocess.run(
        [sys.executable, str(ROOT / "installers/common/lifecycle.py"), "status"],
        capture_output=True, text=True, encoding="utf-8", check=False,
    )
    if result.returncode:
        return ""
    try:
        status = json.loads(result.stdout)
    except Exception:
        return ""
    manifest_path = status.get("manifest")
    if not manifest_path or not pathlib.Path(manifest_path).is_file():
        return ""
    try:
        manifest = json.loads(pathlib.Path(manifest_path).read_text(encoding="utf-8"))
    except Exception:
        return ""
    return next(iter(manifest.get("shims", [])), "")


def main() -> int:
    print("╔══════════════════════════════════════════════════════╗")
    print("║  Wizard de gobernanza de coste IA — de cero a verde  ║")
    print("╚══════════════════════════════════════════════════════╝")
    ensure_private_directory(CONF)

    try:
        existing_env = load_existing_env(CONF / "env")
        provider_path = CONF / "providers.toml"
        existing_providers = parse_providers(provider_path.read_text(encoding="utf-8")) if provider_path.exists() else {}
        existing_budgets = load_existing_toml(CONF / "budgets.toml")
        existing_policy = load_existing_toml(CONF / "policy.toml")
        existing_config = parse_governance_config(
            render_configuration(existing_budgets), render_configuration(existing_policy))
        if existing_config.errors:
            raise ValueError("; ".join(existing_config.errors))
    except ValueError as exc:
        print(f"  ✗ {exc}. Se conserva la configuración existente; corrígela y vuelve a ejecutar el wizard.")
        return 1

    env_map: dict[str, str] = dict(existing_env)

    section(1, "Idioma / Language")
    lang_default = existing_env.get("GOVAI_LANG", detect(""))
    lang = ask("es / en", default=lang_default)
    env_map["GOVAI_LANG"] = lang if lang in ("es", "en") else "es"

    section(2, "Langfuse (obligatorio: aquí viven los datos)")
    host_default = langfuse_host(existing_env)

    host = ask("Host", default=host_default)
    # También se conservan al reejecutar: si no, pulsar Enter abortaría el wizard de
    # alguien que ya lo tenía todo configurado.
    public = ask("Public key (pk-lf-…)", default=existing_env.get("LANGFUSE_PUBLIC_KEY", ""))
    secret = ask("Secret key (sk-lf-…)", secret=True,
                 default=existing_env.get("LANGFUSE_SECRET_KEY", ""))
    if not (public and secret):
        print("  ✗ Sin claves de Langfuse no hay sistema. Créalas en Settings → API Keys y vuelve a ejecutar el wizard.")
        return 1

    env_map["LANGFUSE_HOST"] = host
    env_map["LANGFUSE_PUBLIC_KEY"] = public
    env_map["LANGFUSE_SECRET_KEY"] = secret
    env_map["LANGFUSE_PROXY_URL"] = existing_env.get("LANGFUSE_PROXY_URL", "http://127.0.0.1:4318/v1/traces")
    env_map["PROXY_COST_ONLY"] = existing_env.get("PROXY_COST_ONLY", "1")
    env_map["GOVAI_LANGFUSE_MONTHLY_UNIT_LIMIT"] = existing_env.get("GOVAI_LANGFUSE_MONTHLY_UNIT_LIMIT", "50000")

    providers: dict[str, str] = dict(existing_providers)

    section(3, "Jira (opcional — write-back de coste al ticket)")
    jira_url_def = existing_env.get("JIRA_BASE_URL", "")
    jira_url = ask("URL base (https://tuorg.atlassian.net)", default=jira_url_def)
    if jira_url:
        env_map["JIRA_BASE_URL"] = jira_url
        env_map["JIRA_EMAIL"] = ask("Email de la cuenta", default=existing_env.get("JIRA_EMAIL", ""))
        env_map["JIRA_API_TOKEN"] = ask("API token", secret=True, default=existing_env.get("JIRA_API_TOKEN", ""))
        field = ask("Campo numérico AI Cost (customfield_XXXXX)", default=existing_env.get("JIRA_COST_FIELD", ""))
        if field:
            env_map["JIRA_COST_FIELD"] = field
        jira_def_prefixes = ",".join(k for k, v in existing_providers.items() if v == "jira") or "GOV,OPS"
        raw_prefixes = ask("Prefijos que van a Jira (GOV,OPS)", default=jira_def_prefixes)
        providers = {key: value for key, value in providers.items() if value != "jira"}
        for prefix in raw_prefixes.split(","):
            clean_prefix = sanitize_prefix(prefix)
            if clean_prefix:
                assign_prefix(providers, clean_prefix, "jira")

    section(4, "Trello (opcional)")
    trello_key_def = existing_env.get("TRELLO_KEY", "")
    trello_key = ask("API key (32 hex)", default=trello_key_def)
    if trello_key:
        env_map["TRELLO_KEY"] = trello_key
        env_map["TRELLO_TOKEN"] = ask("Token (ATTA…)", secret=True, default=existing_env.get("TRELLO_TOKEN", ""))
        trello_def_map = existing_env.get("TRELLO_BOARD_MAP", "")
        board_map = ask("Mapa prefijo=tablero (GOV=abc123id)", default=trello_def_map)
        if board_map:
            env_map["TRELLO_BOARD_MAP"] = board_map
            providers = {key: value for key, value in providers.items() if value != "trello"}
            for pair in board_map.split(","):
                if "=" in pair:
                    raw_pref, board_id = pair.split("=", 1)
                    clean_prefix = sanitize_prefix(raw_pref)
                    if clean_prefix:
                        assign_prefix(providers, clean_prefix, "trello")

    section(5, "Presupuestos (opcional)")
    def_monthly = ""
    if "global" in existing_budgets and "monthly" in existing_budgets["global"]:
        def_monthly = str(existing_budgets["global"]["monthly"])
    def_per_ticket = ""
    if "budgets" in existing_budgets and existing_budgets["budgets"]:
        first_pat = next(iter(existing_budgets["budgets"]))
        def_per_ticket = f"{first_pat}={existing_budgets['budgets'][first_pat]}"

    while True:
        monthly_input = ask("Presupuesto global mensual en USD (p. ej. 200)", default=def_monthly)
        if not monthly_input:
            monthly_val = None
            break
        try:
            val = float(monthly_input.replace(",", "."))
            if not math.isfinite(val) or val < 0:
                print("  ✗ " + t_default("wizard.invalid_budget"))
                continue
            monthly_val = val
            break
        except ValueError:
            print("  ✗ Valor numérico no válido (p. ej. 200 o 200.5).")

    while True:
        per_ticket_input = ask("Presupuesto por ticket (GOV-*=5)", default=def_per_ticket)
        if not per_ticket_input:
            per_ticket_pair = None
            break
        if "=" in per_ticket_input:
            pat, val_str = per_ticket_input.split("=", 1)
            pat = pat.strip()
            try:
                val = float(val_str.strip().replace(",", "."))
                if not math.isfinite(val) or val < 0:
                    print("  ✗ " + t_default("wizard.invalid_budget"))
                    continue
                per_ticket_pair = (pat, val)
                break
            except ValueError:
                print("  ✗ Valor numérico no válido en presupuesto por ticket.")
        else:
            print("  ✗ Formato no válido. Usa PATRÓN=VALOR (p. ej. GOV-*=5).")

    budgets_content = None
    policy_content = None

    if monthly_val is not None or per_ticket_pair is not None:
        budget_document = copy.deepcopy(existing_budgets)
        if monthly_val is not None:
            budget_document.setdefault("global", {})["monthly"] = monthly_val
        if not existing_budgets or per_ticket_pair is not None:
            budget_document.setdefault("budgets", {})
        if per_ticket_pair is not None:
            pat, val = per_ticket_pair
            budget_document["budgets"][pat] = val
        try:
            if budget_document != existing_budgets:
                budgets_content = render_configuration(budget_document)
        except tomllib.TOMLDecodeError as exc:
            print(f"  ✗ TOML generado para presupuestos no es válido: {exc}")
            return 1

        def_action = existing_policy.get("on_budget_exceeded", "warn")
        while True:
            action = ask("Al superar presupuesto: warn / confirm / downgrade", default=def_action).lower()
            if action in ("warn", "confirm", "downgrade"):
                break
            print("  ✗ Opción no válida. Elige warn, confirm o downgrade.")

        policy_document = copy.deepcopy(existing_policy)
        policy_document["on_budget_exceeded"] = action
        if action == "downgrade":
            def_claude = existing_policy.get("downgrade_model_claude", "")
            def_codex = existing_policy.get("downgrade_model_codex", "")
            claude_model = ask("Modelo Claude aprobado para downgrade", default=def_claude)
            codex_model = ask("Modelo Codex aprobado para downgrade", default=def_codex)
            if not (claude_model and codex_model):
                print("  ✗ Downgrade requiere un modelo aprobado distinto para Claude y Codex.")
                return 1
            policy_document["downgrade_model_claude"] = claude_model
            policy_document["downgrade_model_codex"] = codex_model
        try:
            if policy_document != existing_policy:
                policy_content = render_configuration(policy_document)
        except tomllib.TOMLDecodeError as exc:
            print(f"  ✗ TOML generado para política no es válido: {exc}")
            return 1
        candidate = parse_governance_config(
            render_configuration(budget_document), render_configuration(policy_document))
        if candidate.errors:
            print("  ✗ " + t_default("gov.config_errors") + ": " + "; ".join(candidate.errors))
            return 1

    section(6, "Alertas (opcional)")
    webhook_def = existing_env.get("GOVAI_WEBHOOK_URL", "")
    webhook = ask("Webhook Slack/Teams/genérico (URL)", default=webhook_def)
    if webhook:
        env_map["GOVAI_WEBHOOK_URL"] = webhook

    section(7, "Componentes")
    components = ["agent"]
    if yesno("¿Instalar panel local (http://127.0.0.1:4390)?"):
        components.append("ui")
    if yesno("¿Instalar servidor multiusuario con Docker Compose?", default_yes=False):
        admin_pass_def = existing_env.get("GOVAI_ADMIN_PASSWORD", "")
        admin_password = ask("Contraseña inicial de admin", secret=True, default=admin_pass_def)
        if not admin_password:
            print("  ✗ El servidor requiere una contraseña inicial no vacía.")
            return 1
        env_map["GOVAI_ADMIN_PASSWORD"] = admin_password
        components.append("server")
    elif "GOVAI_ADMIN_PASSWORD" in env_map and not env_map["GOVAI_ADMIN_PASSWORD"]:
        # No reinstalar el servidor no es motivo para borrar su contraseña: solo se
        # limpia la clave vacía heredada de una ejecución anterior.
        del env_map["GOVAI_ADMIN_PASSWORD"]

    # El contenido se construye y valida **antes** de tocar el disco: si el TOML de
    # proveedores fuese inválido después de escribir env/budgets/policy, el wizard
    # abortaría dejando la configuración a medias, que es justo lo que se prohíbe.
    providers_content = None
    if providers:
        try:
            if any(key not in existing_providers and not re.fullmatch(r"[A-Za-z0-9_-]+", key)
                   for key in providers):
                raise ValueError(t_default("wizard.invalid_provider_prefix"))
            providers_content = render_providers(providers)
        except ValueError as exc:
            print(f"  ✗ TOML generado para proveedores no es válido: {exc}")
            return 1

    section(8, "Escribiendo configuración")
    env_path = CONF / "env"

    files_to_check = [env_path, CONF / "budgets.toml", CONF / "policy.toml", CONF / "providers.toml"]
    backup_path = backup_config(CONF, files_to_check)
    if backup_path is not None:
        print(f"  ✓ Copia de seguridad guardada en {backup_path}")

    env_lines = ["# Generado por el wizard de GovernanceAIAdvisor"]
    for k in sorted(env_map):
        v = env_map[k]
        env_lines.append(f"{k}={v}")
    generated = {env_path: "\n".join(env_lines) + "\n"}
    if budgets_content is not None:
        generated[CONF / "budgets.toml"] = budgets_content
    if policy_content is not None:
        generated[CONF / "policy.toml"] = policy_content
    if providers_content is not None:
        generated[CONF / "providers.toml"] = providers_content
    try:
        write_configuration(CONF, generated)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"  ✗ No se pudo guardar la configuración: {exc}")
        return 1

    section(9, "Instalación por usuario")
    result = run_installer(components)
    if result:
        print("  ✗ El instalador falló; revisa la salida de arriba.")
        return result

    section(10, "Verificación final")
    shim = installed_shim()
    doctor = subprocess.run([shim, "doctor"], check=False).returncode if shim else 1
    report_result(doctor)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
