"""Minimal Stripe webhook listener (Flask).

POST /stripe/webhook  - verifies the Stripe-Signature header, then applies
                        checkout.session.completed / customer.subscription.*
GET  /healthz         - liveness check

Run locally:   STRIPE_WEBHOOK_SECRET=whsec_... flask --app webhook.app run --port 8000
Production:    gunicorn 'webhook.app:create_app()'   (same machine as the daily job, same SQLite file)
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

from flask import Flask, jsonify, request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from permit_bot import db  # noqa: E402
from permit_bot.stripe_billing import SignatureError, handle_webhook  # noqa: E402

log = logging.getLogger("webhook")
MAX_BODY = 512 * 1024  # Stripe events are small; refuse anything huge


def create_app(db_path: str | None = None, webhook_secret: str | None = None) -> Flask:
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = MAX_BODY
    db_file = db_path or os.getenv("PERMIT_DB_PATH", "state/seen_permits.db")
    secret = webhook_secret if webhook_secret is not None else os.getenv("STRIPE_WEBHOOK_SECRET", "")
    default_min = int(os.getenv("DEFAULT_MIN_VALUATION", "100000"))

    @app.get("/healthz")
    def healthz():
        return jsonify(ok=True)

    @app.post("/stripe/webhook")
    def stripe_webhook():
        payload = request.get_data(cache=False)  # raw bytes: required for signature check
        signature = request.headers.get("Stripe-Signature")
        conn = db.connect(db_file)
        try:
            action = handle_webhook(conn, payload, signature, secret, default_min)
        except SignatureError as exc:
            log.warning("rejected webhook: %s", exc)
            return jsonify(error="invalid signature"), 400
        except ValueError:
            return jsonify(error="invalid payload"), 400
        except Exception:  # 500 makes Stripe retry later (and the daily pull also catches up)
            log.exception("webhook processing failed")
            return jsonify(error="processing failed"), 500
        finally:
            conn.close()
        return jsonify(received=True, action=action), 200

    return app


if __name__ == "__main__":  # pragma: no cover
    create_app().run(host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
