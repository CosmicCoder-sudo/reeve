# The Reeve engine in a container: serve exposes the JSON-RPC API.
#
#   docker build -t reeve .
#   docker run -p 8765:8765 -e REEVE_API_KEY=... -e REEVE_BASE_URL=... \
#              -e REEVE_MODEL=... reeve serve --host 0.0.0.0
#
# The image ships the engine only — the desktop talks to it over JSON-RPC.
FROM python:3.12-slim

WORKDIR /build
COPY . /build
RUN pip install --no-cache-dir /build && rm -rf /build

RUN useradd --create-home reeve
USER reeve
WORKDIR /home/reeve

EXPOSE 8765
ENTRYPOINT ["reeve"]
CMD ["serve", "--host", "0.0.0.0"]
