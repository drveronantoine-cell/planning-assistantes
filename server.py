"""
Petit serveur relais (proxy) pour l'outil "Suivi des heures" du cabinet.

Rôle : cacher la clé jsonbin.io côté serveur (jamais envoyée au navigateur),
et transmettre les lectures/écritures vers jsonbin.io.

Variables d'environnement à définir dans le tableau de bord Render :
  JSONBIN_ID  = l'identifiant de votre bin jsonbin.io
  JSONBIN_KEY = votre X-Master-Key jsonbin.io

Aucune donnée n'est stockée sur ce serveur lui-même : il ne fait que relayer
vers jsonbin.io, donc pas de souci de perte de données au redémarrage.
"""

import json
import os
import threading
import time
import urllib.request
import urllib.error
from flask import Flask, jsonify, request, Response

app = Flask(__name__)

JSONBIN_ID = os.environ.get("JSONBIN_ID", "")
JSONBIN_KEY = os.environ.get("JSONBIN_KEY", "")
JSONBIN_BASE = f"https://api.jsonbin.io/v3/b/{JSONBIN_ID}"

# Notifications (optionnel) : service gratuit ntfy.sh -> notification sur le téléphone.
#   NTFY_TOPIC = un nom secret et difficile à deviner (ex. cabinet-asm-k7x92qf)
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")
NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh")

# Sauvegarde automatique quotidienne (optionnelle) : créez un 2e "bin" sur jsonbin.io
# (contenu {} ) et mettez son identifiant dans BACKUP_BIN_ID. Une copie complète y est
# écrite au plus une fois par 24 h (elle remplace la copie précédente).
BACKUP_BIN_ID = os.environ.get("BACKUP_BIN_ID", "")
BACKUP_EVERY = 24 * 3600
_last_backup = 0.0

REQUEST_TIMEOUT = 20  # secondes, plus tolérant qu'avant (était 10)
MAX_ATTEMPTS = 3


def _open_with_retry(req):
    """Envoie la requête à jsonbin.io, avec 2 nouvelles tentatives en cas de
    lenteur/coupure passagère, avant d'abandonner."""
    last_err = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            return urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT)
        except urllib.error.HTTPError:
            raise  # une vraie erreur HTTP (403, 404...) ne se résout pas en réessayant
        except urllib.error.URLError as e:
            last_err = e
            if attempt < MAX_ATTEMPTS:
                time.sleep(1.5 * attempt)  # petite pause avant de réessayer
    raise last_err


def _ids(items):
    return {x.get("id") for x in (items or []) if isinstance(x, dict) and x.get("id")}


def _detect_requests(old, new):
    """Compare l'ancienne et la nouvelle version des données et décrit les
    NOUVELLES demandes (sans aucun texte libre ni donnée patient)."""
    emp = {e.get("id"): e.get("name", "?") for e in (new.get("employees") or []) if isinstance(e, dict)}
    lines = []
    old_entries = _ids(old.get("entries"))
    for e in new.get("entries") or []:
        if not isinstance(e, dict) or e.get("id") in old_entries or e.get("status") != "pending":
            continue
        who = emp.get(e.get("employeeId"), "?")
        if e.get("type") == "cp_pris":
            lines.append(f"🌴 Demande de CP — {who}")
        elif e.get("type") == "ajustement":
            lines.append(f"⏱️ Ajustement d'heures à valider — {who}")
        else:
            lines.append(f"⏳ Demande à valider — {who}")
    labels = [
        ("savRequests", "🛠️ Nouvelle demande de SAV"),
        ("commandes", "📦 Nouveau matériel à commander"),
        ("courses", "🛒 Nouvel article à acheter"),
        ("problemes", "💡 Nouveau problème / suggestion"),
    ]
    for key, label in labels:
        n = len(_ids(new.get(key)) - _ids(old.get(key)))
        if n:
            lines.append(label + (f" (×{n})" if n > 1 else ""))
    return lines


def _notify(lines):
    if not NTFY_TOPIC or not lines:
        return
    try:
        req = urllib.request.Request(
            f"{NTFY_SERVER}/{NTFY_TOPIC}",
            data="\n".join(lines[:8]).encode("utf-8"),
            method="POST",
            headers={"Title": "Cabinet : nouvelle demande".encode("utf-8").decode("latin-1"),
                     "Tags": "bell", "Priority": "high", "User-Agent": "SuiviHeuresCabinet/1.0"},
        )
        urllib.request.urlopen(req, timeout=10).read()
    except Exception as exc:  # une notification ratée ne doit jamais bloquer l'enregistrement
        print("Notification échouée :", exc)


