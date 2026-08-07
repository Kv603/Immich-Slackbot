FROM python:3.12-slim

RUN useradd --create-home --uid 10001 app
WORKDIR /app
COPY pyproject.toml requirements.txt ./
COPY src ./src
RUN pip install --no-cache-dir .
USER app
ENTRYPOINT ["slack-image-spooler"]
CMD ["--config", "/config/config.yaml", "--env-file", "/config/.env"]
