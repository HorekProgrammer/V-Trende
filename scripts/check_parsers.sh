#!/usr/bin/env bash
set -u

PROJECT_DIR="/opt/v-trende"
SERVICE="v-trende-scheduler@prepare.service"

service_state="$(systemctl show "$SERVICE" -p ActiveState --value)"
if [[ "$service_state" == "active" || "$service_state" == "activating" || "$service_state" == "reloading" ]]; then
  echo "Сервис systemd: работает ($service_state)"
  service_active=1
else
  echo "Сервис systemd: не работает ($service_state)"
  service_active=0
fi

cd "$PROJECT_DIR" || exit 1
compose=(docker compose)
if (( EUID != 0 )) && [[ ! -r deploy/.env || ! -r deploy/parser.env ]]; then
  compose=(sudo docker compose)
fi
"${compose[@]}" --ansi never --env-file "$PROJECT_DIR/deploy/.env" \
  --profile scheduler -f deploy/docker-compose.yml run --rm --no-TTY --no-deps \
  --volume "$PROJECT_DIR/parser/weekly_status.py:/app/parser/weekly_status.py:ro" \
  parser python -m parser.weekly_status "$@"
status=$?

if [[ $status -eq 2 && $service_active -eq 0 ]]; then
  echo "ВНИМАНИЕ: журнал не содержит завершения, но сервис уже остановлен."
  systemctl show "$SERVICE" -p Result -p ExecMainStatus --no-pager
  exit 1
fi
exit "$status"