def _read_previous():
    """Lit l'état actuel avant écrasement (une seule tentative, sinon None)."""
    if not NTFY_TOPIC:
        return None
    try:
        req = urllib.request.Request(
            JSONBIN_BASE + "/latest",
            headers={"X-Master-Key": JSONBIN_KEY, "X-Bin-Meta": "false",
                     "User-Agent": "Mozilla/5.0 (compatible; SuiviHeuresCabinet/1.0)"},
        )
        with urllib.request.urlopen(req, timeout=8) as res:
            return json.loads(res.read().decode("utf-8"))
    except Exception as exc:
        print("Notification : état précédent illisible :", exc)
        return None


def _maybe_backup(payload):
    """Écrit une copie de secours dans le 2e bin, au plus une fois par jour."""
    global _last_backup
    if not BACKUP_BIN_ID or time.time() - _last_backup < BACKUP_EVERY:
        return
    _last_backup = time.time()  # évite plusieurs tentatives simultanées
    try:
        req = urllib.request.Request(
            f"https://api.jsonbin.io/v3/b/{BACKUP_BIN_ID}",
            data=json.dumps(payload).encode("utf-8"),
            method="PUT",
            headers={"Content-Type": "application/json", "X-Master-Key": JSONBIN_KEY,
                     "User-Agent": "Mozilla/5.0 (compatible; SuiviHeuresCabinet/1.0)"},
        )
        urllib.request.urlopen(req, timeout=20).read()
        print("Sauvegarde quotidienne enregistrée.")
    except Exception as exc:
        _last_backup = 0.0  # on réessaiera à la prochaine écriture
        print("Sauvegarde quotidienne échouée :", exc)


def _add_cors(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return resp


@app.after_request
def apply_cors(resp):
    return _add_cors(resp)


@app.route("/api/data", methods=["OPTIONS"])
def preflight():
    return _add_cors(Response(status=204))


@app.route("/api/data", methods=["GET"])
def get_data():
    if not JSONBIN_ID or not JSONBIN_KEY:
        return jsonify({"error": "Serveur non configuré (JSONBIN_ID / JSONBIN_KEY manquants)"}), 500
    req = urllib.request.Request(
        JSONBIN_BASE + "/latest",
        headers={
            "X-Master-Key": JSONBIN_KEY,
            "X-Bin-Meta": "false",
            "User-Agent": "Mozilla/5.0 (compatible; SuiviHeuresCabinet/1.0)",
        },
    )
    try:
        with _open_with_retry(req) as res:
            data = json.loads(res.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")
        return jsonify({"error": f"HTTP {e.code} depuis jsonbin.io", "detail": detail}), 502
    except urllib.error.URLError as e:
        return jsonify({"error": f"jsonbin.io injoignable après {MAX_ATTEMPTS} tentatives : {e}"}), 502
    return jsonify(data)


@app.route("/api/data", methods=["POST"])
def set_data():
    if not JSONBIN_ID or not JSONBIN_KEY:
        return jsonify({"error": "Serveur non configuré (JSONBIN_ID / JSONBIN_KEY manquants)"}), 500
    payload = request.get_json(force=True, silent=True) or {}
    previous = _read_previous()
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        JSONBIN_BASE,
        data=body,
        method="PUT",
        headers={
            "Content-Type": "application/json",
            "X-Master-Key": JSONBIN_KEY,
            "User-Agent": "Mozilla/5.0 (compatible; SuiviHeuresCabinet/1.0)",
        },
    )
    try:
        with _open_with_retry(req) as res:
            res.read()
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")
        return jsonify({"error": f"HTTP {e.code} depuis jsonbin.io", "detail": detail}), 502
    except urllib.error.URLError as e:
        return jsonify({"error": f"jsonbin.io injoignable après {MAX_ATTEMPTS} tentatives : {e}"}), 502
    if BACKUP_BIN_ID:
        threading.Thread(target=_maybe_backup, args=(payload,), daemon=True).start()
    if previous is not None:
        lines = _detect_requests(previous, payload)
        if lines:
            threading.Thread(target=_notify, args=(lines,), daemon=True).start()
    return jsonify({"ok": True})


@app.route("/api/debug")
def debug():
    def preview(s):
        if not s:
            return "(vide)"
        if len(s) <= 8:
            return f"'{s}' (longueur {len(s)})"
        return f"'{s[:4]}...{s[-4:]}' (longueur {len(s)})"
    return jsonify({
        "JSONBIN_ID": preview(JSONBIN_ID),
        "JSONBIN_KEY": preview(JSONBIN_KEY),
    })


@app.route("/")
def index():
    return "Serveur relais OK. Ce service ne sert que l'API /api/data."


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
