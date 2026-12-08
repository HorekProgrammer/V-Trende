#!/usr/bin/env bash
set -Eeuo pipefail

if command -v docker-compose >/dev/null 2>&1; then
  compose=(docker-compose)
elif docker compose version >/dev/null 2>&1; then
  compose=(docker compose)
else
  echo "Ошибка: нужен docker-compose или Docker Compose plugin." >&2
  exit 127
fi

mkdir -p reports

cleanup_test_db() {
  "${compose[@]}" stop test-db >/dev/null 2>&1 || true
  "${compose[@]}" rm -f test-db >/dev/null 2>&1 || true
}
trap cleanup_test_db EXIT

wait_for_postgres() {
  local service=$1
  local user=$2
  local database=$3
  local attempt

  for ((attempt = 1; attempt <= 60; attempt++)); do
    if "${compose[@]}" exec -T "$service" pg_isready -U "$user" -d "$database" >/dev/null 2>&1; then
      return 0
    fi
    sleep 1
  done

  echo "Ошибка: PostgreSQL в сервисе $service не стал доступен." >&2
  "${compose[@]}" logs "$service" >&2 || true
  return 1
}

declare -a passed=()
declare -a failed=()

run_suite() {
  local service=$1
  echo
  echo "=== $service ==="
  if "${compose[@]}" run --rm "$service" 2>&1 | tee "reports/$service.log"; then
    passed+=("$service")
  else
    failed+=("$service")
  fi
}

echo "Сборка образов приложения и тестов..."
"${compose[@]}" build api web backend-unit frontend-unit

run_suite backend-unit
run_suite frontend-unit

echo
echo "Запуск изолированной тестовой БД..."
"${compose[@]}" up -d test-db
wait_for_postgres test-db test vcharte_test

run_suite backend-integration
run_suite frontend-integration

echo
echo "=== Итог тестирования ==="
echo "Успешно: ${passed[*]:-нет}"
echo "Ошибки:  ${failed[*]:-нет}"
echo "Отчёты:  $(pwd)/reports"

if ((${#failed[@]} > 0)); then
  echo "Приложение не запущено: исправьте упавшие тесты и повторите команду." >&2
  exit 1
fi

echo
echo "Запуск рабочей БД и применение миграций..."
"${compose[@]}" up -d db
wait_for_postgres db "${POSTGRES_USER:-vcharte}" "${POSTGRES_DB:-vcharte}"
"${compose[@]}" run --rm migrate

echo "Запуск backend и frontend..."
"${compose[@]}" up -d api web

echo
echo "В Чарте запущен: http://localhost:${APP_PORT:-8080}"
echo "Статус контейнеров:"
"${compose[@]}" ps
