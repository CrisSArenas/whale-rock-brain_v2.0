FROM python:3.11-slim

WORKDIR /app

# System deps for scikit-learn / numpy wheels (slim image is missing libgomp).
RUN apt-get update \
 && apt-get install -y --no-install-recommends libgomp1 ca-certificates \
 && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# The portal: gateway + both vendored dashboards + launcher.
COPY gateway ./gateway
COPY apps ./apps
COPY run_all.py .

ENV PYTHONUNBUFFERED=1
# Inside the container we terminate TLS at the ingress, so the app speaks HTTP.
# The session cookie is still marked Secure (COOKIE_SECURE defaults to "true").

EXPOSE 8000

CMD ["python", "run_all.py"]
