FROM python:3.12-slim

WORKDIR /app

# kubectl — used by server.py's /start endpoint to `kubectl exec` into the
# omnigent-server pod on a teammate's behalf (server-side trigger, so their
# own machine never needs kubectl or cluster credentials at all).
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl ca-certificates \
    && KUBECTL_VERSION=$(curl -L -s https://dl.k8s.io/release/stable.txt) \
    && curl -LO "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/amd64/kubectl" \
    && install -o root -g root -m 0755 kubectl /usr/local/bin/kubectl \
    && rm kubectl \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY server.py .
COPY web/ ./web/

# Fixed, well-known port inside the container — server.py's port-scan (for
# colliding local dev instances) always lands on the first free one in its
# range, which in an isolated pod is always this one.
EXPOSE 8865

CMD ["python", "server.py"]
