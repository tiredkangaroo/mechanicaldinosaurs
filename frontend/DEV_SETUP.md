# Local frontend development

The console supports SQLite when `DEBUG=true` and `DATABASE_URL` is not set.
This is for local development only; deployments should use PostgreSQL.

On this Mac, Python 3.13 and the dependencies are installed in `.venv`.
To recreate the environment:

```sh
brew install python@3.13 libpq
cd frontend
python3.13 -m venv .venv
PATH="/opt/homebrew/opt/libpq/bin:$PATH" \
LDFLAGS="-L/opt/homebrew/opt/libpq/lib -L/opt/homebrew/opt/openssl@3/lib" \
CPPFLAGS="-I/opt/homebrew/opt/libpq/include -I/opt/homebrew/opt/openssl@3/include" \
.venv/bin/pip install -r requirements.txt
```

Initialize the local database and create a login:

```sh
DEBUG=true SECRET_KEY=local-development-only .venv/bin/python manage.py migrate
DEBUG=true SECRET_KEY=local-development-only .venv/bin/python manage.py createsuperuser
```

Start the UI with `./run-local.sh`, then visit <http://127.0.0.1:8000/>.
Kubernetes, Cloudflare, and Resend email can be configured by a staff user in
the console settings; credentials are encrypted in the database. Set the same
`CONSOLE_CREDENTIALS_ENCRYPTION_KEY` for the console and automation engine:

```sh
.venv/bin/python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'
```

Email notifications use the Resend API key, sender address, and verified
sending domain saved under **Settings → Email**; they no longer use
`RESEND_API_KEY` or `EMAIL_DOMAIN` environment variables.

Alternatively, provide `KUBERNETES_API_URL`, `KUBERNETES_TOKEN`, and
`KUBERNETES_CA_CERT_FILE` (or `KUBERNETES_CA_CERT`) in the environment. Client
certificate credentials are also supported with `KUBERNETES_CLIENT_CERT_FILE`
and `KUBERNETES_CLIENT_KEY_FILE`. Existing `k3s-config.yaml` and
`KUBECONFIG_FILE` configurations remain supported. The local launcher ignores
`DATABASE_URL` by default and uses SQLite; run `USE_DATABASE_URL=true
./run-local.sh` to use the PostgreSQL URL configured in `.env`.
