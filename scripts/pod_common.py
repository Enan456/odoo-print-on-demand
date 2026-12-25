"""Shared by the helper scripts: where secrets come from and how Odoo is reached. Nothing here prints a secret.

Secrets come from environment variables. As an alternative, set <NAME>_VAULT_PATH (PRINTIFY_VAULT_PATH,
PRINTKK_VAULT_PATH) to a KV path in HashiCorp Vault or OpenBao: the fields are then read with the `vault` or
`bao` command line client (VAULT_CLI picks one; default: whichever is installed), which takes its address and
token from its own environment (VAULT_ADDR / VAULT_TOKEN, BAO_ADDR / BAO_TOKEN).

Odoo: ODOO_URL (default http://127.0.0.1:8069), ODOO_DB, ODOO_USER (default admin), ODOO_PASSWORD (a password
or an API key of that user).
"""
import json
import os
import shutil
import subprocess
import sys
import xmlrpc.client


def vault_fields(path):
    cli = os.environ.get("VAULT_CLI") or next((name for name in ("bao", "vault") if shutil.which(name)), None)
    if not cli:
        sys.exit("a vault path is set but neither `bao` nor `vault` is installed (or set VAULT_CLI)")
    out = subprocess.run([cli, "kv", "get", "-format=json", path], capture_output=True, text=True,
                         stdin=subprocess.DEVNULL)
    if out.returncode:
        sys.exit("could not read %s with %s" % (path, cli))
    data = json.loads(out.stdout).get("data") or {}
    return data.get("data", data)  # KV v2 nests the fields one level deeper than KV v1


def secrets(prefix, fields):
    """{field: value}. `fields` maps a field name (also the vault field) to its environment variable."""
    path = os.environ.get(prefix + "_VAULT_PATH")
    stored = vault_fields(path) if path else {}
    values = {field: os.environ.get(variable) or stored.get(field) or "" for field, variable in fields.items()}
    missing = [fields[field] for field, value in values.items() if not value]
    if missing:
        sys.exit("missing %s (set the variable%s, or %s_VAULT_PATH to a vault path with the field%s %s)" % (
            ", ".join(missing), "s" if len(missing) > 1 else "", prefix, "s" if len(fields) > 1 else "",
            ", ".join(fields)))
    return values


class Odoo:
    def __init__(self, module):
        self.url = os.environ.get("ODOO_URL", "http://127.0.0.1:8069").rstrip("/")
        self.db = os.environ.get("ODOO_DB") or sys.exit("set ODOO_DB to the name of the Odoo database")
        self.pw = os.environ.get("ODOO_PASSWORD") or sys.exit("set ODOO_PASSWORD (password or API key)")
        user = os.environ.get("ODOO_USER", "admin")
        self.uid = xmlrpc.client.ServerProxy(self.url + "/xmlrpc/2/common").authenticate(self.db, user, self.pw, {})
        if not self.uid:
            sys.exit("Odoo login failed (%s, database %s)" % (self.url, self.db))
        self.models = xmlrpc.client.ServerProxy(self.url + "/xmlrpc/2/object", allow_none=True)
        if not self.x("ir.module.module", "search_count", [("name", "=", module), ("state", "=", "installed")]):
            sys.exit("%s is not installed in %s (database %s)" % (module, self.url, self.db))

    def x(self, model, method, *args, **kwargs):
        return self.models.execute_kw(self.db, self.uid, self.pw, model, method, list(args), kwargs)
