#!/bin/bash
# OpenBench server on PythonAnywhere, from a PythonAnywhere Bash console.
# Before the first run: Account page -> API Token -> Create, then open a NEW Bash console (the token reaches consoles as $API_TOKEN).
# Safe to re-run: pulls the repo, reinstalls requirements, migrates, rewrites the WSGI file, reloads the web app.
# Host-local secrets and hosts go to OpenSite/local_settings.py (git-ignored, written once).
set -euo pipefail

# interpreter for the virtualenv: first of 3.11 / 3.10 / 3.12 present on this system image (Django 4.2 runs on each)
PY=${PY:-$(for v in python3.11 python3.10 python3.12; do command -v $v > /dev/null && { echo $v; break; }; done; true)}
[ -n "$PY" ] || { echo "no python3.10 .. 3.12 in this console"; exit 1; }
PYVER=python$(echo "${PY#python}" | tr -d .)   # the same version in PythonAnywhere API form (python311)
DOMAIN=${DOMAIN:-$USER.pythonanywhere.com}
API=${PA_API:-https://www.pythonanywhere.com/api/v0/user/$USER}   # EU accounts: https://eu.pythonanywhere.com/api/v0/user/$USER
REPO=${REPO:-https://github.com/penneponne/OpenBench.git}
SRC=$HOME/OpenBench
VENV=$HOME/.virtualenvs/openbench

: "${API_TOKEN:?no API_TOKEN in this console: Account page -> API Token -> Create, then open a NEW Bash console and run again}"
AUTH="Authorization: Token $API_TOKEN"

echo "[1/6] source"
[ -d "$SRC/.git" ] || git clone -q "$REPO" "$SRC"
git -C "$SRC" pull -q --ff-only
mkdir -p "$SRC/Media/PGNs" "$SRC/Media/Networks" "$SRC/Media/Events"

echo "[2/6] virtualenv"
# --system-site-packages: reuse the numpy / scipy that PythonAnywhere ships (saves disk quota and CPU seconds)
[ -x "$VENV/bin/python" ] || $PY -m venv --system-site-packages "$VENV"
"$VENV/bin/pip" install -q -r "$SRC/requirements.txt"

echo "[3/6] local settings"
LS=$SRC/OpenSite/local_settings.py
if [ ! -f "$LS" ]; then
    KEY=$("$VENV/bin/python" -c 'import secrets; print(secrets.token_urlsafe(50))')
    cat > "$LS" <<EOF
import os
SECRET_KEY = '$KEY'
DEBUG = False
ALLOWED_HOSTS = ['$DOMAIN']
CSRF_TRUSTED_ORIGINS = ['https://$DOMAIN']
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
STATIC_ROOT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'staticfiles')
EOF
fi

echo "[4/6] database + static files"
cd "$SRC"
"$VENV/bin/python" manage.py migrate --noinput
"$VENV/bin/python" manage.py collectstatic --noinput -v 0

echo "[5/6] web app"
# a missing web app answers 403 (not 404) on GET .../webapps/<domain>/, so look for it in the list
apps=$(curl -sf -H "$AUTH" "$API/webapps/") || { echo "API refused $API/webapps/ (token or API host wrong?)"; exit 1; }
if ! echo "$apps" | grep -q "\"domain_name\": *\"$DOMAIN\""; then
    curl -sf -H "$AUTH" -X POST "$API/webapps/" -d domain_name="$DOMAIN" -d python_version="$PYVER" > /dev/null
fi
curl -sf -H "$AUTH" -X PATCH "$API/webapps/$DOMAIN/" \
     -d virtualenv_path="$VENV" -d source_directory="$SRC" -d force_https=true > /dev/null
cat > "/var/www/${DOMAIN//./_}_wsgi.py" <<EOF
import os, sys
sys.path.insert(0, '$SRC')
os.environ['DJANGO_SETTINGS_MODULE'] = 'OpenSite.settings'
from django.core.wsgi import get_wsgi_application
application = get_wsgi_application()
EOF
if ! curl -sf -H "$AUTH" "$API/webapps/$DOMAIN/static_files/" | grep -q '"/static/"'; then
    curl -sf -H "$AUTH" -X POST "$API/webapps/$DOMAIN/static_files/" -d url=/static/ -d path="$SRC/staticfiles" > /dev/null
fi

echo "[6/6] reload"
curl -sf -H "$AUTH" -X POST "$API/webapps/$DOMAIN/reload/" > /dev/null
echo
echo "OpenBench is up at https://$DOMAIN/"
echo "admin account (once): cd $SRC && $VENV/bin/python manage.py createsuperuser"
