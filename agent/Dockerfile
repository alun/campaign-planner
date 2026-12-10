# Под агента (specs/agent.md, Т-2): Codex с промптом таргетолога и сервер, через который веб-приложение передаёт реплики.
# Сборка из корня репозитория: docker build -f agent/Dockerfile .
FROM node:22-slim
ARG CODEX_VERSION=0.174.0
RUN npm install -g @openai/codex@${CODEX_VERSION} && npm cache clean --force
RUN useradd -u 10001 -m agent
WORKDIR /agent
COPY agent/server.mjs ./
COPY app/prompts/agent.md ./prompt.md
USER agent
ENV HOME=/home/agent CODEX_HOME=/home/agent/.codex NODE_ENV=production
EXPOSE 8080
CMD ["node", "/agent/server.mjs"]
