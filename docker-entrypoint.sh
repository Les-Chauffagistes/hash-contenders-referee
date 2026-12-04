#!/bin/sh
# Entrypoint commun aux services Python : lit les secrets Swarm (/run/secrets), construit
# les variables d'environnement dérivées, puis remplace le shell par la commande (CMD)
# pour que l'application soit PID 1 et reçoive le SIGTERM de `docker stop`.
set -eu

DB_PASSWORD=$(cat /run/secrets/db_password)
export DATABASE_URL="postgresql://${DB_USER}:${DB_PASSWORD}@${DB_HOST}:5432/${DB_NAME}"
JWT_SECRET=$(cat /run/secrets/jwt_secret)
# api_token n'est monté par aucune stack actuelle : facultatif, vide s'il est absent
API_TOKEN=$(cat /run/secrets/api_token 2>/dev/null || true)
export JWT_SECRET API_TOKEN

until prisma migrate deploy; do
  echo "DB pas prête, nouvel essai dans 2s..."
  sleep 2
done

exec "$@"
