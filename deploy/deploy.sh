#!/bin/bash
# Сборка образа и выкладка в кластер katlex: ./deploy/deploy.sh
set -euo pipefail
cd "$(dirname "$0")/.."
CTX=${KUBE_CONTEXT:-katlex}
NS=shoutout
IMAGE=ghcr.io/alun/shoutout:$(git rev-parse --short HEAD)$([ -z "$(git status --porcelain -- app pyproject.toml uv.lock Dockerfile)" ] || echo -dirty-$(date +%s))
k() { kubectl --context "$CTX" "$@"; }

set -a; . ./.env; set +a
if [ "${LLM_VIA_CLUSTER_PROXY:-}" = 1 ]; then
  # Тестовый LiteLLM в кластере: подписка личная, поэтому только со списком логинов
  if [ -z "${ALLOWED_LOGINS:-}" ]; then
    if [ "${LLM_OPEN_ACCESS:-}" != 1 ]; then
      echo "LLM_VIA_CLUSTER_PROXY требует ALLOWED_LOGINS: иначе подпиской сможет пользоваться любой." >&2
      echo "Открыть вход всем на подписке — LLM_OPEN_ACCESS=1." >&2; exit 1
    fi
    echo "ВНИМАНИЕ: вход открыт всем, модель — на личной подписке (LLM_OPEN_ACCESS=1)." >&2
  fi
  LLM_BASE_URL=http://litellm:4000/v1
  OPENAI_API_KEY=$(k -n $NS get secret litellm-secrets -o jsonpath='{.data.LITELLM_MASTER_KEY}' | base64 -d)
elif [ -n "${LLM_BASE_URL:-}" ]; then
  # В .env локальный прокси: его адрес и ключ на сервер не отправляем
  echo "ВНИМАНИЕ: в .env задан LLM_BASE_URL. Выкладка идёт без ключа модели: описание, фразы и объявления работать не будут." >&2
  OPENAI_API_KEY=
  LLM_BASE_URL=
fi

docker buildx build --platform linux/amd64 -t "$IMAGE" --push .

k get ns $NS >/dev/null 2>&1 || k create ns $NS
# regcred для ghcr.io — копия из соседнего namespace
k -n $NS get secret regcred >/dev/null 2>&1 || \
  k -n goulash get secret regcred -o json | jq 'del(.metadata.namespace,.metadata.uid,.metadata.resourceVersion,.metadata.creationTimestamp,.metadata.managedFields,.metadata.annotations)' | k -n $NS apply -f -

# Секреты: из .env (OAuth, ключи) + пароль БД, сгенерированный один раз
PG_PASS=$(k -n $NS get secret shoutout-secrets -o jsonpath='{.data.POSTGRES_PASSWORD}' 2>/dev/null | base64 -d || true)
PG_PASS=${PG_PASS:-$(openssl rand -hex 16)}
k -n $NS create secret generic shoutout-secrets --dry-run=client -o yaml \
  --from-literal=YANDEX_CLIENT_ID="$YANDEX_CLIENT_ID" \
  --from-literal=YANDEX_CLIENT_SECRET="$YANDEX_CLIENT_SECRET" \
  --from-literal=SESSION_SECRET="$SESSION_SECRET" \
  --from-literal=TOKEN_ENCRYPTION_KEY="$TOKEN_ENCRYPTION_KEY" \
  --from-literal=OPENAI_API_KEY="${OPENAI_API_KEY:-}" \
  --from-literal=ALLOWED_LOGINS="${ALLOWED_LOGINS:-}" \
  --from-literal=LLM_BASE_URL="${LLM_BASE_URL:-}" \
  --from-literal=LLM_MODEL="${LLM_MODEL:-}" \
  --from-literal=LLM_REASONING="${LLM_REASONING:-}" \
  --from-literal=WORDSTAT_API_KEY="${WORDSTAT_API_KEY:-}" \
  --from-literal=WORDSTAT_FOLDER_ID="${WORDSTAT_FOLDER_ID:-}" \
  --from-literal=TELEGRAM_BOT_TOKEN="${TELEGRAM_BOT_TOKEN:-}" \
  --from-literal=SITE_PROXY="${SITE_PROXY:-}" \
  --from-literal=IMAGE_MODEL="${IMAGE_MODEL:-}" \
  --from-literal=POSTGRES_PASSWORD="$PG_PASS" \
  --from-literal=DATABASE_URL="postgresql+psycopg://shoutout:$PG_PASS@postgres:5432/shoutout" \
  | k apply -f -

k apply -f deploy/k8s/postgres.yaml
# Зачем хеш секретов в аннотации пода (сами секреты туда не попадают):
# - под читает секреты из переменных окружения только при старте, поэтому после их смены его нужно пересоздать;
# - Kubernetes пересоздаёт под, только если изменился его шаблон. Новый образ шаблон меняет, а новое значение
#   в shoutout-secrets нет: в шаблоне только ссылка на него. Хеш меняется вместе с секретами.
# Не добавлять сюда rollout restart: после apply с новым образом он запускает вторую раскатку, стартуют два новых пода
# и оба одновременно применяют миграции (так было при выкладке f942914).
SECRETS_HASH=$(k -n $NS get secret shoutout-secrets -o json | jq -cS .data | shasum -a 256 | cut -c1-16)
sed "s|IMAGE|$IMAGE|; s|SECRETS_HASH|$SECRETS_HASH|" deploy/k8s/app.yaml | k apply -f -
k -n $NS rollout status deploy/web --timeout=180s
# после web: он применяет миграции
sed "s|IMAGE|$IMAGE|" deploy/k8s/guard.yaml | k apply -f -
echo "Готово: https://shoutout.katlex.com ($IMAGE)"
