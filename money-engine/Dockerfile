FROM node:22-slim AS node

FROM python:3.13-slim
WORKDIR /srv
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
# Node + Wrangler, used to upload sites when SITE_HOST=cloudflare_pages
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && npm install -g wrangler@4 && npm cache clean --force
ENV WRANGLER_CMD=wrangler WRANGLER_SEND_METRICS=false
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY tests ./tests
RUN useradd -m engine && mkdir -p /srv/data && chown -R engine /srv
USER engine
EXPOSE 8000
# PORT is set by hosts such as Render; 8000 otherwise.
CMD ["sh", "-c", "exec uvicorn app.api:create_app --factory --host 0.0.0.0 --port ${PORT:-8000}"]
